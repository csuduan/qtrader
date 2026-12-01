"""
ASYM 股指择时策略

信号：早盘窗口（09:31-11:30，结束时刻口径）结束后计算
    ASYM = ln(H / O) + ln(L / O)
O 为窗口首根分钟线开盘价，H/L 为窗口最高/最低价。
IC：ASYM > +0.004 做多，ASYM < -0.006 做空；
IM：ASYM > +0.006 做多，ASYM < -0.008 做空；
其余情况（含刚好等于阈值）当日不新增批次。

建仓/退出（14:45换仓制）：早盘判定后，14:45比较今日信号方向与存量批次——
同向则零交易（批次继续持有，可跨多日）；反向或无信号则退出存量批次
（在原入场合约反向开仓锁仓），有信号时同时新建当日批次开仓。
换月后老合约上的存量批次于次日14:45强制迁移（平旧开新同向批次）。
同一合约同向批次叠仓、反向批次按净额抵消，由分合约持仓自然体现。

退出平仓（换仓制无需锁仓）：14:45换仓时本策略当日零交易，存量批次均为
昨仓，退出直接平仓即平昨，不触平今费；反向换仓先开新仓（反向开仓）
再平旧仓，亦不影响平昨认定。旧日程（13:35建仓+14:55退出）的锁对子
机制（恒锁退出/入场激活）随之弃用，lock_position强制关闭。
已知暴露：平仓按账户级时间序认定平今，若同账户其他策略/手动单当日已在
同合约同方向开仓（如RSI日内），该笔平仓会被认定平今——部署上接受或隔离。

信号即批次：每批对应一条统一 Signal（entry_volume 带符号表达方向），
信号与报单cmd一对多——建仓/平仓指令失败或未成交时，后续bar自动重发剩余手数，
成交回报按 cmd.signal_id 路由累计回填。

系统 M1 为开始时刻标记，与交付口径（结束时刻标记）对应关系：
- 早盘窗口 09:31-11:30 ↔ 系统bar 09:30-11:29
- 14:45 换仓时点 ↔ 14:44 bar 收盘

信号状态持久化在 signals 表（每信号一行，按 account_id+signal_id 唯一），重启后恢复，
旧版 system_params KV 信号自动迁移；"下一交易日到期"由每日策略重置（init）自然推进，
周末/节假日自动顺延，无需交易日历。
"""

import math
from datetime import datetime, time
from typing import Any

from pydantic import Field

