"""
Manager 数据服务
通过 data-only TqApi 订阅K线：当日bar实时落库、历史K线全量落库、按请求下载缺口、故障后手动同步

设计约束：bar 只落库，不进入实时交易路径（Trader 的策略行情始终来自自己的网关）
运行说明：feed 线程持有独立的事件循环与独立异步数据库实例（"feed"），
asyncpg 连接池绑定事件循环，不能与主循环共享实例。
"""

import asyncio
import queue
import threading
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import or_, select
from tqsdk import TqApi, TqAuth

from qtrader.models.object import BarData
from qtrader.models.po import ContractPo
from qtrader.trader.dao.bar_dao import BarDao
from qtrader.utils.async_database import (
    close_async_database,
    get_async_session,
    init_async_database,
)
from qtrader.utils.bar_generator import parse_interval
from qtrader.utils.config_loader import get_config_loader
from qtrader.utils.db_url import build_async_db_url
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 当日bar写入账户标记（bars_today.account_id）
FEED_ACCOUNT_ID = "MANAGER"

# feed 线程专用异步数据库实例名
FEED_DB_NAME = "feed"

# 自动全量同步间隔（秒）
AUTO_SYNC_INTERVAL = 300.0

# 历史K线加载超时（秒），超时放弃等待，由 Manager 任务重试
LOAD_TIMEOUT = 60.0

# M1历史K线下载根数（覆盖近3个交易日缺口检查所需），长周期按周期分钟数折减，下限240根
BASE_DATA_LENGTH = 2000
MIN_DATA_LENGTH = 240


def calc_bar_trading_day(bar_time: datetime, trading_dates: list[date]) -> date:
    """
    按bar时间计算真实交易日

    白盘bar（3~20点）归当天；夜盘bar（>=20点或<3点，跨午夜）归下一交易日。

    Args:
        bar_time: bar开始时间
        trading_dates: 升序交易日列表（来自交易日历，可为空）

    Returns:
        该bar归属的交易日
    """
    if bar_time.hour >= 20 or bar_time.hour < 3:
        # >=20点属当晚开始的夜盘；<3点属前一日晚夜盘的延续
        anchor = bar_time.date() if bar_time.hour >= 20 else bar_time.date() - timedelta(days=1)
        idx = bisect_right(trading_dates, anchor)
        if idx < len(trading_dates):
            return trading_dates[idx]
        logger.warning(f"交易日历不可用，夜盘bar {bar_time} 按锚点日近似: {anchor}")
        return anchor
    return bar_time.date()


def load_trading_dates(api: TqApi | None, days_back: int = 60) -> list[date]:
    """
    从TQ交易日历构建升序交易日列表

    Args:
        api: TqApi实例（为None或查询失败时返回空列表）
        days_back: 往前取多少天的日历

    Returns:
        升序交易日列表，失败时为空列表
    """
    if api is None:
        return []
    try:
        now = datetime.now()
        cal = api.get_trading_calendar(now - timedelta(days=days_back), now + timedelta(days=30))
        # date列为datetime64，str()会带时间部分（如'2026-08-20 00:00:00'）导致isoformat解析失败
        return sorted(pd.to_datetime(cal.loc[cal["trading"], "date"]).dt.date)
    except Exception as e:
        logger.warning(f"查询交易日历失败，夜盘bar交易日按自然日近似: {e}")
        return []


