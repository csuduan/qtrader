"""
RSI 可执行策略
基于策略参考 strategy_rsi_demo.py 转换为可执行策略

策略逻辑：
1. 计算短周期和长周期K线的RSI
2. 根据RSI交叉信号产生交易信号
3. 在交易窗口内开仓
4. 设置止盈止损
5. 强制平仓时间平仓

执行：每交易日最多一条Signal（信号即台账，持久化signals表，重启恢复），
基类信号执行引擎逐tick按剩余手数发单——建仓优先激活反向锁腿，止盈/止损/
强平标记exit后一律反向开仓锁仓退出（规避平今费，机制见base_strategy），
跨日未结束信号init时作废退出。锁对子净头寸为0不做清理，
由后续入场激活自然消耗。

回播（replay_strategy直接调on_bar，此时enabled=False）：期间重建的信号
标记virtual不落库，实盘行情到达（on_tick/on_bar且enabled=True）时转正
并落库，引擎随后按最终态补差额；DB恢复的真实信号在回播中被止盈/止损
标记属实盘状态追记，正常落库。
"""

import contextlib
from collections import deque
from datetime import datetime, time
from typing import Any

import numpy as np
from pydantic import Field

from qtrader.models.object import BarData, TickData
from qtrader.trader.strategy.base_strategy import BaseParam, BaseStrategy, Signal
from qtrader.trader.strategy.indicator_mgr import IndicatorManager
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.helpers import (
    _parse_time,
)
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 数值计算精度控制
EPS = 1e-12

# 高波模式（mode=1）常量
HV_ENTRY_BAR_TIME = time(9, 44)  # 09:45收盘对应的M1（其收盘价即09:45时点价格）
HV_MIN_BARS = 15  # 前15分钟完整M1根数
HV_REBOUND_MIN_RET = 0.0035  # 反向回补幅度下限0.35%
HV_PM_CUTOFF = time(12, 0)  # 上午/下午行分界


class RsiParam(BaseParam):
    """RSI策略参数"""

    # RSI参数
    rsi_n: int = Field(default=5, title="RSI周期")  # RSI计算周期
    short_k: int = Field(default=5, title="短周期")  # 短K线周期（分钟）
    long_k: int = Field(default=15, title="长周期")  # 长K线周期（分钟）
    # RSI阈值
    long_threshold: float = Field(default=50.0, title="长RSI阈值")  # 长RSI多头阈值 (对应原L)
    short_threshold: float = Field(default=55.0, title="短RSI阈值")  # 短RSI多头阈值 (对应原S)
    # 交易时间窗口（使用time类型以便时间比较）
    day_start: time = Field(default=time(9, 30, 0), title="日起始时间")  # K线锚点时间
    trade_start_time: time = Field(default=time(10, 0, 0), title="交易开始时间")
    trade_end_time: time = Field(default=time(13, 25, 0), title="交易结束时间")
    # 外部信号过滤
    dir_thr: float = Field(default=0.0, title="方向阈值")  # 信号方向阈值
    used_signal: int = Field(default=0, title="外部信号")  # 外部信号
    # 日内模式：0=普通日RSI，1=高波日开盘动量（09:45判定）
    mode: int = Field(
        default=0,
        title="日内模式",
        json_schema_extra={"choices": [["普通RSI", 0], ["高波模式", 1]]},
    )


