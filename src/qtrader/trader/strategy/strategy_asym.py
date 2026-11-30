"""
ASYM 股指择时策略

信号：早盘窗口（09:31-11:30，结束时刻口径）结束后计算
    ASYM = ln(H / O) + ln(L / O)
O 为窗口首根分钟线开盘价，H/L 为窗口最高/最低价。
IC：ASYM > +0.004 做多，ASYM < -0.006 做空；
IM：ASYM > +0.006 做多，ASYM < -0.008 做空；
其余情况（含刚好等于阈值）当日不新增批次。

建仓/退出：信号日 13:35 按信号新建一批（权重±0.5，实际手数由 volume 参数配置），
下一交易日 14:55 到期在原入场合约退出（换月后新旧批次可分属不同合约）。
同一合约同向批次叠仓、反向批次按净额抵消，由分合约持仓自然体现。

锁仓交易（lock_position=true）：中金所按时间顺序认定平今（平仓时存在未匹配的
当日开仓即收平今费，账户级、不区分策略/手动），为彻底规避平今：
- 入场：持仓中存在锁对子反向腿时优先平仓激活（建仓在当日首笔交易时点，
  本策略当日尚无开仓，激活腿按普通平仓费），不足再开仓
- 退出：一律反向开仓锁仓（开仓永不收平今费，无需判断当日开平额度），
  锁对子由次日入场激活或无信号日清理消耗
- 无信号日 14:55 清理残留锁对子双腿（本策略当日无交易，按普通平仓费）
锁对子活不过两日：锁仓日产生，次日入场激活消耗或无信号日清理，保证金占用有界
（同向连续信号稳态：隔夜多2空1/空2多1，恒定3手上限）。
已知暴露（暂不处理，后续优化）：入场激活与无信号日清理仍是平仓，若账户其他
策略/手动单当日已在同合约同方向开仓，该笔平仓会被认定平今；彻底解法为决策点
改查账户级今仓（trading_engine 持仓的 pos_td）。

信号即批次：每批对应一条统一 Signal（entry_volume 带符号表达方向），
信号与报单cmd一对多——建仓/平仓指令失败或未成交时，后续bar自动重发剩余手数，
成交回报按 cmd.signal_id 路由累计回填。

系统 M1 为开始时刻标记，与交付口径（结束时刻标记）对应关系：
- 早盘窗口 09:31-11:30 ↔ 系统bar 09:30-11:29
- 13:35 建仓时点 ↔ 13:34 bar 收盘
- 14:55 退出时点 ↔ 14:54 bar 收盘

信号状态持久化在 signals 表（每信号一行，按 account_id+signal_id 唯一），重启后恢复，
旧版 system_params KV 信号自动迁移；"下一交易日到期"由每日策略重置（init）自然推进，
周末/节假日自动顺延，无需交易日历。
"""

import asyncio
import json
import math
from datetime import datetime, time
from typing import Any

from pydantic import Field
from sqlalchemy import select

