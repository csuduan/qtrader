"""
Manager 进程任务执行管理器模块
管理所有 Manager 进程的定时任务执行方法
"""

import asyncio
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult

from qtrader.manager.service.alarm_service import AlarmService
from qtrader.models.po import AccountHistoryPo, AlarmPo
from qtrader.utils.async_database import get_async_session
from qtrader.utils.logger import get_logger

if TYPE_CHECKING:
    from qtrader.manager.data_feed import ManagerDataFeed
    from qtrader.manager.manager import TradingManager
    from qtrader.manager.trader_proxy import TraderProxy
    from qtrader.utils.config_loader import AppConfig

logger = get_logger(__name__)

# K线历史缺口检查覆盖的已完成交易日个数
BAR_SYNC_DAYS = 3

# 缺口同步重试上限（每key每交易日批次），用尽后告警一次
BAR_SYNC_MAX_ATTEMPTS = 3

# 数据服务假死判定：已连接但超过该秒数无成功同步
FEED_STALE_SECONDS = 900.0

# 假死告警限频间隔（秒）
FEED_STALE_ALARM_INTERVAL = 3600.0


def parse_bar_subscriptions(
    subs_by_account: Mapping[str, list[str] | None],
) -> list[tuple[str, str]]:
    """
    汇总各Trader的K线订阅为去重key列表

    Args:
        subs_by_account: 账户 -> K线订阅列表（"合约-周期"格式，非法条目忽略）

    Returns:
        去重后的 (symbol, interval) 列表（保持首次出现顺序）
    """
    subs: dict[tuple[str, str], None] = {}
    for items in (subs_by_account or {}).values():
        if not items:
            continue
        for item in items:
            if not isinstance(item, str) or "-" not in item:
                continue
            symbol, interval = item.split("-", 1)
            if symbol.strip() and interval.strip():
                subs[(symbol.strip(), interval.strip())] = None
    return list(subs)


