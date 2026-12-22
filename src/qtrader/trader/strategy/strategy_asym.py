"""
ASYM 股指择时策略

信号：早盘窗口（09:31-11:30，结束时刻口径）结束后计算
    ASYM = ln(H / O) + ln(L / O)
O 为窗口首根分钟线开盘价，H/L 为窗口最高/最低价。
IC：ASYM > +0.004 做多，ASYM < -0.006 做空；
IM：ASYM > +0.006 做多，ASYM < -0.008 做空；
其余情况（含刚好等于阈值）当日不新增批次。

建仓/退出（14:45换仓制）：早盘判定后，14:45比较今日信号方向与存量批次——
批次最多存活一夜：同向则纸面结转（旧批次按换仓基准价退出、新批次同价
入场，台账对倒零交易）；反向或无信号则真实退出存量批次（在原入场合约
按账户今仓动态选平仓/锁仓），有信号时同时新建当日批次（入场激活优先：
持仓有锁对子反向腿时平仓激活代替开仓，不足再开仓）。
换月后老合约上的存量批次于次日14:45强制迁移（平旧开新同向批次）。
同一合约同向批次叠仓、反向批次按净额抵消，由分合约持仓自然体现。

退出平仓（动态平今规避）：换仓时本策略当日零交易，存量批次均为昨仓，
退出前查账户级当日同方向今仓——为0（常规情形）直接平仓即平昨；
>0（同账户RSI/手动单当日已开仓）改反向开仓锁仓免平今，锁对子由
后续入场激活消耗。仅中金所适用（其他交易所平今为显式CLOSETODAY
或先进先出规则，引擎自动直接平仓）。

信号即批次：每批对应一条统一 Signal（entry_volume 带符号表达方向），
信号与报单cmd一对多——建仓/平仓指令失败或未成交时，后续bar自动重发剩余手数，
成交回报按 cmd.signal_id 路由累计回填。

系统 M1 为开始时刻标记，与交付口径（结束时刻标记）对应关系：
- 早盘窗口 09:31-11:30 ↔ 系统bar 09:30-11:29
- 14:45 换仓时点 ↔ 14:44 bar 收盘

信号状态持久化在策略缓存文件（state_cache，按账户分目录），重启后恢复，
"下一交易日到期"由每日策略重置（init）自然推进，周末/节假日自动顺延，无需交易日历。
"""

import math
from datetime import datetime, time
from typing import Any

from pydantic import Field

from qtrader.models.object import BarData, TickData
from qtrader.trader.strategy.base_strategy import BaseParam, BaseStrategy, Signal, SignalStatus
from qtrader.trader.strategy.indicator_mgr import IndicatorManager
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 早盘窗口（系统M1开始时刻口径）
MORNING_START_BAR = time(9, 30)  # 窗口首根（结束口径09:31）
MORNING_END_BAR = time(11, 29)  # 窗口末根（结束口径11:30）
MORNING_BARS = 120  # 早盘窗口完整M1根数
MIN_MORNING_BARS = 110  # 早盘最低可判定根数：达到即通过，不足不新增批次（CTP行情偶发丢bar）
ROLL_BAR = time(14, 44)  # 换仓触发bar（其收盘即14:45时点价）

# 品种默认阈值：(做多阈值, 做空阈值幅度)
VARIETY_THRESHOLDS: dict[str, tuple[float, float]] = {
    "IC": (0.004, 0.006),
    "IM": (0.006, 0.008),
}

# 指标图模式标识（0/1为RSI双阈值/高波模式）
INDICATOR_MODE = 2


class AsymParam(BaseParam):
    """ASYM策略参数"""

    # 阈值配置为0时按品种默认值（IC: 0.004/0.006, IM: 0.006/0.008）
    asym_long_thr: float = Field(default=0.0, title="做多阈值")
    asym_short_thr: float = Field(default=0.0, title="做空阈值")


def asym_side(asym: float, long_thr: float, short_thr: float) -> int:
    """
    ASYM信号方向（严格大于/小于，等于阈值不新增批次）

    Args:
        asym: 当日上午ASYM值
        long_thr: 做多阈值（正数）
        short_thr: 做空阈值幅度（正数）

    Returns:
        方向 (1做多, -1做空, 0不新增)
    """
    if asym > long_thr:
        return 1
    if asym < -short_thr:
        return -1
    return 0