from qtrader.models.object import BarData, Direction, Offset
from qtrader.models.po import SignalPo, SystemParamPo
from qtrader.trader.order_cmd import OrderCmd
from qtrader.trader.strategy.base_strategy import BaseParam, BaseStrategy, Signal
from qtrader.trader.strategy.indicator_mgr import IndicatorManager
from qtrader.utils.async_database import fetch_all, fetch_one, get_async_session
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 早盘窗口（系统M1开始时刻口径）
MORNING_START_BAR = time(9, 30)  # 窗口首根（结束口径09:31）
MORNING_END_BAR = time(11, 29)  # 窗口末根（结束口径11:30）
MORNING_BARS = 120  # 早盘窗口完整M1根数
ENTRY_BAR = time(13, 34)  # 建仓触发bar（其收盘即13:35时点价）
EXIT_BAR = time(14, 54)  # 到期退出触发bar（其收盘即14:55时点价）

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
    信号列表即批次台账：每信号日一条Signal，下一交易日14:55到期退出。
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
                "entry_time": "13:35",
                "exit_time": "14:55",
            },
        )
        await self._load_signals()

        due = self._due_signals()
        if due:
            logger.info(
                f"策略 [{self.strategy_id}] 今日14:55到期信号: "
                f"{[(s.entry_date, s.symbol, s.entry_volume) for s in due]}"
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

    def _exit_remaining(self, sig: Signal) -> int:
        """信号待平仓手数（实际建仓成交 - 已平仓成交）"""
        return sig.entry_filled_volume - sig.exit_filled_volume

    def _due_signals(self) -> list[Signal]:
        """今日到期的未了结信号（建仓日早于今日，周末/节假日由init自然顺延）"""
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

    def _lock_enabled(self) -> bool:
        """锁仓交易模式"""
        return bool(self.param and self.param.lock_position)

    def _active_used(self, symbol: str) -> tuple[int, int]:
        """未了结信号占用的多/空手数（持仓中超出部分即锁对子腿）"""
        long_used = short_used = 0
        for s in self.signals:
            if s.symbol != symbol:
                continue
            rem = self._exit_remaining(s)
            if rem <= 0:
                continue
            if s.side == 1:
                long_used += rem
            else:
                short_used += rem
        return long_used, short_used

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

            # 13:35建仓（回播enabled=False不发单，信号由数据库恢复）；
            # 信号与cmd一对多：未成交且无进行中指令时后续bar自动重发
            if self.enabled and bar_time >= ENTRY_BAR:
                await self._ensure_entry(bar)

            # 14:55到期批次退出（以当日主力bar为时钟，指令打到批次原合约）
            if self.enabled and bar_time >= EXIT_BAR:
                await self._ensure_exits(bar)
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

    async def _ensure_entry(self, bar: BarData) -> None:
        """13:35建仓：创建当日信号并按需（重）发开仓指令"""
        sig = self._today_signal_record()
        if sig is None:
            if self._today_signal == 0:
                return
            if bar.datetime.time() > ENTRY_BAR:
                logger.warning(
                    f"策略 [{self.strategy_id}] 迟到建仓(bar={bar.datetime.time()})，"
                    f"成交价将偏离13:35基准"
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
            await self._save_signals()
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

    def _build_entry_cmds(self, sig: Signal, remaining: int) -> list[OrderCmd]:
        """
        建仓指令：锁仓模式下优先平锁对子反向腿激活（昨仓按普通平仓费），不足再开仓

        平空与开多同为BUY、平多与开空同为SELL，仅开平标志不同。
        建仓在当日首笔交易时点，本策略当日尚无开仓，激活腿按普通平仓费。
        已知暴露（暂不处理）：若账户其他策略/手动单当日已在同合约同方向开仓，
        激活平仓会被认定平今；彻底解法为激活前查账户级今仓（pos_td==0才激活）。
        """
        direction = Direction.BUY if sig.side == 1 else Direction.SELL
        close_vol = 0
        if self._lock_enabled():
            position = self._get_or_create_position(sig.symbol)
            long_used, short_used = self._active_used(sig.symbol)
            if sig.side == 1:
                activatable = max(0, (position.pos_short or 0) - short_used)
            else:
                activatable = max(0, (position.pos_long or 0) - long_used)
            close_vol = min(remaining, activatable)
            if close_vol > 0:
                logger.info(f"策略 [{self.strategy_id}] 锁仓激活: 平反向腿{close_vol}手代替开仓")
        cmds: list[OrderCmd] = []
        if close_vol > 0:
            cmds.append(
                OrderCmd(
                    symbol=sig.symbol,
                    offset=Offset.CLOSE,
                    direction=direction,
                    volume=close_vol,
                    price=0,
                    signal_id=sig.signal_id,
                )
            )
        if remaining - close_vol > 0:
            cmds.append(
                OrderCmd(
                    symbol=sig.symbol,
                    offset=Offset.OPEN,
                    direction=direction,
                    volume=remaining - close_vol,
                    price=0,
                    signal_id=sig.signal_id,
                )
            )
        return cmds

    async def _ensure_exits(self, bar: BarData) -> None:
        """14:55退出到期信号（各信号在原入场合约退出，未成交后续bar重发）"""
        today = self._today_str()
        quotes = self.trading_engine.quotes if self.trading_engine else {}
        for sig in self._due_signals():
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
                reason = f"批次{sig.entry_date}到期"
                if sig.symbol != self.symbol:
                    reason += f"(旧合约{sig.symbol})"
                sig.exit_reason = reason
                self.indicator_mgr.record_event(
                    bar.datetime.strftime("%H:%M"), "EXIT", sig.side, exit_price, reason
                )
                logger.info(f"策略 [{self.strategy_id}] 信号到期退出: {sig}")
            cmds = self._build_exit_cmds(sig, remaining)
            await self._save_signals()
            await self.send_order_cmds(cmds)
        await self._cleanup_residual_pairs(bar)

    def _build_exit_cmds(self, sig: Signal, remaining: int) -> list[OrderCmd]:
        """
        退出指令：锁仓模式一律反向开仓锁仓（开仓永不收平今费，无需判断当日开平额度；
        锁对子由次日入场激活或无信号日清理消耗）；非锁仓模式直接平仓

        平多与开空同为SELL、平空与开多同为BUY，仅开平标志不同。
        """
        direction = Direction.SELL if sig.side == 1 else Direction.BUY
        offset = Offset.CLOSE
        if self._lock_enabled():
            offset = Offset.OPEN
            logger.info(
                f"策略 [{self.strategy_id}] 锁仓退出: {sig.signal_id} 反向开仓{remaining}手代替平仓"
            )
        return [
            OrderCmd(
                symbol=sig.symbol,
                offset=offset,
                direction=direction,
                volume=remaining,
                price=0,
                signal_id=sig.signal_id,
            )
        ]

    async def _cleanup_residual_pairs(self, bar: BarData) -> None:
        """锁仓模式：无信号日平掉残留锁对子双腿（本策略当日无交易，按普通平仓费）"""
        if not self._lock_enabled():
            return
        if self._today_signal_record() is not None:
            # 今日有信号：对子反向腿留待入场激活，不可在此平掉
            return
        if self._has_pending_cmd():
            return
        position = self.get_position(self.symbol)
        if not position:
            return
        long_used, short_used = self._active_used(self.symbol)
        close_long = max(0, (position.pos_long or 0) - long_used)
        close_short = max(0, (position.pos_short or 0) - short_used)
        cmds: list[OrderCmd] = []
        if close_long > 0:
            cmds.append(
                OrderCmd(
                    symbol=self.symbol,
                    offset=Offset.CLOSE,
                    direction=Direction.SELL,
                    volume=close_long,
                    price=0,
                )
            )
        if close_short > 0:
            cmds.append(
                OrderCmd(
                    symbol=self.symbol,
                    offset=Offset.CLOSE,
                    direction=Direction.BUY,
                    volume=close_short,
                    price=0,
                )
            )
        if cmds:
            logger.info(
                f"策略 [{self.strategy_id}] 清理残留锁对子: 平多{close_long}手 平空{close_short}手"
            )
            await self.send_order_cmds(cmds)

    def _on_signal_fill(self, sig: Signal, cmd: OrderCmd) -> None:
        """信号成交回填：持久化信号状态"""
        self._save_signals_bg()

    async def close_stale_positions(self) -> None:
        """平遗留持仓：未了结信号覆盖的旧合约属正常隔夜持仓，不在此平仓"""
        protected_symbols = {
            s.symbol
            for s in self.signals
            if s.entry_filled_volume > s.exit_filled_volume and s.symbol != self.symbol
        }
        protected = {s: self._positions.pop(s) for s in protected_symbols if s in self._positions}
        if protected:
            logger.info(
                f"策略 [{self.strategy_id}] 未了结信号覆盖的旧合约持仓不平: {list(protected)}"
            )
        try:
            await super().close_stale_positions()
        finally:
            self._positions.update(protected)

    def _on_symbol_changed(self, old_symbol: str) -> None:
        """换月清理当日早盘累积（信号口径要求当天主力行情，不可新旧合约混算）"""
        self._reset_day_state()
        self.indicator_mgr.clear()
        logger.warning(
            f"策略 [{self.strategy_id}] 换月 {old_symbol} -> {self.symbol}，"
            f"当日早盘数据已清空，如需当日信号请回播新主力行情；"
            f"存量信号仍在原入场合约到期退出"
        )

    def clear_signal(self) -> None:
        """ASYM信号即持仓台账（跨日跨合约），不可随换月/手动操作清除"""
        logger.warning(f"策略 [{self.strategy_id}] ASYM信号台账不支持清除，如需停仓请人工平仓")

    def get_indicators(self) -> dict[str, Any] | None:
        """导出当日指标数据（指标走势图）"""
        return self.indicator_mgr.to_dict()

    # ==================== 信号持久化（signals表 + system_params开平计数） ====================

    def _signals_key(self) -> str:
        return f"asym_batches.{self.strategy_id}"

    def _account_id(self) -> str | None:
        if self.strategy_manager and self.strategy_manager.trading_engine:
            return self.strategy_manager.trading_engine.account_id
        return None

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

    @staticmethod
    def _po_to_signal(row: SignalPo) -> Signal:
        """signals表行 → Signal"""
        return Signal(
            signal_id=row.signal_id,
            symbol=row.symbol,
            entry_date=row.entry_date,
            entry_time=row.entry_time,
            entry_volume=row.entry_volume,
            entry_price=row.entry_price,
            entry_reason=row.entry_reason,
            entry_fill_price=row.entry_fill_price,
            entry_filled_volume=row.entry_filled_volume,
            exit_date=row.exit_date,
            exit_time=row.exit_time,
            exit_price=row.exit_price,
            exit_reason=row.exit_reason,
            exit_fill_price=row.exit_fill_price,
            exit_filled_volume=row.exit_filled_volume,
        )

    @staticmethod
    def _signal_values(sig: Signal) -> dict[str, Any]:
        """Signal → signals表字段值（side/status为派生字段不落库）"""
        return sig.model_dump(exclude={"side", "status"})

    def _parse_payload(self, raw: str) -> list[Signal]:
        """解析旧版KV内容中的信号（兼容纯列表与dict格式），仅用于迁移"""
        payload = json.loads(raw)
        if isinstance(payload, list):
            return [self._signal_from_dict(d) for d in payload]
        return [self._signal_from_dict(d) for d in payload.get("signals", [])]

    def _signal_stmt(self, account_id: str) -> Any:
        return select(SignalPo).filter(
            SignalPo.account_id == account_id,
            SignalPo.strategy_id == self.strategy_id,
        )

    async def _load_signals(self) -> None:
        """从signals表恢复信号；表空时回退旧版KV并迁移"""
        self.signals = []
        account_id = self._account_id()
        if not account_id:
            return
        try:
            async with get_async_session() as session:
                rows = await fetch_all(session, self._signal_stmt(account_id))
                self.signals = [self._po_to_signal(r) for r in rows]
                kv = await fetch_one(
                    session,
                    select(SystemParamPo).filter(
                        SystemParamPo.account_id == account_id,
                        SystemParamPo.param_key == self._signals_key(),
                    ),
                )
                legacy = self._parse_payload(kv.param_value) if kv and kv.param_value else []
            migrated = not self.signals and bool(legacy)
            if migrated:
                self.signals = legacy
                await self._save_signals()
                logger.info(f"策略 [{self.strategy_id}] 信号已从KV迁移至signals表")
            if self.signals:
                open_count = sum(1 for s in self.signals if not s.is_exit_done())
                logger.info(
                    f"策略 [{self.strategy_id}] 恢复信号 {len(self.signals)} 条"
                    f"（未了结 {open_count}）"
                )
        except Exception:
            logger.exception("策略 [{}] 加载信号失败", self.strategy_id)

    async def _save_signals(self) -> None:
        """持久化信号到signals表（按signal_id更新或插入）"""
        account_id = self._account_id()
        if not account_id:
            return
        try:
            async with get_async_session() as session:
                rows = await fetch_all(session, self._signal_stmt(account_id))
                existing = {r.signal_id: r for r in rows}
                for sig in self.signals:
                    values = self._signal_values(sig)
                    row = existing.get(sig.signal_id)
                    if row:
                        for key, value in values.items():
                            setattr(row, key, value)
                    else:
                        session.add(
                            SignalPo(
                                account_id=account_id,
                                strategy_id=self.strategy_id,
                                **values,
                            )
                        )
        except Exception:
            logger.exception("策略 [{}] 保存信号失败", self.strategy_id)

    def _save_signals_bg(self) -> None:
        """后台异步保存信号（供同步回调使用）"""
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._save_signals())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            logger.warning(f"策略 [{self.strategy_id}] 无事件循环，跳过信号保存")