class ManagerDataFeed:
    """Manager 数据服务（data-only TqApi，不连接交易账户）"""

    def __init__(self, username: str, password: str):
        """
        初始化

        Args:
            username: 天勤账户用户名（config.yaml data_service.tq_data）
            password: 天勤账户密码
        """
        self.username = username
        self.password = password
        self.api: TqApi | None = None
        self._klines: dict[tuple[str, str], pd.DataFrame] = {}  # (symbol, interval) -> kline serial
        self._loading: dict[tuple[str, str], float] = {}  # 加载中的key -> 开始时间戳
        self._request_queue: queue.Queue[tuple[str, str]] = queue.Queue()  # 下载请求队列
        self._running = False
        self._thread: threading.Thread | None = None
        self._resync_requested = False  # 手动同步标志（API线程设置，feed线程执行）
        self._last_sync_time = 0.0
        self._cached_trading_day: date | None = None  # 当前交易日缓存（feed线程刷新）
        self._cached_trading_dates: list[date] = []  # 升序交易日历缓存（feed线程刷新）
        self._dao = BarDao(db_name=FEED_DB_NAME)

    @property
    def connected(self) -> bool:
        """数据服务是否已连接"""
        return self.api is not None and self._running

    @property
    def last_sync_time(self) -> float:
        """上次成功同步的时间戳（假死守卫用，0表示尚未完成过同步）"""
        return self._last_sync_time

    def recent_completed_days(self, n: int = 3) -> list[date]:
        """
        最近n个已完成交易日（严格早于当前交易日）

        Args:
            n: 往回取的交易日个数

        Returns:
            升序交易日列表；日历缓存未就绪时为空列表
        """
        trading_day = self._cached_trading_day
        if trading_day is None:
            return []
        prior = [d for d in self._cached_trading_dates if d < trading_day]
        return prior[-n:]

    def start(self) -> None:
        """启动数据服务（后台线程）"""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="ManagerDataFeed", daemon=True)
        self._thread.start()
        logger.info("ManagerDataFeed 已启动")

    def stop(self) -> None:
        """停止数据服务"""
        self._running = False
        if self._thread:
            self._thread.join(timeout=10)
        logger.info("ManagerDataFeed 已停止")

    def request_resync(self) -> str:
        """
        请求全量同步（线程安全，手动同步接口使用）

        feed线程在下一轮轮询时执行：全量K线落库（覆盖修正）

        Returns:
            提示信息
        """
        if not self.connected:
            return "数据服务未连接，无法同步"
        self._resync_requested = True
        return "已触发同步，将在数秒内执行完成"

    def request_bars(self, subs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """
        请求下载历史K线（Manager任务线程调用，feed线程异步消费）

        已订阅或加载中的key忽略；feed未连接时忽略全部请求。

        Args:
            subs: (symbol, interval) 列表

        Returns:
            实际进入下载队列的key列表
        """
        if not self.connected:
            return []
        queued: list[tuple[str, str]] = []
        for key in subs:
            if key in self._klines or key in self._loading:
                continue
            self._request_queue.put(key)
            queued.append(key)
        if queued:
            logger.info(f"ManagerDataFeed 收到历史K线下载请求: {queued}")
        return queued

    # ==================== 内部实现 ====================

    def _run(self) -> None:
        """feed主线程入口：创建独立事件循环与数据库实例后运行异步主逻辑"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._run_async())
        finally:
            loop.run_until_complete(close_async_database(FEED_DB_NAME))
            loop.close()
            asyncio.set_event_loop(None)

    async def _run_async(self) -> None:
        """feed异步主逻辑：初始化feed库、连接tqsdk、循环消费下载请求与检测新bar落库"""
        try:
            # 初始化 feed 线程专用数据库实例（连接池绑定本线程事件循环）
            db_config = get_config_loader()._load_app_config().data_base
            if db_config:
                await init_async_database(
                    build_async_db_url(db_config),
                    account_id=FEED_ACCOUNT_ID,
                    pool_size=2,
                    max_overflow=2,
                    name=FEED_DB_NAME,
                )

            self.api = TqApi(auth=TqAuth(self.username, self.password))
            logger.info("ManagerDataFeed TqApi 连接成功")

            # 首次全量同步（启动缺口自愈）
            await self._sync_all()

            while self._running:
                try:
                    has_data = self.api.wait_update(deadline=time.time() + 3)
                    if has_data:
                        await self._push_new_bars()
                    await self._process_requests()
                    await self._check_loading()
                    if self._resync_requested or (
                        time.time() - self._last_sync_time > AUTO_SYNC_INTERVAL
                    ):
                        self._resync_requested = False
                        await self._sync_all()
                except Exception:
                    logger.exception("ManagerDataFeed 轮询异常")
                    time.sleep(1)
        except Exception:
            logger.exception("ManagerDataFeed 致命错误")
        finally:
            if self.api:
                self.api.close()
                self.api = None
            logger.info("ManagerDataFeed 线程已退出")

    async def _process_requests(self) -> None:
        """消费下载请求队列：订阅并进入加载等待（feed线程调用）"""
        while True:
            try:
                key = self._request_queue.get_nowait()
            except queue.Empty:
                return
            if key in self._klines or key in self._loading:
                continue
            if await self._subscribe(*key):
                self._loading[key] = time.time()

    def _refresh_calendar(self) -> tuple[date | None, list[date]]:
        """
        计算并缓存当前交易日与交易日历（仅feed线程调用，TqApi非线程安全）

        Returns:
            (当前交易日, 升序交易日列表)；交易日获取失败返回(None, 旧日历缓存)
        """
        trading_day = self._get_trading_day()
        if trading_day is None:
            return None, self._cached_trading_dates
        self._cached_trading_day = trading_day
        dates = load_trading_dates(self.api)
        if dates:
            self._cached_trading_dates = dates
        return trading_day, self._cached_trading_dates

    async def _check_loading(self) -> None:
        """轮询加载中的订阅：就绪后落库，超时放弃等待（由Manager任务重试）"""
        if self.api is None or not self._loading:
            return
        ready_keys: list[tuple[str, str]] = []
        for key, start in list(self._loading.items()):
            kline = self._klines.get(key)
            if kline is None:
                continue
            if self.api.is_serial_ready(kline):
                ready_keys.append(key)
            elif time.time() - start > LOAD_TIMEOUT:
                self._loading.pop(key, None)
                logger.warning(f"ManagerDataFeed 历史K线加载超时，放弃等待: {key[0]} {key[1]}")
        if not ready_keys:
            return
        trading_day, trading_dates = self._refresh_calendar()
        if trading_day is None:
            return
        for key in ready_keys:
            count = await self._persist_klines([key], trading_day, trading_dates)
            self._loading.pop(key, None)
            logger.info(f"ManagerDataFeed 历史K线就绪并落库: {key[0]} {key[1]} {count}根")

    async def _subscribe(self, symbol: str, interval: str) -> bool:
        """
        订阅K线（仅下发订阅，数据加载由_check_loading轮询就绪后落库）

        Args:
            symbol: 项目合约代码（如IM2609）
            interval: K线周期（如M1）

        Returns:
            是否订阅成功
        """
        if self.api is None:
            return False
        key = (symbol, interval)
        if key in self._klines:
            return True

        tq_symbol = await self._resolve_tq_symbol(symbol)
        if tq_symbol is None:
            logger.warning(f"无法确定合约交易所，跳过订阅: {symbol}")
            return False

        parsed = parse_interval(interval)
        if parsed is None:
            logger.warning(f"不支持的K线周期，跳过: {symbol} {interval}")
            return False
        minutes = parsed[1]
        # 覆盖近3个交易日缺口检查：M1约2000根，长周期按分钟数折减（下限240根）
        seconds = minutes * 60
        data_length = max(BASE_DATA_LENGTH // minutes, MIN_DATA_LENGTH)

        try:
            kline = self.api.get_kline_serial(
                tq_symbol, duration_seconds=seconds, data_length=data_length
            )
            self._klines[key] = kline
            logger.info(f"ManagerDataFeed 订阅K线: {tq_symbol} {interval}")
            return True
        except Exception:
            logger.exception("ManagerDataFeed 订阅K线失败: {} {}", tq_symbol, interval)
            return False

    async def _resolve_tq_symbol(self, symbol: str) -> str | None:
        """
        将项目合约代码转换为tqsdk格式（EXCHANGE.symbol）

        从合约表查询交易所信息（表内symbol为裸合约代码，如IM2609；兼容带前缀格式）。

        Args:
            symbol: 项目合约代码（如IM2609）

        Returns:
            tqsdk合约代码（如CFFEX.IM2609），未找到返回None
        """
        try:
            async with get_async_session(FEED_DB_NAME) as session:
                row = (
                    await session.execute(
                        select(ContractPo.symbol, ContractPo.exchange_id).filter(
                            or_(
                                ContractPo.symbol == symbol,
                                ContractPo.symbol.endswith(f".{symbol}"),
                            )
                        )
                    )
                ).first()
            if not row or not row.exchange_id:
                return None
            bare_symbol = row.symbol.split(".")[1] if "." in row.symbol else row.symbol
            return f"{row.exchange_id}.{bare_symbol}"
        except Exception:
            logger.exception("查询合约交易所失败: {}", symbol)
            return None

    @logger.catch(message="ManagerDataFeed 新bar落库失败")
    async def _push_new_bars(self) -> None:
        """检测新完成的bar并写入当日表（feed线程调用）"""
        if self.api is None:
            return
        trading_day = self._get_trading_day()
        if trading_day is None:
            return
        new_bars: list[BarData] = []
        for (symbol, interval), kline in self._klines.items():
            if self.api.is_changing(kline.iloc[-1], "datetime"):
                # 新bar出现，iloc[-2]为刚完成的bar（未加载行为负id，跳过）
                row = kline.iloc[-2]
                if row["id"] < 0:
                    continue
                bar_time = datetime.fromtimestamp(row["datetime"] / 1e9)
                new_bars.append(
                    BarData(
                        symbol=symbol,
                        interval=interval,
                        datetime=bar_time,
                        open_price=float(row["open"]),
                        high_price=float(row["high"]),
                        low_price=float(row["low"]),
                        close_price=float(row["close"]),
                        volume=float(row["volume"]),
                        turnover=0,
                        open_interest=float(row["close_oi"] or 0),
                        update_time=bar_time + timedelta(minutes=1),
                    )
                )
        if new_bars:
            await self._dao.upsert_today_bars(FEED_ACCOUNT_ID, new_bars, trading_day)
            logger.debug(f"ManagerDataFeed 当日bar落库: {len(new_bars)}根")

    async def _persist_klines(
        self, keys: list[tuple[str, str]], trading_day: date, trading_dates: list[date]
    ) -> int:
        """
        将指定订阅的K线序列落库（历史表+当日表），跳过未加载行（负id）

        Args:
            keys: (symbol, interval) 列表
            trading_day: 当前交易日
            trading_dates: 升序交易日列表

        Returns:
            落库的历史bar根数
        """
        history_rows: list[dict[str, Any]] = []
        today_bars: list[BarData] = []
        for key in keys:
            kline = self._klines.get(key)
            if kline is None:
                continue
            symbol, interval = key
            for _, row in kline.iterrows():
                # 未加载行为负id，NaN价格行会导致数据库绑定失败，一并跳过
                if row["id"] < 0 or pd.isna(row["volume"]) or row["volume"] <= 0:
                    continue
                bar_time = datetime.fromtimestamp(row["datetime"] / 1e9)
                history_rows.append(
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "bar_time": bar_time,
                        "trading_day": calc_bar_trading_day(bar_time, trading_dates),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": float(row["volume"]),
                        "turnover": 0,
                        "open_interest": float(row["close_oi"] or 0),
                    }
                )
                today_bars.append(
                    BarData(
                        symbol=symbol,
                        interval=interval,
                        datetime=bar_time,
                        open_price=float(row["open"]),
                        high_price=float(row["high"]),
                        low_price=float(row["low"]),
                        close_price=float(row["close"]),
                        volume=float(row["volume"]),
                        turnover=0,
                        open_interest=float(row["close_oi"] or 0),
                        update_time=bar_time + timedelta(minutes=1),
                    )
                )
        if history_rows:
            await self._dao.upsert_history_bars(history_rows, "tq")
        if today_bars:
            await self._dao.upsert_today_bars(FEED_ACCOUNT_ID, today_bars, trading_day)
        return len(history_rows)

    @logger.catch(message="ManagerDataFeed 全量同步失败")
    async def _sync_all(self) -> None:
        """
        全量同步（feed线程调用）：所有已订阅K线全量落库

        历史段落 bars_history（官方数据覆盖修正），全部段落 bars_today（当日表，
        过期数据由盘后任务清理，trading_day标记为当前交易日）。
        """
        self._last_sync_time = time.time()
        if self.api is None:
            return
        # 日历先行：即使暂无订阅也预热交易日，避免冷启动依赖缺失
        trading_day, trading_dates = self._refresh_calendar()
        if trading_day is None:
            logger.warning("ManagerDataFeed 未获取到交易日，跳过全量同步")
            return
        if not self._klines:
            return
        count = await self._persist_klines(list(self._klines), trading_day, trading_dates)
        logger.info(f"ManagerDataFeed 全量同步完成: {len(self._klines)}个订阅, {count}根")

    def _get_trading_day(self) -> date | None:
        """
        获取当前交易日（跟随TqGateway口径：20点后算下一交易日，用交易日历校正）

        Returns:
            交易日date，未连接返回None
        """
        if self.api is None:
            return None
        now = datetime.now()
        trading_day = now.date() + timedelta(days=1) if now.hour >= 20 else now.date()
        try:
            calendar = self.api.get_trading_calendar(now, now + timedelta(days=30))
            while not calendar[calendar.date == trading_day.strftime("%Y-%m-%d")]["trading"].iloc[
                0
            ]:
                trading_day += timedelta(days=1)
        except Exception as e:
            logger.warning("查询交易日历失败，使用自然日作为交易日: {!r}", e)
        return trading_day

    def sync_history(self) -> str:
        """
        盘后历史固化任务入口（由Manager定时任务调用，异步触发）

        Returns:
            提示信息
        """
        return self.request_resync()