class AsymStrategy(BaseStrategy):
    """
    ASYM 股指择时策略

    IC/IM 各配置一个策略实例，独立计算信号和持仓。
    信号列表即批次台账：14:45换仓——批次最多存活一夜，同向纸面结转（零交易），
    反向/无信号真实退出。
    """

    def __init__(self, strategy_id: str, strategy_config: StrategyConfig):
        super().__init__(strategy_id, strategy_config)
        self._long_thr: float = 0.0
        self._short_thr: float = 0.0
        self.indicator_mgr = IndicatorManager()
        self._reset_day_state()
        logger.info(f"ASYM策略 [{strategy_id}] 初始化完成")

    def _reset_day_state(self) -> None:
        """重置当日状态（早盘累积与信号，批次状态不受影响）"""
        self._m_open: float | None = None  # 早盘窗口首根开盘价
        self._m_high: float = 0.0
        self._m_low: float = 0.0
        self._m_count: int = 0  # 早盘窗口已收M1根数
        self._today_asym: float | None = None
        self._today_signal: int = 0
        self._signal_decided: bool = False

    async def init(self, trading_day: datetime) -> bool:
        """策略初始化：重置当日状态并从策略缓存恢复信号（批次）"""
        logger.info(f"策略 [{self.strategy_id}] 初始化...")
        self.inited = True
        self._pending_cmds = []
        self._hist_cmds = {}
        self.trading_day = trading_day

        if not self.config.params:
            self.enabled = False
            logger.error(f"策略 [{self.strategy_id}] 未配置参数")
            return False
        self.param: AsymParam = AsymParam(**self.config.params)
        # 平仓动态平今规避（账户有当日同向今仓时锁仓，否则直接平平昨）
        self.param.lock_position = True
        resolved = self._resolve_param_symbol(self.param.symbol)
        if resolved is None:
            # 连续代码解析失败，拒绝init避免跑在不存在的合约上
            self.enabled = False
            logger.error(
                f"策略 [{self.strategy_id}] 主力连续代码解析失败，拒绝init: {self.param.symbol}"
            )
            return False
        self.symbol = resolved
        self.volume = self.param.volume

        self._resolve_thresholds()
        self._reset_day_state()
        # 分段回放的后续段保留前段指标数据（两日行情连续展示）；
        # 回放首段（采集器仍是回放前的当日数据）与实时init照常重置
        keep_history = self._replaying and self.indicator_mgr.trading_day < trading_day.strftime(
            "%Y-%m-%d"
        )
        self.indicator_mgr.reset(
            trading_day,
            self.symbol,
            INDICATOR_MODE,
            {
                "asym_long_thr": self._long_thr,
                "asym_short_thr": self._short_thr,
                "morning_start": MORNING_START_BAR.strftime("%H:%M"),
                "morning_end": MORNING_END_BAR.strftime("%H:%M"),
                "roll_time": ROLL_BAR.strftime("%H:%M"),
            },
            keep_history=keep_history,
        )
        self._load_signals()

        carried = self._carried_signals()
        if carried:
            logger.info(
                f"策略 [{self.strategy_id}] 结转批次(14:45换仓判定): "
                f"{[(s.entry_date, s.symbol, s.entry_volume) for s in carried]}"
            )
        logger.info(f"策略 [{self.strategy_id}] 初始化完成")
        return True

    def _resolve_thresholds(self) -> None:
        """解析阈值：参数优先，未配置（0）时按品种默认"""
        variety = "".join(ch for ch in self.symbol if ch.isalpha()).upper()
        default = VARIETY_THRESHOLDS.get(variety)
        self._long_thr = self.param.asym_long_thr or (default[0] if default else 0.0)
        self._short_thr = self.param.asym_short_thr or (default[1] if default else 0.0)
        if self._long_thr <= 0 or self._short_thr <= 0:
            logger.error(f"策略 [{self.strategy_id}] 未知品种 {variety} 且未配置阈值，信号停用")
        else:
            logger.info(f"策略 [{self.strategy_id}] ASYM阈值: +{self._long_thr}/-{self._short_thr}")

    def _carried_signals(self) -> list[Signal]:
        """结转批次：建仓日早于今日的未了结信号（周末/节假日由init自然顺延）"""
        today = self._today_str()
        return [
            s
            for s in self.signals
            if s.entry_date < today and (not s.exit_date or self._exit_remaining(s) > 0)
        ]

    def _today_signal_record(self) -> Signal | None:
        """今日已建的信号（每交易日最多一条）"""
        today = self._today_str()
        return next((s for s in self.signals if s.entry_date == today), None)

    async def on_tick(self, tick: TickData) -> None:
        """Tick行情回调：信号执行引擎逐tick向信号目标收敛（与RSI一致；恢复交易后的回播补差经此触发）"""
        if tick.symbol != self.symbol:
            return
        await self.execute_signals()

    async def on_bar(self, bar: BarData) -> bool:
        """K线行情回调（仅接收当前主力合约bar）"""
        try:
            if self.trading_day is None or bar.datetime.date() != self.trading_day.date():
                return False
            if not await super().on_bar(bar):  # 合约过滤+收bar日志（基类）
                return False
            bar_time = bar.datetime.time()

            # 早盘窗口累积（09:30-11:29）
            if MORNING_START_BAR <= bar_time <= MORNING_END_BAR:
                if bar_time == MORNING_START_BAR:
                    self._m_open = bar.open_price
                    self._m_high = bar.high_price
                    self._m_low = bar.low_price
                    self._m_count = 0
                if self._m_open is not None:
                    self._m_high = max(self._m_high, bar.high_price)
                    self._m_low = min(self._m_low, bar.low_price)
                    self._m_count += 1

            # 早盘窗口结束后计算ASYM信号（每交易日一次）
            if not self._signal_decided and bar_time >= MORNING_END_BAR:
                self._decide_signal()

            # 指标采集：当日bar及ASYM值（窗口内为瞬时值，判定后定格）
            self.indicator_mgr.record_bar(bar, digits=6, asym=self._current_asym())

            # 14:45换仓：同向纸面结转（零交易），反向/无信号退出结转批次并按需新建当日批次
            # （回放中同样执行换仓推演以重建批次台账，报单在send_order_cmds层被抑制）
            if (self.enabled or self._replaying) and bar_time >= ROLL_BAR:
                await self._ensure_roll(bar)
            return True
        except Exception:
            logger.exception("策略 [{}] on_bar 异常", self.strategy_id)
            return False

    def _current_asym(self) -> float | None:
        """当前ASYM值：判定后取定格值，早盘窗口内取截至当前的瞬时值"""
        if self._signal_decided:
            return self._today_asym
        if self._m_open is None or self._m_high <= 0 or self._m_low <= 0:
            return None
        return math.log(self._m_high / self._m_open) + math.log(self._m_low / self._m_open)

    def _signal_reason(self, asym: float) -> str:
        """信号判定依据文本（满足/未满足的条件）"""
        if self._today_signal == 1:
            return f"ASYM {asym:+.6f} > +{self._long_thr:g} → 做多"
        if self._today_signal == -1:
            return f"ASYM {asym:+.6f} < -{self._short_thr:g} → 做空"
        return f"ASYM {asym:+.6f} 未越阈(+{self._long_thr:g}/-{self._short_thr:g}) → 无新仓"

    def _decide_signal(self) -> None:
        """早盘窗口结束，计算ASYM并判定当日信号"""
        self._signal_decided = True
        self._today_signal = 0
        self._resolve_thresholds()  # 参数热更新后重新解析
        if self._long_thr <= 0 or self._short_thr <= 0:
            logger.error(f"策略 [{self.strategy_id}] 阈值未配置，今日不新增批次")
            self.indicator_mgr.update_summary(decided=True, signal=0, reason="阈值未配置，无信号")
            return
        if self._m_open is None or self._m_count < MIN_MORNING_BARS:
            logger.warning(
                f"策略 [{self.strategy_id}] 早盘数据不足"
                f"({self._m_count}/{MORNING_BARS})，低于{MIN_MORNING_BARS}根，今日不新增批次"
            )
            self.indicator_mgr.update_summary(
                decided=True,
                signal=0,
                reason=f"早盘数据不足({self._m_count}/{MORNING_BARS})，无信号",
            )
            return
        asym = math.log(self._m_high / self._m_open) + math.log(self._m_low / self._m_open)
        self._today_asym = asym
        self._today_signal = asym_side(asym, self._long_thr, self._short_thr)
        self.indicator_mgr.update_summary(
            decided=True,
            o=self._m_open,
            h=self._m_high,
            low=self._m_low,
            asym=round(asym, 6),
            signal=self._today_signal,
            reason=self._signal_reason(asym),
        )
        logger.info(
            f"策略 [{self.strategy_id}] ASYM判定: O={self._m_open} H={self._m_high} "
            f"L={self._m_low} ASYM={asym:.6f} 阈值(+{self._long_thr}/-{self._short_thr}) "
            f"信号={self._today_signal}"
        )

    async def _ensure_roll(self, bar: BarData) -> None:
        """14:45换仓（先入场后退出：入场激活优先、不足再开仓；退出按账户今仓动态选开平）"""
        await self._ensure_entry(bar)
        await self._ensure_exits(bar)

    async def replay_trading_days(self, trading_date: datetime) -> list[datetime]:
        """[上一交易日, 当日]：批次隔夜（最多存活一夜），从前一交易日起回放可完整重建台账"""
        prev_start = await self.load_hist_start(self.symbol, trading_date, n_days=1)
        days = []
        if prev_start.date() < trading_date.date():
            days.append(prev_start)
        days.append(trading_date)
        return days

    async def clear_signals_for_replay(self) -> None:
        """回播前清除全部信号及在途指令（含结转批次），回播从上一交易日起完整重算"""
        removed_ids = {s.signal_id for s in self.signals}
        if not removed_ids:
            return
        for cmd in list(self._pending_cmds):
            if cmd.signal_id in removed_ids and not cmd.is_finished:
                await self.cancel_order_cmd(cmd)
        self.signals = []
        self.save_state()
        logger.info(f"策略 [{self.strategy_id}] 回播重建：已清除全部信号 {sorted(removed_ids)}")

    async def _ensure_entry(self, bar: BarData) -> None:
        """14:45换仓入场：今日有信号则创建当日批次（每交易日一批）并发建仓指令"""
        sig = self._today_signal_record()
        if sig is None:
            if self._today_signal == 0:
                return
            if bar.datetime.time() > ROLL_BAR:
                logger.warning(
                    f"策略 [{self.strategy_id}] 迟到换仓(bar={bar.datetime.time()})，"
                    f"成交价将偏离14:45基准"
                )
            sig = Signal(
                signal_id=self._new_signal_id(self._today_str()),
                symbol=self.symbol,
                entry_date=self._today_str(),
                entry_time=bar.datetime.time(),
                entry_volume=self._today_signal * self.volume,
                entry_price=bar.close_price,
                entry_reason=(
                    self._signal_reason(self._today_asym) if self._today_asym is not None else ""
                ),
            )
            self._register_signal(sig)
            self.save_state()
            self.indicator_mgr.record_event(
                bar.datetime.strftime("%H:%M"),
                "ENTRY",
                sig.side,
                bar.close_price,
                sig.entry_reason,
                bar.datetime.strftime("%m-%d"),
            )
            logger.info(f"策略 [{self.strategy_id}] 新建信号: {sig}")

        # 同向结转批次先纸面换仓（发单前完成，避免在途单重复建仓），差额由下方补单
        for old in self._carried_signals():
            if old.side == sig.side and old.symbol == sig.symbol and not old.exit_date:
                self._paper_roll(old, sig, bar)
                self.save_state()

        # 1:N重试：建仓完成或有进行中指令则跳过，否则补发剩余手数
        if sig.status != SignalStatus.ENTERING or self._has_pending_signal_cmd(sig.signal_id):
            return
        remaining = abs(sig.entry_volume) - sig.entry_filled_volume
        cmds = self._build_entry_cmds(sig, remaining)
        await self.send_order_cmds(cmds)
        logger.info(f"策略 [{self.strategy_id}] 发出建仓指令: {sig.signal_id} {remaining}手")

    def _roll_exit_reason(self, sig: Signal) -> str:
        """换仓退出原因（同向换仓/方向反转/无信号/换月迁移）"""
        parts = []
        if sig.side == self._today_signal:
            parts.append("同向换仓")
        elif self._today_signal == 0:
            parts.append("无信号")
        else:
            parts.append("方向反转")
        if sig.symbol != self.symbol:
            parts.append("换月迁移")
        return f"批次{sig.entry_date}退出({'+'.join(parts)})"

    def _paper_roll(self, old: Signal, new: Signal, bar: BarData) -> None:
        """
        同向换仓纸面结转：旧批次按换仓基准价退出、新批次同价入场，台账对倒零交易

        对倒量=min(旧批次在场手数, 新批次目标剩余)，差额由执行引擎真实补单
        （批次手数固定时差额恒为0）。持仓全程不动，仅台账归属转移，
        每批次盈亏=相邻两个换仓基准价之差。
        """
        price = bar.close_price
        pv = min(self._exit_remaining(old), abs(new.entry_volume) - new.entry_filled_volume)
        if pv > 0:
            old.exit_fill_price = (old.exit_fill_price * old.exit_filled_volume + price * pv) / (
                old.exit_filled_volume + pv
            )
            old.exit_filled_volume += pv
            new.entry_fill_price = (new.entry_fill_price * new.entry_filled_volume + price * pv) / (
                new.entry_filled_volume + pv
            )
            new.entry_filled_volume += pv
        old.exit_date = self._today_str()
        old.exit_time = bar.datetime.time()
        old.exit_price = price
        old.exit_reason = self._roll_exit_reason(old)
        self.indicator_mgr.record_event(
            bar.datetime.strftime("%H:%M"),
            "EXIT",
            old.side,
            price,
            old.exit_reason,
            bar.datetime.strftime("%m-%d"),
        )
        logger.info(
            f"策略 [{self.strategy_id}] 同向换仓纸面结转{pv}手: 旧={old.signal_id} 新={new.signal_id}"
        )

    async def _ensure_exits(self, bar: BarData) -> None:
        """14:45换仓退出：反向/无信号/换月迁移批次真实退出（原合约，未成交后续bar重发）；同向批次已在入场时纸面结转"""
        today = self._today_str()
        quotes = self.trading_engine.quotes if self.trading_engine else {}
        for sig in self._carried_signals():
            remaining = self._exit_remaining(sig)
            if remaining <= 0:
                if not sig.exit_date:
                    logger.warning(
                        f"策略 [{self.strategy_id}] 信号 {sig.signal_id} 无建仓成交，"
                        f"无需退出（若实际有持仓请人工核对）"
                    )
                    sig.exit_date = today
                    sig.exit_reason = "无建仓成交"
                    self.save_state()
                continue
            if self._has_pending_signal_cmd(sig.signal_id):
                continue
            if sig.symbol != self.symbol and sig.symbol not in quotes and not sig.exit_date:
                logger.error(
                    f"策略 [{self.strategy_id}] 旧合约退出行情缺失: "
                    f"日期={today} 合约={sig.symbol}，请人工核对退出价"
                )
            if sig.symbol == self.symbol:
                exit_price = bar.close_price
            else:
                tick = quotes.get(sig.symbol)
                exit_price = (tick.last_price or 0.0) if tick else 0.0
            if not sig.exit_date:
                sig.exit_date = today
                sig.exit_time = bar.datetime.time()
                sig.exit_price = exit_price
                sig.exit_reason = self._roll_exit_reason(sig)
                self.indicator_mgr.record_event(
                    bar.datetime.strftime("%H:%M"),
                    "EXIT",
                    sig.side,
                    exit_price,
                    sig.exit_reason,
                    bar.datetime.strftime("%m-%d"),
                )
                logger.info(f"策略 [{self.strategy_id}] 信号换仓退出: {sig}")
            cmds = self._build_exit_cmds(sig, remaining)
            self.save_state()
            await self.send_order_cmds(cmds)

    def _on_symbol_changed(self, old_symbol: str) -> None:
        """换月清理当日早盘累积（信号口径要求当天主力行情，不可新旧合约混算）"""
        self._reset_day_state()
        self.indicator_mgr.clear()
        logger.warning(
            f"策略 [{self.strategy_id}] 换月 {old_symbol} -> {self.symbol}，"
            f"当日早盘数据已清空，如需当日信号请回播新主力行情；"
            f"老合约存量批次将于14:45换仓时强制迁移至新合约"
        )

    def clear_signal(self) -> None:
        """ASYM信号即持仓台账（跨日跨合约），不可随换月/手动操作清除"""
        logger.warning(f"策略 [{self.strategy_id}] ASYM信号台账不支持清除，如需停仓请人工平仓")

    def get_indicators(self) -> dict[str, Any] | None:
        """导出当日指标数据（指标走势图）"""
        return self.indicator_mgr.to_dict()