class RsiStrategy(BaseStrategy):
    """
    RSI 策略
    """

    def __init__(self, strategy_id: str, strategy_config: StrategyConfig):
        super().__init__(strategy_id, strategy_config)
        # 盘中指标采集器（init时重置，供Manager查询画指标走势图）
        self.indicator_mgr = IndicatorManager()
        logger.info(f"RSI策略 [{strategy_id}] 初始化完成")

    async def init(self, trading_day: datetime) -> bool:
        """策略初始化，将配置字典转换为RsiParam"""
        logger.info(f"策略 [{self.strategy_id}] 初始化...")
        # 基础变量
        self._pending_cmds = []
        self._hist_cmds = {}
        self.trading_day = trading_day
        self.close_profit = 0.0

        # 本策略临时变量
        self.short_k_bars: deque[BarData] = deque()  # 短周期K线（short_k分钟）
        self.long_k_bars: deque[BarData] = deque()  # 长周期K线（long_k分钟）
        self._long_bar_buf: list[BarData] = []  # 长周期K线缓存
        self._short_bar_buf: list[BarData] = []  # 短周期K线缓存

        # 高波模式（mode=1）状态
        self._prev_close: float | None = None  # 昨收（前一交易日最后一根M1收盘）
        self._day_open: float | None = None  # 今开（当日第一根M1开盘价）
        self._day_bar_count: int = 0  # 当日已收到的M1根数
        self._hv_decided: bool = False  # 09:45开仓判断是否已完成（每交易日一次）

        # 创建RsiParam实例
        if self.config.params and len(self.config.params) > 0:
            self.param: RsiParam = RsiParam(**self.config.params)
            self.symbol = self.param.symbol
            self.volume = self.param.volume
            self.param.lock_position = True
        else:
            self.enabled = False
            logger.error(f"策略 [{self.strategy_id}] 未配置参数")
            return False

        # 重置指标采集器，随后的回播/实时on_bar重建当日数据
        self.indicator_mgr.reset(
            trading_day=trading_day,
            symbol=self.symbol,
            mode=self.param.mode,
            params={
                "rsi_n": self.param.rsi_n,
                "short_k": self.param.short_k,
                "long_k": self.param.long_k,
                "long_threshold": self.param.long_threshold,
                "short_threshold": self.param.short_threshold,
                "trade_start_time": str(self.param.trade_start_time),
                "trade_end_time": str(self.param.trade_end_time),
                "take_profit_pct": self.param.take_profit_pct,
                "stop_loss_pct": self.param.stop_loss_pct,
                "force_exit_time": str(self.param.force_exit_time),
            },
        )

        # 加载最近n个交易日的数据（按交易日回数，节假日不占天数）
        hist_start = await self.load_hist_start(self.symbol, self.trading_day, n_days=3)
        hist_bars = await self.load_hist_bars(self.symbol, hist_start, self.trading_day)
        for bar in hist_bars:
            self._resample_kline(bar)
            self._track_hv_bar(bar)
        if self.param.mode == 1 and self._prev_close is not None:
            logger.info(f"策略 [{self.strategy_id}] 昨收(高波口径): {self._prev_close}")
            self.indicator_mgr.update_hv(prev_close=self._prev_close)

        # 恢复信号台账（跨日未结束的作废退出，有成交的由执行引擎锁仓退出）
        await self._load_signals()
        self._expire_stale_signals()

        self.inited = True
        logger.info(f"策略 [{self.strategy_id}] 初始化完成")
        return True

    def _current_signal(self) -> Signal | None:
        """今日信号（日内策略每交易日最多一条）"""
        today = self._today_str()
        return next((s for s in self.signals if s.entry_date == today), None)

    def _expire_stale_signals(self) -> None:
        """跨日未结束信号作废退出（日内策略信号当日必结束；有建仓成交的由引擎锁仓退出）"""
        today = self._today_str()
        stale = [
            s for s in self.signals if s.entry_date and s.entry_date < today and not s.exit_date
        ]
        for s in stale:
            s.exit_date = today
            s.exit_reason = "跨日作废退出"
            logger.warning(f"策略 [{self.strategy_id}] 跨日信号作废退出: {s.signal_id}")
        if stale:
            self._save_signals_bg()

    def update_params(self, params: dict[str, Any]) -> None:
        """
        更新策略参数（只更新内存，不写入文件）
        Args:
            params: 要更新的参数字典
        """
        # 时间类型参数先解析为 time 对象，其余交给基类处理（含合约切换同步）
        for key in ["trade_start_time", "trade_end_time", "force_exit_time", "day_start"]:
            if key in params and isinstance(params[key], str):
                params[key] = _parse_time(params[key])
        # mode 从CSV/API传入可能是字符串
        if "mode" in params and isinstance(params["mode"], str):
            with contextlib.suppress(ValueError):
                params["mode"] = int(params["mode"])
        super().update_params(params)

    def _on_symbol_changed(self, old_symbol: str) -> None:
        """换月后清理老合约K线缓存，避免新旧合约数据混算"""
        self.short_k_bars.clear()
        self.long_k_bars.clear()
        self._long_bar_buf.clear()
        self._short_bar_buf.clear()
        # 高波价格基准基于老合约行情，清理后新合约数据不足时按缺数空仓处理
        self._prev_close = None
        self._day_open = None
        self._day_bar_count = 0
        # 指标数据基于老合约行情，清空待回播重建
        self.indicator_mgr.clear()
        logger.info(
            f"策略 [{self.strategy_id}] 已清理老合约 {old_symbol} 的K线缓存，"
            f"新合约 {self.symbol} 将重新累积指标数据"
        )

    async def on_tick(self, tick: TickData) -> None:
        """Tick行情回调：信号执行引擎逐tick向信号目标收敛"""
        if tick.symbol != self.symbol:
            return
        self._promote_virtual_signals()
        await self.execute_signals()

    def _promote_virtual_signals(self) -> None:
        """
        实盘行情到达（enabled=True时的live事件），回播重建的虚拟信号转实盘并落库。
        回播期间（enabled=False，仅replay_strategy直接调on_bar）产生的信号不落库，
        避免把"假如全天在线"的推演台账当成实盘事实持久化。
        """
        promoted = [s for s in self.signals if s.virtual]
        if not promoted:
            return
        for s in promoted:
            s.virtual = False
            logger.info(f"策略 [{self.strategy_id}] 虚拟信号转实盘: {s}")
        self._save_signals_bg()

    async def on_bar(self, bar: BarData) -> None:
        """K线行情回调"""
        try:
            # 只处理指定合约的K线
            if bar.symbol != self.symbol:
                return
            if self.enabled:
                self._promote_virtual_signals()

            logger.info(
                f"策略 [{self.strategy_id}] 收到新bar: {bar.symbol} {bar.interval} {bar.datetime} open：{bar.open_price} close:{bar.close_price} update:{bar.update_time} type:{bar.type}"
            )
            # 重新生成K线
            short_bar, long_bar = self._resample_kline(bar)
            bar_time = bar.datetime.time()
            # 强制平仓检查（使用原始K线时间，两模式共用）
            self._apply_force_exit(bar_time, bar.close_price)

            if self.param.mode == 1:
                await self._on_bar_high_vol(bar, bar_time, short_bar)
            else:
                await self._on_bar_rsi(bar, bar_time, short_bar)
        except Exception:
            logger.exception("策略 [{}] on_bar 异常", self.strategy_id)

    def _apply_force_exit(self, bar_time: time, close_price: float) -> None:
        """强平检查：到达强平时间且信号未结束时强制结束信号"""
        sig = self._current_signal()
        if sig and sig.side != 0 and not sig.exit_time and bar_time >= self.param.force_exit_time:
            sig.exit_price = close_price
            sig.exit_time = bar_time
            sig.exit_date = self._today_str()
            sig.exit_reason = "FORCE"
            self._record_signal_event("EXIT", sig.side, close_price, bar_time, "FORCE")
            self._save_signals_bg()
            logger.info(f"策略 [{self.strategy_id}] 信号结束: {sig}")

    async def _on_bar_high_vol(
        self, bar: BarData, bar_time: time, short_bar: BarData | None
    ) -> None:
        """
        高波模式（mode=1）bar处理：停用RSI开仓，09:45开盘动量判断，
        无固定止盈，止损以完整5分钟K线收盘确认
        """
        self._track_hv_bar(bar)

        # 指标采集：当日bar与最新价格基准
        if self._is_day_bar(bar):
            self.indicator_mgr.update_hv(prev_close=self._prev_close, day_open=self._day_open)
            self.indicator_mgr.record_bar(bar)

        # 止损检查：仅在完整5分钟K线形成时以收盘价确认
        sig = self._current_signal()
        if sig and sig.side != 0 and not sig.exit_time and short_bar is not None:
            exit_reason = self._check_hv_exit_conditions(short_bar.close_price, sig)
            if exit_reason:
                sig.exit_price = short_bar.close_price
                sig.exit_time = bar_time
                sig.exit_date = self._today_str()
                sig.exit_reason = exit_reason
                self._record_signal_event(
                    "EXIT", sig.side, short_bar.close_price, bar_time, exit_reason
                )
                self._save_signals_bg()
                logger.info(f"策略 [{self.strategy_id}] 信号结束: {sig}")

        if sig:
            # 已经有信号了，当天不再产生新信号了
            return

        # 09:45开盘动量判断（每品种每日最多一笔）
        side = self._try_hv_entry(bar)
        if side != 0:
            sig = Signal(
                signal_id=self._new_signal_id(self._today_str()),
                symbol=self.symbol,
                entry_date=self._today_str(),
                entry_price=bar.close_price,
                entry_time=bar_time,
                entry_volume=side * self.volume,
                virtual=not self.enabled,  # 回播期间产生的是虚拟信号，实盘行情到达后转正落库
            )
            self.signals.append(sig)
            self._save_signals_bg()
            self._record_signal_event("ENTRY", side, bar.close_price, bar_time)
            logger.info(f"策略 [{self.strategy_id}] 高波信号开始: {sig}")

    async def _on_bar_rsi(self, bar: BarData, bar_time: time, short_bar: BarData | None) -> None:
        """普通日RSI模式（mode=0）bar处理：原有RSI信号路径"""
        # 指标采集：当日bar及短周期K线形成时点的RSI值
        if self._is_day_bar(bar):
            rsi_short, rsi_long = self._calc_rsi_pair() if short_bar is not None else (None, None)
            self.indicator_mgr.record_bar(bar, rsi_short=rsi_short, rsi_long=rsi_long)

        # 止盈止损检查
        sig = self._current_signal()
        if sig and sig.side != 0 and not sig.exit_time:
            exit_reason = self._check_exit_conditions(bar.close_price, sig)
            if exit_reason:
                sig.exit_price = bar.close_price
                sig.exit_time = bar_time
                sig.exit_date = self._today_str()
                sig.exit_reason = exit_reason
                self._record_signal_event("EXIT", sig.side, bar.close_price, bar_time, exit_reason)
                self._save_signals_bg()
                logger.info(f"策略 [{self.strategy_id}] 信号结束: {sig}")

        if sig:
            # 已经有信号了，当天不再产生新信号了
            return

        # 每次产生新的short_bar，进行后续信号计算
        if short_bar is None:
            return

        # 检查交易窗口（使用重采样后的短K线时间）
        if not (
            self.param.trade_start_time <= short_bar.datetime.time() < self.param.trade_end_time
        ):
            return

        # 计算RSI并生成信号
        side = self._generate_signal()
        # 检查信号有效性
        if side == 0 or not self._check_external_signal_filter(side):
            return

        # 记录信号（附满足的条件公式，供指标图展示信号原因）
        entry_reason = self._rsi_entry_reason(side)
        sig = Signal(
            signal_id=self._new_signal_id(self._today_str()),
            symbol=self.symbol,
            entry_date=self._today_str(),
            entry_price=bar.close_price,
            entry_time=bar_time,
            entry_volume=side * self.volume,
            entry_reason=entry_reason,
            virtual=not self.enabled,  # 回播期间产生的是虚拟信号，实盘行情到达后转正落库
        )
        self.signals.append(sig)
        self._save_signals_bg()
        self._record_signal_event("ENTRY", side, bar.close_price, bar_time, entry_reason)
        logger.info(f"策略 [{self.strategy_id}] 信号开始: {sig}")

    def _rsi_entry_reason(self, side: int) -> str:
        """RSI开仓条件公式文字（指标图展示用），如：长RSI62.30>50 且 短RSI71.50>55"""
        rsi_short, rsi_long = self._calc_rsi_pair()
        if rsi_short is None or rsi_long is None:
            return ""
        if side == 1:
            return (
                f"长RSI{rsi_long:.2f}>{self.param.long_threshold:g} 且 "
                f"短RSI{rsi_short:.2f}>{self.param.short_threshold:g}"
            )
        return (
            f"长RSI{rsi_long:.2f}<{100 - self.param.long_threshold:g} 且 "
            f"短RSI{rsi_short:.2f}<{100 - self.param.short_threshold:g}"
        )

    def _track_hv_bar(self, bar: BarData) -> None:
        """追踪高波模式所需行情：昨收候选、今开、当日M1计数"""
        if self.trading_day and bar.datetime.date() == self.trading_day.date():
            if self._day_open is None and bar.datetime.time() == self.param.day_start:
                self._day_open = bar.open_price
            self._day_bar_count += 1
        else:
            # 历史交易日按时间升序持续刷新，最终保留前一交易日最后一根M1收盘
            self._prev_close = bar.close_price

    def _is_day_bar(self, bar: BarData) -> bool:
        """是否为当交易日日盘bar（夜盘/历史bar不入指标图）"""
        return (
            self.trading_day is not None
            and bar.datetime.date() == self.trading_day.date()
            and bar.datetime.time() >= self.param.day_start
        )

    def _record_signal_event(
        self, event_type: str, side: int, price: float, bar_time: time, reason: str = ""
    ) -> None:
        """记录信号开/结束事件到指标采集器"""
        self.indicator_mgr.record_event(bar_time.strftime("%H:%M"), event_type, side, price, reason)

    def get_indicators(self) -> dict[str, Any] | None:
        """获取当日盘中指标数据（供Manager查询画指标走势图）"""
        return self.indicator_mgr.to_dict()

    def _try_hv_entry(self, bar: BarData) -> int:
        """
        高波日09:45开盘动量开仓判断（每交易日仅判断一次）

        Args:
            bar: 当前M1 K线

        Returns:
            signal: 交易方向 (1开多, -1开空, 0不开仓)
        """
        if self._hv_decided or bar.datetime.time() != HV_ENTRY_BAR_TIME:
            return 0
        self._hv_decided = True

        if self.param.trade_start_time >= HV_PM_CUTOFF:
            logger.info(f"策略 [{self.strategy_id}] 高波日下午行不开仓")
            self.indicator_mgr.update_hv(decided=True, side=0, reason="下午行不开仓")
            return 0

        if self._prev_close is None or self._day_open is None or self._day_bar_count < HV_MIN_BARS:
            logger.warning(
                f"策略 [{self.strategy_id}] 高波判断数据不足，按空仓处理: "
                f"昨收={self._prev_close}, 今开={self._day_open}, 当日M1数={self._day_bar_count}"
            )
            self.indicator_mgr.update_hv(decided=True, side=0, reason="行情数据不足，按空仓处理")
            return 0

        side = hv_side(self._day_open, self._prev_close, bar.close_price)
        gap = _sign(self._day_open - self._prev_close)
        move = _sign(bar.close_price - self._day_open)
        abs_ret15 = abs(bar.close_price / self._day_open - 1)
        self.indicator_mgr.update_hv(
            decided=True,
            close_0945=bar.close_price,
            gap=gap,
            move=move,
            abs_ret15=round(abs_ret15, 6),
            side=side,
            reason=self._hv_reason(gap, move, abs_ret15, side),
        )
        logger.info(
            f"策略 [{self.strategy_id}] 高波09:45判定: 昨收={self._prev_close}, "
            f"今开={self._day_open}, 09:45收盘={bar.close_price}, 方向={side}"
        )
        return side

    @staticmethod
    def _hv_reason(gap: int, move: int, abs_ret15: float, side: int) -> str:
        """高波09:45判定结论文字（指标图展示用）"""
        direction = "做多" if side == 1 else "做空"
        if side != 0 and gap * move > 0:
            return f"跳空与开盘动量同向，顺势{direction}"
        if side != 0:
            return f"反向回补成立：幅度{abs_ret15:.2%}≥{HV_REBOUND_MIN_RET:.2%}且已越过昨收，{direction}"
        if gap * move < 0:
            return f"反向但回补条件不满足（幅度{abs_ret15:.2%}），空仓"
        return "跳空与开盘动量不同向，空仓"

    def _check_hv_exit_conditions(self, current_price: float, signal: Signal) -> str | None:
        """
        高波模式退出检查：无固定止盈，仅按品种止损率检查止损（5分钟K线收盘确认）

        Args:
            current_price: 完整5分钟K线收盘价
            signal: 当前信号

        Returns:
            退出原因 ("SL"/None)
        """
        open_price = signal.entry_price or current_price
        if signal.side == 1:
            profit_pct = (current_price - open_price) / open_price
        else:
            profit_pct = (open_price - current_price) / open_price
        if profit_pct <= -self.param.stop_loss_pct:
            logger.info(
                f"策略 [{self.strategy_id}] 高波止损: 当前价格={current_price:.2f}, "
                f"开仓价格={open_price:.2f}, 亏损率={profit_pct:.4f}"
            )
            return "SL"
        return None

    def _resample_kline(self, bar: BarData) -> tuple[BarData | None, BarData | None]:
        """
        K线重采样（09:30锚定）
        只有在收集齐该时间段内所有M1 bar后才产生新的重采样bar。
        例如M5需要收集齐9:30-9:34的5根M1 bar后，才产生9:30的M5 bar。

        Returns:
            (short_k_bar, long_k_bar) 或 (None, None) 如果还不能形成K线
        """

        bar_time = bar.datetime.time()

        # 计算分钟索引（从09:30开始）
        minute_of_day = bar_time.hour * 60 + bar_time.minute
        anchor_minute = self.param.day_start.hour * 60 + self.param.day_start.minute
        min_idx = minute_of_day - anchor_minute

        # 跳过09:30之前的数据
        if min_idx < 0:
            return None, None

        short_bar = None
        long_bar = None
        self._short_bar_buf.append(bar)
        self._long_bar_buf.append(bar)
        if (min_idx + 1) % self.param.short_k == 0 and len(self._short_bar_buf) > 0:
            # 产生新的shortbar
            short_bar = BarData(
                symbol=bar.symbol,
                interval=bar.interval,
                datetime=bar.datetime,
                open_price=self._short_bar_buf[0].open_price,
                high_price=max(b.high_price for b in self._short_bar_buf),
                low_price=min(b.low_price for b in self._short_bar_buf),
                close_price=self._short_bar_buf[-1].close_price,
                volume=sum(b.volume for b in self._short_bar_buf),
                update_time=bar.update_time,
            )
            self.short_k_bars.append(short_bar)
            self._short_bar_buf.clear()
            logger.info(f"策略 [{self.strategy_id}] 产生新的short_bar: {short_bar}")

        if (min_idx + 1) % self.param.long_k == 0 and len(self._long_bar_buf) > 0:
            # 产生新的longbar
            long_bar = BarData(
                symbol=bar.symbol,
                interval=bar.interval,
                datetime=bar.datetime,
                open_price=self._long_bar_buf[0].open_price,
                high_price=max(b.high_price for b in self._long_bar_buf),
                low_price=min(b.low_price for b in self._long_bar_buf),
                close_price=self._long_bar_buf[-1].close_price,
                volume=sum(b.volume for b in self._long_bar_buf),
                update_time=bar.update_time,
            )
            self.long_k_bars.append(long_bar)
            self._long_bar_buf.clear()
            logger.info(f"策略 [{self.strategy_id}] 产生新的long_bar: {long_bar}")

        return short_bar, long_bar

    def _calc_rsi_pair(self) -> tuple[float | None, float | None]:
        """计算当前短/长周期RSI（各自独立，数据不足或结果无效时为None）"""
        min_bars_needed = self.param.rsi_n + 1

        rsi_short = None
        if len(self.short_k_bars) >= min_bars_needed:
            short_prices = [b.close_price for b in list(self.short_k_bars)[-min_bars_needed:]]
            value = calc_rsi_sma(short_prices, self.param.rsi_n)
            if np.isfinite(value):
                rsi_short = value

        rsi_long = None
        if len(self.long_k_bars) >= min_bars_needed:
            long_prices = [b.close_price for b in list(self.long_k_bars)[-min_bars_needed:]]
            value = calc_rsi_sma(long_prices, self.param.rsi_n)
            if np.isfinite(value):
                rsi_long = value

        return rsi_short, rsi_long

    def _generate_signal(self) -> int:
        """
        生成交易信号

        Returns:
            signal: 交易信号 (1-开多 -1-开空 0-无信号)
        """
        rsi_short, rsi_long = self._calc_rsi_pair()
        if rsi_short is None or rsi_long is None:
            return 0

        # 多头信号：长周期RSI > long_threshold 且 短周期RSI > short_threshold
        if rsi_long > self.param.long_threshold and rsi_short > self.param.short_threshold:
            logger.info(f"RSI多头信号: rsi_long={rsi_long:.2f}, rsi_short={rsi_short:.2f}")
            return 1

        # 空头信号：长周期RSI < (100-long_threshold) 且 短周期RSI < (100-short_threshold)
        if rsi_long < (100 - self.param.long_threshold) and rsi_short < (
            100 - self.param.short_threshold
        ):
            logger.info(f"RSI空头信号: rsi_long={rsi_long:.2f}, rsi_short={rsi_short:.2f}")
            return -1

        return 0

    def _check_external_signal_filter(self, side: int) -> bool:
        """
        检查外部信号方向过滤

        Args:
            side: 交易方向 (1多头, -1空头)

        Returns:
            bool: 是否通过过滤
        """
        if not self.param:
            return True

        ext_signal = self.param.used_signal
        # dir_thr = self.param.dir_thr

        # # 根据阈值确定外部方向
        # if ext_signal >= dir_thr:
        #     ext_dir = 1
        # elif ext_signal <= -dir_thr:
        #     ext_dir = -1
        # else:
        #     ext_dir = 0

        # # 检查是否匹配
        # if ext_dir == 0:
        #     # 信号方向为0，当天不交易
        #     logger.debug(f"策略 [{self.strategy_id}] 外部信号为0，不交易")
        #     return False

        # if ext_dir != side:
        #     # 方向不匹配
        #     logger.debug(
        #         f"策略 [{self.strategy_id}] 方向不匹配: RSI方向={side}, 外部方向={ext_dir}"
        #     )
        #     return False

        return ext_signal != 0 and ext_signal == side

    def _check_exit_conditions(self, current_price: float, signal: Signal) -> str | None:
        """
        检查止盈止损条件

        Args:
            current_price: 当前价格

        Returns:
            退出原因 ("TP"/"SL"/None)
        """

        open_price = signal.entry_price or current_price
        if signal.side == 1:
            # 多头仓位
            profit_pct = (current_price - open_price) / open_price
            if profit_pct >= self.param.take_profit_pct:
                logger.info(
                    f"策略 [{self.strategy_id}] 多头止盈:  当前价格={current_price:.2f}, 开仓价格={open_price:.2f}, 盈利率={profit_pct:.2}"
                )
                return "TP"
            if profit_pct <= -self.param.stop_loss_pct:
                logger.info(
                    f"策略 [{self.strategy_id}] 多头止损:  当前价格={current_price:.2f}, 开仓价格={open_price:.2f}, 亏损率={profit_pct:.2}"
                )
                return "SL"
        else:
            # 空头仓位
            profit_pct = (open_price - current_price) / open_price
            if profit_pct >= self.param.take_profit_pct:
                logger.info(
                    f"策略 [{self.strategy_id}] 空头止盈:  当前价格={current_price:.2f}, 开仓价格={open_price:.2f}, 盈利率={profit_pct:.2}"
                )
                return "TP"
            if profit_pct <= -self.param.stop_loss_pct:
                logger.info(
                    f"策略 [{self.strategy_id}] 空头止损:  当前价格={current_price:.2f}, 开仓价格={open_price:.2f}, 亏损率={profit_pct:.2}"
                )
                return "SL"

        return None