from qtrader.models.object import BarData
from qtrader.trader.strategy.base_strategy import BaseParam, BaseStrategy, Signal
from qtrader.trader.strategy.indicator_mgr import IndicatorManager
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 早盘窗口（系统M1开始时刻口径）
MORNING_START_BAR = time(9, 30)  # 窗口首根（结束口径09:31）
MORNING_END_BAR = time(11, 29)  # 窗口末根（结束口径11:30）
MORNING_BARS = 120  # 早盘窗口完整M1根数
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
    信号列表即批次台账：14:45换仓——同向批次继续持有，反向/无信号退出。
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
        """策略初始化：重置当日状态并从数据库恢复信号（批次）"""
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
        # 换仓制退出恒为平昨直接平仓，无需锁仓（锁对子机制为旧日程所设）
        self.param.lock_position = False
        self.symbol = self.param.symbol
        self.volume = self.param.volume

        self._resolve_thresholds()
        self._reset_day_state()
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
        )
        await self._load_signals()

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

    async def on_bar(self, bar: BarData) -> None:
        """K线行情回调（仅接收当前主力合约bar）"""
        try:
            if bar.symbol != self.symbol:
                return
            if self.trading_day is None or bar.datetime.date() != self.trading_day.date():
                return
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

            # 14:45换仓：同向零交易，反向/无信号退出结转批次并按需新建当日批次
            # （回播enabled=False不动作，信号由数据库恢复）
            if self.enabled and bar_time >= ROLL_BAR:
                await self._ensure_roll(bar)
        except Exception:
            logger.exception("策略 [{}] on_bar 异常", self.strategy_id)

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
        if self._m_open is None or self._m_count < MORNING_BARS:
            logger.warning(
                f"策略 [{self.strategy_id}] 早盘数据不足"
                f"({self._m_count}/{MORNING_BARS})，今日不新增批次"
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
        """14:45换仓（先入场后退出：退出平仓的是昨日批次，入场开仓不干扰平昨认定）"""
        await self._ensure_entry(bar)
        await self._ensure_exits(bar)

    def _has_same_side_survivor(self) -> bool:
        """当前合约上是否有同向结转批次存活（有则今日无需新建）"""
        today = self._today_str()
        return any(
            s.entry_date < today
            and s.symbol == self.symbol
            and not s.exit_date
            and s.side == self._today_signal
            for s in self.signals
        )

    async def _ensure_entry(self, bar: BarData) -> None:
        """14:45换仓入场：需要时创建当日批次并发建仓指令（同向批次存活则不新建）"""
        sig = self._today_signal_record()
        if sig is None:
            if self._today_signal == 0:
                return
            if self._has_same_side_survivor():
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
            self.signals.append(sig)
            self.indicator_mgr.record_event(
                bar.datetime.strftime("%H:%M"),
                "ENTRY",
                sig.side,
                bar.close_price,
                sig.entry_reason,
            )
            logger.info(f"策略 [{self.strategy_id}] 新建信号: {sig}")

        # 1:N重试：已全部成交或有进行中指令则跳过，否则补发剩余手数
        if sig.is_entry_done() or self._has_pending_signal_cmd(sig.signal_id):
            return
        remaining = abs(sig.entry_volume) - sig.entry_filled_volume
        cmds = self._build_entry_cmds(sig, remaining)
        await self.send_order_cmds(cmds)
        logger.info(f"策略 [{self.strategy_id}] 发出建仓指令: {sig.signal_id} {remaining}手")

    def _roll_exit_reason(self, sig: Signal) -> str:
        """换仓退出原因（方向反转/无信号/换月迁移）"""
        parts = []
        if sig.side != self._today_signal:
            parts.append("无信号" if self._today_signal == 0 else "方向反转")
        if sig.symbol != self.symbol:
            parts.append("换月迁移")
        return f"批次{sig.entry_date}退出({'+'.join(parts)})"

    async def _ensure_exits(self, bar: BarData) -> None:
        """14:45换仓退出：同向批次继续持有，反向/无信号/换月迁移批次退出（原合约，未成交后续bar重发）"""
        today = self._today_str()
        quotes = self.trading_engine.quotes if self.trading_engine else {}
        for sig in self._carried_signals():
            if sig.side == self._today_signal and sig.symbol == self.symbol and not sig.exit_date:
                # 同向批次存活：不退出（今日零交易）
                continue
            remaining = self._exit_remaining(sig)
            if remaining <= 0:
                if not sig.exit_date:
                    logger.warning(
                        f"策略 [{self.strategy_id}] 信号 {sig.signal_id} 无建仓成交，"
                        f"无需退出（若实际有持仓请人工核对）"
                    )
                    sig.exit_date = today
                    sig.exit_reason = "无建仓成交"
                    await self._save_signals()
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
                    bar.datetime.strftime("%H:%M"), "EXIT", sig.side, exit_price, sig.exit_reason
                )
                logger.info(f"策略 [{self.strategy_id}] 信号换仓退出: {sig}")
            cmds = self._build_exit_cmds(sig, remaining)
            await self._save_signals()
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

    # ==================== 旧版持久化格式兼容（迁移用，其余见基类） ====================

    def _signals_key(self) -> str:
        return f"asym_batches.{self.strategy_id}"

    def _signal_from_dict(self, d: dict[str, Any]) -> Signal:
        """反序列化信号，兼容旧AsymBatch格式（side/volume/status字段）"""
        if "signal_id" in d:
            return Signal(**d)
        volume = int(d.get("volume", 1))
        sig = Signal(
            signal_id=f"{self.strategy_id}.{d['entry_date']}.1",
            symbol=d["symbol"],
            entry_date=d["entry_date"],
            entry_volume=int(d["side"]) * volume,
            entry_price=float(d.get("entry_price", 0.0)),
            entry_fill_price=float(d.get("entry_fill_price", 0.0)),
            # 旧格式建仓即记录批次，视为已成交（避免迁移后重复开仓）
            entry_filled_volume=volume,
            exit_date=d.get("exit_date", ""),
            exit_price=float(d.get("exit_price", 0.0)),
            exit_fill_price=float(d.get("exit_fill_price", 0.0)),
            exit_filled_volume=volume if d.get("status") == "CLOSED" else 0,
        )
        logger.info(f"策略 [{self.strategy_id}] 旧批次格式已迁移: {sig.signal_id}")
        return sig