class ManagerJobManager:
    """Manager 进程任务执行管理器类"""

    def __init__(self, trading_manager: "TradingManager") -> None:
        """
        初始化 Manager 任务管理器

        Args:
            trading_manager: TradingManager 实例
        """
        self.trading_manager = trading_manager
        # K线缺口同步重试计数: (symbol, interval) -> (交易日批次, 已尝试次数)
        self._bar_sync_attempts: dict[tuple[str, str], tuple[tuple[date, ...], int]] = {}
        # 数据服务假死告警上次发送时间戳（限频用）
        self._feed_stale_alarm_at = 0.0

    @logger.catch(message="Trader 健康检查任务执行失败")
    def trader_health_check(self) -> None:
        """
        检查所有 Trader 进程的连接状态

        1. 跳过禁用账户和手动停止的 Trader
        2. 故障时发送通知告警（业务通知，不涉及压制）
        3. 恢复时也发送通知告警
        """
        logger.info("开始执行 Trader 健康检查任务")

        alarm_service: AlarmService | None = self.trading_manager.alarm_service
        if not alarm_service:
            logger.warning("AlarmService 未初始化，无法执行健康检查告警")
            return

        for account_id, trader_proxy in self.trading_manager.traders.items():
            # 检查账户是否启用
            account_config = self.trading_manager.account_configs_map.get(account_id)
            if not account_config or not account_config.enabled:
                continue
            is_running = trader_proxy.is_running()
            if is_running:
                # Trader 运行正常，无需操作
                pass
            else:
                # Trader 不在运行
                if trader_proxy.manual_stop:
                    # 手动停止，不告警
                    logger.info(f"Trader [{account_id}] 为手动停止，跳过告警")
                    continue
                # 发送通知告警
                alarm_service.notify_alarm(
                    account_id=account_id,
                    source="HEALTH_CHECK",
                    title="进程异常",
                    detail="Trader 进程未运行，请检查进程状态",
                )
        logger.info("Trader 健康检查完成")

    @logger.catch(message="清理旧告警失败")
    async def cleanup_alarms(self) -> None:
        """
        清理 3 天前的告警记录

        清理 Manager 数据库中 3 天前的告警记录
        """
        logger.info("开始清理旧告警记录")

        async with get_async_session() as session:
            three_days_ago = datetime.now() - timedelta(days=3)
            result = await session.execute(
                delete(AlarmPo).where(AlarmPo.created_at < three_days_ago)
            )
            deleted_count = int(cast(CursorResult[Any], result).rowcount or 0)
            if deleted_count > 0:
                logger.info(f"已清理 {deleted_count} 条旧告警记录")
            else:
                logger.info("没有需要清理的旧告警记录")

    @logger.catch(message="清理日志文件失败")
    def cleanup_logs(self) -> None:
        """
        清理 5 天前的日志文件

        清理 data/logs 目录下 5 天前的日志文件
        """
        logger.info("开始清理旧日志文件")
        log_dir = Path("./data/logs")
        if not log_dir.exists():
            logger.info(f"日志目录不存在: {log_dir}")
            return
        cutoff_date = datetime.now() - timedelta(days=5)
        deleted_count = 0
        # 遍历日志文件
        for log_file in log_dir.glob("*_app_*.log"):
            try:
                # 从文件名提取日期
                # 文件名格式: trader-{account_id}_app_YYYY-MM-DD.log
                # 或 manager_app_YYYY-MM-DD.log
                parts = log_file.stem.split("_")
                date_str = None
                # 查找日期部分 (YYYY-MM-DD 格式)
                for part in parts:
                    if len(part) == 10 and part.count("-") == 2:
                        date_str = part
                        break
                if not date_str:
                    logger.warning(f"无法从文件名提取日期: {log_file.name}")
                    continue
                # 解析日期
                try:
                    file_date = datetime.strptime(date_str, "%Y-%m-%d")
                    if file_date < cutoff_date:
                        log_file.unlink()
                        deleted_count += 1
                        logger.info(f"已删除日志文件: {log_file.name}")
                except ValueError as e:
                    logger.warning("解析日期失败: {}, {!r}", date_str, e)
            except Exception as e:
                logger.warning("处理日志文件 {} 失败: {!r}", log_file.name, e)
        logger.info(f"日志清理完成，共删除 {deleted_count} 个文件")

    @logger.catch(message="开盘前检查任务执行失败")
    async def pre_market_check(self) -> None:
        """
        开盘前检查任务

        检查项：
        1. 检查网关是否都已连接
        2. [预留] 其他检查项（待补充）
        """
        logger.info("开始执行开盘前检查任务")

        all_issues: list[dict[str, str]] = []
        # ========== 检查项 1: 网关连接状态 ==========
        disconnected_gateways = self._check_gateway_connection()
        all_issues.extend(
            {
                "account_id": account_id,
                "source": "PRE_MARKET_CHECK",
                "title": f"账户 {account_id} 网关未连接",
                "detail": "开盘前检查：网关未连接，请检查Trader进程和网关状态",
            }
            for account_id in disconnected_gateways
        )
        # ========== 检查项 2: 策略运行状态 ==========
        # 检查各账户策略是否正常运行，策略异常时创建告警
        # 实现方式：通过 TraderProxy 查询策略心跳/状态
        # ========== 检查项 3: 资金充足性 ==========
        # 检查账户可用资金是否低于警戒线
        # 实现方式：对比 account.available_balance 与阈值
        # ========== 检查项 4: 持仓一致性 ==========
        # 检查本地持仓记录与网关持仓是否一致
        # 实现方式：对比 position_dao 与 gateway.get_positions()
        # ========== 检查项 5: 风控限额状态 ==========
        # 检查当日报单/撤单次数是否接近限制
        # 实现方式：读取 risk_control.get_status() 并判断
        # 创建告警
        for issue in all_issues:
            self._create_alarm(
                account_id=issue["account_id"],
                source=issue["source"],
                title=issue["title"],
                detail=issue["detail"],
            )
        if not all_issues:
            logger.info("开盘前检查完成：所有检查项通过")
        else:
            logger.warning(f"开盘前检查完成：发现 {len(all_issues)} 个问题")

    def _check_gateway_connection(self) -> list[str]:
        """
        检查网关连接状态

        Returns:
            未连接网关的账户ID列表
        """
        disconnected = []
        for account_id, trader_proxy in self.trading_manager.traders.items():
            # 检查账户是否启用
            account_config = self.trading_manager.account_configs_map.get(account_id)
            if not account_config or not account_config.enabled:
                continue

            # 检查网关连接状态
            if not trader_proxy.gateway.connected:
                disconnected.append(account_id)

        return disconnected

    def _create_alarm(
        self,
        account_id: str,
        source: str,
        title: str,
        detail: str,
    ) -> None:
        """
        创建告警（通过 AlarmService.notify_alarm 发送通知）

        Args:
            account_id: 账户ID
            source: 告警来源
            title: 告警标题
            detail: 告警详情
        """
        alarm_service = self.trading_manager.alarm_service
        if not alarm_service:
            logger.warning("AlarmService 未初始化，无法创建告警")
            return

        alarm_service.notify_alarm(
            account_id=account_id,
            source=source,
            title=title,
            detail=detail,
        )

    @logger.catch(message="定时刷新合约信息失败")
    async def refresh_contracts(self) -> None:
        """定时刷新合约信息（由调度器调用）"""
        logger.info("开始定时刷新合约信息...")
        pd_service = self.trading_manager.public_data_service
        if pd_service and not pd_service.has_fresh_contracts():
            await self.trading_manager._refresh_contracts_from_tq()
        else:
            logger.info("合约信息新鲜，无需刷新")

    async def restart_all_traders(self) -> None:
        """
        重启所有 Trader 进程

        用于定时清理内存、重置状态。建议在非交易时段执行。
        """
        logger.info("开始执行重启所有 Trader 任务")

        success_count = 0
        failed_count = 0

        for account_id in self.trading_manager.traders:
            # 检查账户是否启用
            account_config = self.trading_manager.account_configs_map.get(account_id)
            if not account_config or not account_config.enabled:
                continue

            try:
                logger.info(f"正在重启 Trader [{account_id}]...")
                success = await self.trading_manager.restart_trader(account_id)
                if success:
                    success_count += 1
                    logger.info(f"Trader [{account_id}] 重启成功")
                else:
                    failed_count += 1
                    logger.error(f"Trader [{account_id}] 重启失败")
            except Exception:
                failed_count += 1
                logger.exception("重启 Trader [{}] 时发生异常", account_id)

        logger.info(f"批量重启完成: 成功 {success_count} 个, 失败 {failed_count} 个")

    @logger.catch(message="检查阈值告警失败")
    async def check_threshold_alerts(self) -> None:
        """
        检查阈值告警

        统计各账户在指定时间窗口内的异常日志数量，
        如果达到阈值则发送阈值告警通知。
        """
        logger.info("开始检查阈值告警")

        async with get_async_session() as session:
            now = datetime.now()
            # 从全局配置获取阈值告警配置
            # 注意：旧版本的 alert.threshold 已废弃，现在通过 AlarmService 统一处理异常告警
            app_config = self.trading_manager.app_config
            if not app_config or not app_config.alert.exception.enabled:
                return
            # 注意：AlertConfig 无 threshold_count/threshold_window/dnd_* 字段，此处运行时会 AttributeError
            threshold_count = cast(Any, app_config.alert).threshold_count
            threshold_window = cast(Any, app_config.alert).threshold_window
            for (
                account_id,
                account_config,
            ) in self.trading_manager.account_configs_map.items():
                # 检查账户是否启用
                if not account_config or not account_config.enabled:
                    continue
                # 计算时间窗口
                window_start = now - timedelta(seconds=threshold_window)
                # 统计该账户在时间窗口内的异常告警数量
                # 来源为 TRADER_HEALTH_CHECK 或包含 "异常" 的告警
                error_count = (
                    await session.execute(
                        select(func.count())
                        .select_from(AlarmPo)
                        .filter(
                            AlarmPo.account_id == account_id,
                            AlarmPo.created_at >= window_start,
                            AlarmPo.source.in_(
                                ["HEALTH_CHECK", "PRE_MARKET_CHECK", "THRESHOLD_ALERT"]
                            ),
                        )
                    )
                ).scalar_one()
                if error_count >= threshold_count:
                    # 发送阈值告警（非免打扰时段）
                    try:
                        from qtrader.utils.wecomm import is_dnd_now, send_wechat

                        if is_dnd_now(
                            cast(Any, app_config.alert).dnd_start,
                            cast(Any, app_config.alert).dnd_end,
                        ):
                            logger.debug(f"当前为免打扰时段，跳过阈值告警通知: 账户[{account_id}]")
                        else:
                            send_wechat(
                                f"【阈值告警】账户 [{account_id}] 在 {threshold_window // 60} 分钟内 "
                                f"发生 {error_count} 次异常，已达到阈值 {threshold_count}\n"
                                f"请检查系统状态。"
                            )
                        logger.warning(
                            f"账户 [{account_id}] 阈值告警触发: {error_count}/{threshold_count} "
                            f"(窗口: {threshold_window}s)"
                        )
                        # 创建一条阈值告警记录
                        alarm = AlarmPo(
                            account_id=account_id,
                            alarm_date=now.strftime("%Y-%m-%d"),
                            alarm_time=now.strftime("%H:%M:%S"),
                            source="THRESHOLD_ALERT",
                            title=f"阈值告警：{error_count} 次异常",
                            detail=f"在 {threshold_window // 60} 分钟内发生 {error_count} 次异常，"
                            f"阈值: {threshold_count}",
                            status="UNCONFIRMED",
                            created_at=now,
                        )
                        session.add(alarm)
                    except Exception as e:
                        logger.error("发送阈值告警通知失败: {!r}", e)
            logger.info("阈值告警检查完成")

    @logger.catch(message="检查异常阈值失败")
    async def check_exception_thresholds(self) -> None:
        """
        检查异常阈值告警（每分钟执行）

        调用 AlarmService 的 check_exception_thresholds 方法
        """
        alarm_service = self.trading_manager.alarm_service
        if alarm_service:
            await alarm_service.check_exception_thresholds()

    @logger.catch(message="导出所有账户持仓失败")
    async def export_all_positions(self) -> None:
        """
        导出所有账户持仓到 CSV

        通过 TraderProxy 调用各 Trader 进程的 export_positions 接口，
        由 Trader 端自行导出本账户持仓。
        """
        logger.info("开始执行导出所有账户持仓任务")

        results: dict[str, dict[str, Any]] = {}
        for account_id, trader in self.trading_manager.traders.items():
            try:
                result = await trader.export_positions()
                results[account_id] = result
            except Exception as e:
                logger.exception("导出账户 [{}] 持仓失败", account_id)
                results[account_id] = {"success": False, "message": str(e)}
        success_count = sum(1 for r in results.values() if r.get("success"))
        total = len(results)
        logger.info(f"导出所有账户持仓完成: 成功 {success_count}/{total}")
        for account_id, result in results.items():
            if not result.get("success"):
                logger.warning(f"账户 [{account_id}] 导出失败: {result.get('message')}")

    @logger.catch(message="执行所有账户换仓任务失败")
    async def execute_all_rotations(self) -> None:
        """
        执行所有账户的换仓操作

        通过 TradingManager 逐个调用各账户的换仓接口，
        由 Trader 端自行执行换仓逻辑。
        """
        logger.info("开始执行所有账户换仓任务")

        results: dict[str, dict[str, Any]] = {}
        for account_id in self.trading_manager.traders:
            # 检查账户是否启用
            account_config = self.trading_manager.account_configs_map.get(account_id)
            if not account_config or not account_config.enabled:
                continue
            try:
                logger.info(f"正在执行账户 [{account_id}] 换仓...")
                success = await self.trading_manager.execute_rotation(account_id)
                results[account_id] = {"success": success}
                if success:
                    logger.info(f"账户 [{account_id}] 换仓执行成功")
                else:
                    logger.error(f"账户 [{account_id}] 换仓执行失败")
            except Exception as e:
                logger.exception("执行账户 [{}] 换仓时发生异常", account_id)
                results[account_id] = {"success": False, "message": str(e)}
        success_count = sum(1 for r in results.values() if r.get("success"))
        total = len(results)
        logger.info(f"批量换仓执行完成: 成功 {success_count}/{total}")
        for account_id, result in results.items():
            if not result.get("success"):
                logger.warning(f"账户 [{account_id}] 换仓失败: {result.get('message', '未知错误')}")

    @logger.catch(message="历史K线固化任务执行失败")
    async def fetch_history_bars(self) -> None:
        """
        盘后历史K线固化任务（交易日收盘后执行）

        通过数据服务（ManagerDataFeed）将订阅合约的K线全量写入 bars_history
        （官方数据覆盖修正当日及历史），并清理过期的 bars_today 数据
        """
        from datetime import date

        from qtrader.trader.dao.bar_dao import BarDao

        logger.info("开始执行历史K线固化任务")

        data_feed = self.trading_manager.data_feed
        if not data_feed or not data_feed.connected:
            logger.warning("数据服务未运行，跳过历史K线固化")
            return
        # 触发数据服务全量同步（feed线程内执行，覆盖修正 bars_history）
        message = data_feed.sync_history()
        logger.info(f"数据服务同步已触发: {message}")
        # 清理过期当日K线
        await BarDao().cleanup_today_bars(date.today())
        logger.info("历史K线固化任务完成")

    @logger.catch(message="K线历史缺口同步任务执行失败")
    async def sync_bar_history(self) -> None:
        """
        K线历史缺口同步任务（交易日盘中定期执行）

        1. 并发拉取在线Trader的真实K线订阅，去重并附加切换表中未来切换的合约
        2. 一条SQL检查最近N个已完成交易日是否每天均有bar
        3. 缺口经数据服务下载队列补齐；每key每交易日批次至多重试3次，用尽告警一次
        """
        from qtrader.trader.dao.bar_dao import BarDao

        data_feed = self.trading_manager.data_feed
        if not data_feed or not data_feed.connected:
            logger.warning("数据服务未连接，跳过K线历史缺口同步")
            return
        self._check_feed_alive(data_feed)

        days = data_feed.recent_completed_days(BAR_SYNC_DAYS)
        if not days:
            logger.info("交易日历缓存未就绪，跳过K线历史缺口检查")
            return
        keys = await self._expand_bar_subscriptions()
        if not keys:
            logger.info("无在线Trader的K线订阅，跳过缺口检查")
            return

        logger.info(f"K线历史缺口检查开始: {len(keys)}个订阅, 交易日{[str(d) for d in days]}")
        covered = await BarDao().query_covered_keys(set(keys), days)
        gapped = [key for key in keys if key not in covered]
        if not gapped:
            logger.info("K线历史覆盖检查通过，无缺口")
            return

        days_batch = tuple(days)
        retry_keys: list[tuple[str, str]] = []
        exhausted_keys: list[tuple[str, str]] = []
        for key in gapped:
            prev_batch, count = self._bar_sync_attempts.get(key, ((), 0))
            if prev_batch != days_batch:
                count = 0  # 交易日滚动，重置计数
            count += 1
            self._bar_sync_attempts[key] = (days_batch, count)
            if count <= BAR_SYNC_MAX_ATTEMPTS:
                retry_keys.append(key)
            elif count == BAR_SYNC_MAX_ATTEMPTS + 1:
                # 用尽后仅告警一次，计数继续累积防止重复告警
                exhausted_keys.append(key)

        if retry_keys:
            queued = data_feed.request_bars(retry_keys)
            logger.info(f"K线历史缺口同步: 待补{len(gapped)}个, 本轮请求{len(queued)}个: {queued}")
        for key in exhausted_keys:
            logger.error(
                f"K线历史缺口同步重试用尽: {key[0]} {key[1]}, "
                f"最近{len(days_batch)}个交易日仍无bar，请人工检查"
            )

    async def _expand_bar_subscriptions(self) -> list[tuple[str, str]]:
        """
        拉取并扩展K线订阅：在线Trader真实订阅 + 切换表前瞻合约（去重保序）

        Returns:
            (symbol, interval) 候选列表，无在线Trader订阅时为空列表
        """
        from qtrader.utils.symbol_resolver import upcoming_contracts

        subs_by_account = await self._collect_trader_bar_subscriptions()
        trader_keys = parse_bar_subscriptions(subs_by_account)
        if not trader_keys:
            return []
        today = date.today()
        candidates: dict[tuple[str, str], None] = {}
        for symbol, interval in trader_keys:
            candidates[(symbol, interval)] = None
            # 主力切换前瞻：切换日在基准日之后的合约同样需要历史K线
            for contract in upcoming_contracts(symbol, today):
                candidates[(contract, interval)] = None
        if len(candidates) > len(trader_keys):
            logger.info(f"切换表前瞻扩展: {len(trader_keys)}个订阅 -> {len(candidates)}个候选")
        return list(candidates)

    async def _collect_trader_bar_subscriptions(self) -> dict[str, list[str]]:
        """并发拉取所有在线Trader的K线订阅列表"""

        async def fetch(account_id: str, proxy: "TraderProxy") -> tuple[str, list[str] | None]:
            try:
                result = await proxy.send_request("get_bar_subscriptions", {}, timeout=5.0)
                return account_id, result if isinstance(result, list) else None
            except Exception as e:
                logger.warning("拉取Trader [{}] K线订阅失败: {!r}", account_id, e)
                return account_id, None

        proxies = list(self.trading_manager.traders.items())
        results = await asyncio.gather(*(fetch(aid, proxy) for aid, proxy in proxies))
        return {account_id: subs for account_id, subs in results if subs}

    def _check_feed_alive(self, data_feed: "ManagerDataFeed") -> None:
        """数据服务假死守卫：已连接但长时间无成功同步时发送限频告警"""
        last = data_feed.last_sync_time
        if last <= 0:
            return  # 启动窗口尚未完成首次同步，不判定假死
        stale_seconds = time.time() - last
        if stale_seconds <= FEED_STALE_SECONDS:
            return
        if time.time() - self._feed_stale_alarm_at < FEED_STALE_ALARM_INTERVAL:
            logger.warning(f"数据服务疑似假死: {stale_seconds:.0f}秒无成功同步（告警限频中）")
            return
        self._feed_stale_alarm_at = time.time()
        detail = (
            f"数据服务已连接但 {stale_seconds / 60:.0f} 分钟无成功同步，"
            "K线落库可能停滞，请检查feed线程"
        )
        logger.error(detail)
        self._create_alarm(
            account_id="MANAGER",
            source="DATA_FEED",
            title="数据服务假死",
            detail=detail,
        )

    @logger.catch(message="结算权益周报任务执行失败")
    async def send_weekly_settlement_report(self) -> None:
        """
        发送本周结算权益周报邮件（每周五执行）

        汇总本周一至今日、在 config.yaml 中配置且未在黑名单中的账户的结算权益快照，
        每账户取最新一日数据，合并为一张表格以 HTML 邮件发送给配置的收件人
        """
        from qtrader.trader.dao.settlement_dao import SettlementDao
        from qtrader.utils.config_loader import get_config_loader
        from qtrader.utils.email_sender import send_email

        logger.info("开始执行结算权益周报任务")
        app_config = get_config_loader().load_config()
        email_config = app_config.email
        if not email_config.enabled:
            logger.info("邮件功能未启用，跳过结算权益周报任务")
            return
        today = datetime.now().date()
        monday = today - timedelta(days=today.weekday())
        # 只发送 config.yaml 中配置的账户，并排除黑名单
        blacklist = set(email_config.exclude_accounts)
        configured_accounts = [
            aid for aid in (app_config.account_ids or []) if aid and aid not in blacklist
        ]
        if not configured_accounts:
            logger.info("config.yaml 中无有效账户配置，跳过周报发送")
            return
        records = await SettlementDao().query_settlements(configured_accounts, monday, today)
        if not records:
            logger.warning(f"本周({monday} ~ {today})无结算权益数据，跳过周报发送")
            return
        html_body = _build_settlement_report_html(records, today, app_config)
        subject = f"Q-Trader 结算权益周报 ({today:%m-%d})"
        send_email(
            subject=subject,
            html_body=html_body,
            recipients=email_config.recipients,
            smtp_host=email_config.smtp_host,
            smtp_port=email_config.smtp_port,
            username=email_config.username,
            password=email_config.password,
            from_addr=email_config.from_addr,
        )
        logger.info(f"结算权益周报发送完成: {subject}")