def _sign(x: float) -> int:
    """符号函数：返回 -1、0 或 1"""
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def hv_side(open_px: float, prev_close: float, close_0945: float) -> int:
    """
    高波日09:45开盘动量方向（对接说明定稿口径）

    跳空方向与前15分钟方向同向时顺势开仓；反向时须同时满足
    09:45价格已回到或越过昨收、且前15分钟绝对涨跌幅不低于0.35%，
    才沿回补方向开仓；其他情况空仓。

    Args:
        open_px: 当日开盘价
        prev_close: 昨收价
        close_0945: 09:45收盘价（前15分钟K线收盘）

    Returns:
        方向 (1做多, -1做空, 0空仓)
    """
    gap = _sign(open_px - prev_close)
    move = _sign(close_0945 - open_px)
    abs_ret15 = abs(close_0945 / open_px - 1)

    if gap * move > 0:
        return move
    if gap * move < 0 and move * (close_0945 - prev_close) >= 0 and abs_ret15 >= HV_REBOUND_MIN_RET:
        return move
    return 0


def roll_mean_right(values: list[float], n: int) -> float:
    """右对齐滚动均值（忽略非有限值）"""
    a = np.array(values, dtype=float)
    L = a.shape[0]

    if n <= 0 or n > L:
        return np.nan
    if n == 1:
        return float(a[-1])

    # 识别有效（有限）值
    finite_mask = np.isfinite(a)
    a2 = np.where(finite_mask, a, 0.0)

    # 计算累积和和累积计数
    cs = np.concatenate(([0.0], np.cumsum(a2)))
    cn = np.concatenate(([0], np.cumsum(finite_mask.astype(int))))

    # 计算滚动均值
    s = cs[L] - cs[L - n]
    k = cn[L] - cn[L - n]

    if k <= 0:
        return np.nan
    return float(s / k)


def calc_rsi_sma(values: list[float], n: int) -> float:
    """使用 SMA 口径的 RSI"""

    c = np.array(values, dtype=float)
    d = np.diff(c)

    # 分离上涨和下跌幅度
    U = np.maximum(d, 0)
    D = np.maximum(-d, 0)

    # 计算上涨和下跌的滚动均值
    AU = roll_mean_right(U.tolist(), n)
    AD = roll_mean_right(D.tolist(), n)

    if not np.isfinite(AU) or not np.isfinite(AD):
        return np.nan

    # 计算相对强度
    RS = AU / max(AD, EPS)

    # 转换为RSI值
    return 100.0 * RS / (1.0 + RS)