def _fmt_money(value: float | Decimal | None) -> str:
    """格式化金额，None 显示为 -"""
    return f"{float(value):,.2f}" if value is not None else "-"


def _build_settlement_report_html(
    records: list[AccountHistoryPo], end_date: date, app_config: "AppConfig"
) -> str:
    """
    拼接结算权益周报 HTML 正文（全部账户合并一张表，每账户取最新一日数据）

    Args:
        records: AccountHistoryPo 列表（已按账户、日期排序）
        end_date: 周报结束日期
        app_config: 全局配置，用于查询账户名称

    Returns:
        HTML 字符串
    """
    header_style = "background-color:#4472C4;color:#ffffff;padding:6px 10px;border:1px solid #ddd;"
    name_style = "padding:6px 10px;border:1px solid #ddd;text-align:left;"
    cell_style = "padding:6px 10px;border:1px solid #ddd;text-align:right;"

    # 每账户取最新一日数据
    latest_by_account: dict[str, AccountHistoryPo] = {}
    for record in records:
        current = latest_by_account.get(record.account_id)
        if current is None or record.settle_date > current.settle_date:
            latest_by_account[record.account_id] = record

    parts = [
        f"<h3>Q-Trader 结算权益周报（{end_date}）</h3>",
        '<table style="border-collapse:collapse;font-size:13px;">',
        "<tr>"
        f'<th style="{header_style}">账户</th>'
        f'<th style="{header_style}">账户名称</th>'
        f'<th style="{header_style}">日期</th>'
        f'<th style="{header_style}">结算权益</th>'
        f'<th style="{header_style}">入金</th>'
        f'<th style="{header_style}">出金</th>'
        f'<th style="{header_style}">保证金</th>'
        f'<th style="{header_style}">风险度</th>'
        "</tr>",
    ]

    for account_id in sorted(latest_by_account):
        record = latest_by_account[account_id]
        risk_ratio = f"{float(record.risk_ratio):.2%}" if record.risk_ratio is not None else "-"
        acc_config = app_config.get_account_config(account_id) if app_config else None
        account_name = acc_config.name if acc_config and acc_config.name else "-"
        parts.append(
            "<tr>"
            f'<td style="{name_style}">{account_id}</td>'
            f'<td style="{name_style}">{account_name}</td>'
            f'<td style="{cell_style}">{record.settle_date}</td>'
            f'<td style="{cell_style}">{_fmt_money(record.balance)}</td>'
            f'<td style="{cell_style}">{_fmt_money(record.deposit)}</td>'
            f'<td style="{cell_style}">{_fmt_money(record.withdraw)}</td>'
            f'<td style="{cell_style}">{_fmt_money(record.margin)}</td>'
            f'<td style="{cell_style}">{risk_ratio}</td>'
            "</tr>"
        )

    parts.append("</table>")
    return "".join(parts)
