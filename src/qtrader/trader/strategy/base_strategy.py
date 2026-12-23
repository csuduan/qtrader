"""
策略基类（异步版本）
定义策略的接口和基本功能
"""

import asyncio
from datetime import datetime, time, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, Field, computed_field

from qtrader.models.object import (
    BarData,
    Direction,
    Exchange,
    Offset,
    OrderData,
    OrderType,
    PositionData,
    TickData,
    TradeData,
)
from qtrader.trader.order_cmd import OrderCmd
from qtrader.trader.strategy import state_cache
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.logger import get_logger
from qtrader.utils.symbol_resolver import is_continuous_code, resolve_symbol

if TYPE_CHECKING:
    from qtrader.models.object import PositionData
    from qtrader.trader.strategy_manager import StrategyManager
    from qtrader.trader.trading_engine import TradingEngine

logger = get_logger(__name__)


class BaseParam(BaseModel):
    """策略公共参数"""

    symbol: str = Field(..., title="合约代码")
    bar_type: str = Field(default="M1", title="bar类型")
    volume: int = Field(default=1, title="目标手数")
    slip: float = Field(default=0, title="滑点")
    max_position: int = Field(default=50, title="最大持仓")
    volume_per_order: int = Field(default=5, title="单次下单手数")
    order_timeout: int = Field(default=10, title="报单超时")
    cmd_timeout: int = Field(default=300, title="指令超时")
    take_profit_pct: float = Field(default=0.0, title="止盈率")
    stop_loss_pct: float = Field(default=0.0, title="止损率")
    overnight: bool = Field(default=False, title="隔夜持仓")
    force_exit_time: time = Field(default=time(14, 45, 0), title="强平时间")
    lock_position: bool = Field(default=False, title="锁仓模式")

    def get_param_definitions(self) -> list[dict[str, Any]]:
        """获取参数定义列表"""
        definitions = []
        for field_name, field_info in self.model_fields.items():
            # 获取Field元数据
            title = field_info.title or field_name
            # 枚举选项（json_schema_extra 声明 choices: [[label, value], ...]）
            extra = field_info.json_schema_extra
            choices = (
                cast("list[list[Any]] | None", extra.get("choices"))
                if isinstance(extra, dict)
                else None
            )
            # 推断类型
            if choices:
                param_type = "select"
            elif field_info.annotation is int:
                param_type = "int"
            elif field_info.annotation is float:
                param_type = "float"
            elif field_info.annotation is bool:
                param_type = "bool"
            elif field_info.annotation == time:
                param_type = "time"
            else:
                param_type = "string"

            definition = {
                "key": field_name,
                "label": title,
                "type": param_type,
                "value": getattr(self, field_name),
            }
            if choices:
                definition["options"] = [{"label": c[0], "value": c[1]} for c in choices]
            definitions.append(definition)
        return definitions


class SignalStatus(str, Enum):
    """信号执行状态（派生自成交事实，不存储）"""

    ENTERING = "入场中"  # 建仓未成交完，建仓指令执行/重试中
    HOLDING = "持仓中"  # 建仓完成，等待退出触发
    EXITING = "退出中"  # 已触发退出，退出指令执行/重试中
    FINISHED = "已结束"  # 退出完成（或无建仓成交作废），不再发单


class Signal(BaseModel):
    """
    策略信号（统一模型）

    一条信号 = 一笔目标持仓的一生：策略产出信号（意图），交易层发cmd执行，
    信号与cmd一对多（执行失败可再触发新cmd，回报按 cmd.signal_id 路由回填）。
    方向由 entry_volume 符号表达（正多负空），side 为派生的兼容字段。
    """

    signal_id: str = ""  # 确定性ID: {strategy_id}.{entry_date}[.seq]，重启/回播幂等
    symbol: str = ""  # 目标合约
    entry_date: str = ""  # 建仓交易日 YYYY-MM-DD
    entry_time: time | None = None  # 建仓时刻
    entry_volume: int = 0  # 目标手数（带符号: 正多负空）
    entry_price: float = 0.0  # 建仓信号价
    entry_reason: str = ""  # 建仓原因（满足的条件）
    entry_fill_price: float = 0.0  # 建仓实际成交均价（各cmd成交加权）
    entry_filled_volume: int = 0  # 建仓累计成交手数
    exit_date: str = ""  # 平仓交易日 YYYY-MM-DD（空=未触发退出）
    exit_time: time | None = None  # 平仓时刻
    exit_price: float = 0.0  # 平仓信号价
    exit_reason: str = ""  # 平仓原因
    exit_fill_price: float = 0.0  # 平仓实际成交均价
    exit_filled_volume: int = 0  # 平仓累计成交手数

    @computed_field  # type: ignore[prop-decorator]
    @property
    def side(self) -> int:
        """信号方向（兼容字段）: 1多头, -1空头, 0无信号"""
        if self.entry_volume > 0:
            return 1
        if self.entry_volume < 0:
            return -1
        return 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> SignalStatus:
        """执行状态（派生自成交事实，不存储）"""
        vol = abs(self.entry_volume)
        if self.exit_date:
            # 该退的都退了（含无建仓成交的作废信号）即结束
            if (
                self.exit_filled_volume >= vol
                or self.exit_filled_volume >= self.entry_filled_volume
            ):
                return SignalStatus.FINISHED
            return SignalStatus.EXITING
        if self.entry_filled_volume < vol:
            return SignalStatus.ENTERING
        return SignalStatus.HOLDING

    def __str__(self) -> str:
        return (
            f"Signal(id={self.signal_id}, {self.symbol} vol={self.entry_volume}, "
            f"entry={self.entry_price}@{self.entry_date} {self.entry_time}, "
            f"exit={self.exit_price}@{self.exit_date} {self.exit_time}, "
            f"exit_reason={self.exit_reason})"
        )


# 缓存文件不写派生/行情字段：信号方向和状态由手数与成交派生，持仓浮盈和最新价由行情刷新
_STATE_EXCLUDE: dict[str, Any] = {
    "signals": {"__all__": {"side", "status"}},
    "positions": {"__all__": {"last_price", "hold_profit_long", "hold_profit_short"}},
}


class StrategyState(BaseModel):
    """策略缓存内容（每策略一个JSON文件）"""

    version: int = state_cache.STATE_VERSION
    account_id: str
    strategy_id: str
    updated_at: datetime
    enabled: bool = True
    opening_paused: bool = False
    closing_paused: bool = False
    # 生效参数（配置文件 + CSV + 热更新后的结果）
    params: dict[str, Any] = Field(default_factory=dict)
    signals: list[Signal] = Field(default_factory=list)
    positions: list[PositionData] = Field(default_factory=list)


class BaseStrategy:
    """策略基类（异步版本）"""

    # 订阅bar列表（格式："symbol-interval"）
    def __init__(self, strategy_id: str, strategy_config: StrategyConfig):
        # 策略配置
        self.config: StrategyConfig = strategy_config
        # 策略ID
        self.strategy_id = strategy_id
        # 合约代码（占位，init时以params为准；params_file策略此刻params可能为空）
        self.symbol: str = str(strategy_config.params.get("symbol") or "")
        # 目标手数
        self.volume: int = int(strategy_config.params.get("volume") or 1)
        # k线类型
        self.bar_type: str = strategy_config.bar

        self.inited: bool = False
        self.enabled: bool = True
        # 回放中标志：抑制报单（回放历史决策点不发单，结束后按最终台账统一补差）
        self._replaying: bool = False
        self.bar_subscriptions: list[str] = []
        self.trading_day: datetime | None = None
        # 策略管理器引用
        self.strategy_manager: StrategyManager | None = None
        # 交易引擎引用
        self.trading_engine: TradingEngine | None = None
        # 参数模型（子类覆盖）
        self.param: BaseParam | None = None

        # 策略持仓管理: {symbol -> PositionData}
        self._positions: dict[str, PositionData] = {}

        # 信号列表（一个策略可有多条信号，如ASYM批次叠仓）
        self.signals: list[Signal] = []
        # 已警告过的过期入场中信号（execute_signals每tick调用，同一信号只警告一次）
        self._stale_entry_warned: set[str] = set()

        # 暂停状态
        self.opening_paused: bool = False
        self.closing_paused: bool = False
        # 写入缓存的启用开关：只随显式启停变化，不含回播等内部临时停用
        self._persisted_enabled: bool = True
        # 启动时从缓存读出的持仓，待init解析出当前合约后由restore_positions恢复
        self._restored_positions: list[PositionData] = []

        # 运行中信息
        self._pending_cmds: list[OrderCmd] = []
        self._hist_cmds: dict[str, OrderCmd] = {}

    @property
    def signal(self) -> Signal | None:
        """当前活跃信号（列表最后一条），兼容单信号策略的读写习惯"""
        return self.signals[-1] if self.signals else None

    @signal.setter
    def signal(self, value: Signal | None) -> None:
        """赋值追加新信号，置None清空信号列表（日内策略每日重置用）"""
        if value is None:
            self.signals = []
        else:
            self.signals.append(value)

    async def init(self, trading_day: datetime) -> bool:
        """策略初始化"""
        logger.info(f"策略 [{self.strategy_id}] 初始化...")
        self.inited = True
        self._pending_cmds = []
        self._hist_cmds = {}
        self.signal = None
        self.trading_day = trading_day

        # 解析参数
        if self.config.params:
            self.param = BaseParam.model_validate(self.config.params)
            resolved = self._resolve_param_symbol(self.param.symbol)
            if resolved is None:
                # 连续代码解析失败（切换表缺失/表头不符等），拒绝init避免跑在不存在的合约上
                self.enabled = False
                logger.error(
                    f"策略 [{self.strategy_id}] 主力连续代码解析失败，拒绝init: {self.param.symbol}"
                )
                return False
            self.symbol = resolved
            self.volume = self.param.volume
        else:
            self.enabled = False
            logger.error(f"策略 [{self.strategy_id}] 未配置参数")
            return False

        return True

    def init_positions(self, positions: list[PositionData]) -> None:
        """
        初始化策略持仓（从策略缓存恢复）

        Args:
            positions: 持仓列表
        """
        self._positions.clear()
        for pos in positions:
            self._positions[pos.symbol] = pos
            logger.info(
                f"策略 [{self.strategy_id}] 加载持仓: {pos.symbol} "
                f"多仓={pos.pos_long}({pos.pos_long_td or 0}/{pos.pos_long_yd or 0}), "
                f"空仓={pos.pos_short}({pos.pos_short_td or 0}/{pos.pos_short_yd or 0})"
            )

        # 订阅遗留合约行情（换月后老合约不在配置中，平仓下单需要其对手价）
        if self.trading_engine is not None:
            stale_symbols = [
                symbol
                for symbol, pos in self._positions.items()
                if symbol != self.symbol and pos.total_pos > 0
            ]
            if stale_symbols:
                logger.warning(
                    f"策略 [{self.strategy_id}] 检测到遗留持仓合约: {stale_symbols}，"
                    f"当前配置合约: {self.symbol}，将在收到行情后自动平仓"
                )
                self.trading_engine.subscribe_symbol(stale_symbols)

    def get_params(self) -> list[dict[str, Any]]:
        """获取策略参数（包含元数据）"""
        # 获取基础参数定义
        if not self.param:
            return []
        definitions = self.param.get_param_definitions()
        return definitions

    async def load_hist_bars(self, symbol: str, start: datetime, end: datetime) -> list[BarData]:
        """加载历史K线数据"""
        if self.strategy_manager is None:
            logger.error(f"策略 [{self.strategy_id}] 的 strategy_manager 未初始化")
            return []
        logger.info(
            f"策略 [{self.strategy_id}] 加载历史K线数据: {symbol} {self.bar_type} {start} - {end}"
        )
        return await self.strategy_manager.load_hist_bars(symbol, self.bar_type, start, end)

    async def load_hist_start(
        self, symbol: str, trading_day: datetime, n_days: int = 5
    ) -> datetime:
        """查询历史K线最近n个交易日的加载起点（按交易日回数，节假日不占天数）"""
        if self.strategy_manager is None:
            logger.error(f"策略 [{self.strategy_id}] 的 strategy_manager 未初始化")
            return trading_day - timedelta(days=n_days)
        return await self.strategy_manager.get_hist_start(
            symbol, self.bar_type, trading_day, n_days
        )

    def get_signals(self) -> list[dict[str, Any]]:
        """获取全部信号（含历史批次）"""
        return [s.model_dump() for s in self.signals]

    def _register_signal(self, sig: Signal) -> None:
        """
        注册新信号（信号创建统一入口）：入台账前先尝试认领孤儿持仓为已成交

        认领必须在发出任何报单前完成（在途成交会同时更新持仓与信号成交，
        事后再认领会重复计入），因此创建点必须经此入口，不允许直接append。
        """
        self._adopt_orphan_position(sig)
        self.signals.append(sig)

    def _adopt_orphan_position(self, sig: Signal) -> None:
        """
        认领孤儿持仓：策略净持仓中未被未了结信号占用的同向部分，计为新信号已成交

        仅认领同合约、同方向的孤儿（方向相反意味着需要真实反手交易，不认领），
        成交价按持仓均价回填；不足部分由信号执行引擎照常补报单。
        """
        if sig.side == 0:
            return
        pos = self._positions.get(sig.symbol)
        if pos is None:
            return
        occupied = sum(
            s.side * self._exit_remaining(s) for s in self.signals if s.symbol == sig.symbol
        )
        orphan = (pos.pos_long - pos.pos_short) - occupied
        if orphan * sig.side <= 0:
            return
        adopt = min(abs(sig.entry_volume) - sig.entry_filled_volume, abs(orphan))
        if adopt <= 0:
            return
        sig.entry_fill_price = (
            pos.hold_price_long if sig.side == 1 else pos.hold_price_short
        ) or 0.0
        sig.entry_filled_volume += adopt
        logger.warning(
            f"策略 [{self.strategy_id}] 信号 {sig.signal_id} 认领孤儿持仓 {adopt}手"
            f"（净持仓占用外剩余{orphan}，均价{sig.entry_fill_price}），该部分不再报单"
        )

    async def clear_signals_for_replay(self) -> None:
        """回播前清除待重算的信号（日内策略：仅当日；隔夜策略重写为全部）"""
        await self.clear_today_signals()

    async def replay_trading_days(self, trading_date: datetime) -> list[datetime]:
        """
        回放的交易日列表（按序逐日分段回放，每段init重置日界状态）

        日内策略默认仅当日；隔夜策略（如ASYM）重写为含上一交易日，
        以完整重建结转批次的台账。

        Args:
            trading_date: 当前交易日

        Returns:
            交易日列表（按时间升序，最后一段为当前交易日）
        """
        return [trading_date]

    async def clear_today_signals(self) -> None:
        """
        清除当日信号及其在途指令（回播重建用），历史结转批次保留

        先撤销在途指令再清除：成交回报按cmd.signal_id路由，指令在途时清信号
        会导致后续成交无法归因。清除后写缓存，防止init从缓存恢复出已清除的信号。
        """
        today = self._today_str()
        if not today:
            return
        removed_ids = {s.signal_id for s in self.signals if s.entry_date == today}
        if not removed_ids:
            return
        for cmd in list(self._pending_cmds):
            if cmd.signal_id in removed_ids and not cmd.is_finished:
                await self.cancel_order_cmd(cmd)
        self.signals = [s for s in self.signals if s.entry_date != today]
        self.save_state()
        logger.info(f"策略 [{self.strategy_id}] 回播重建：已清除当日信号 {sorted(removed_ids)}")

    def signal_net_volume(self) -> int:
        """未了结信号净头寸（正多负空）：应与策略净持仓一致，不一致说明台账与持仓脱节"""
        net = 0
        for s in self.signals:
            remaining = self._exit_remaining(s)
            if remaining > 0:
                net += s.side * remaining
        return net

    def get_today_signals(self) -> list[dict[str, Any]]:
        """获取今日有效信号：未结束 + 已结束但退出日期是今日（详情页展示用，按入场时间倒序）"""
        today = self._today_str()
        signals = [s for s in self.signals if not s.exit_date or s.exit_date == today]
        signals.sort(key=lambda s: (s.entry_date, s.entry_time or time.min), reverse=True)
        return [s.model_dump() for s in signals]

    def _today_str(self) -> str:
        """当前交易日字符串"""
        return self.trading_day.strftime("%Y-%m-%d") if self.trading_day else ""

    def _new_signal_id(self, entry_date: str) -> str:
        """生成确定性信号ID（同日多条时加序号，重启/回播幂等）"""
        seq = sum(1 for s in self.signals if s.entry_date == entry_date) + 1
        return f"{self.strategy_id}.{entry_date}.{seq}"

    def get_indicators(self) -> dict[str, Any] | None:
        """获取当日盘中指标数据（子类按需重写，默认无指标图）"""
        return None

    def update_params(self, params: dict[str, Any]) -> None:
        """
        更新策略参数（只更新内存并写入策略缓存，不写入配置文件）
        合约切换（换月）时同步合约代码、清理老合约状态并重新订阅行情；
        盘中切换后如需重建指标状态，需手动触发行情回播

        Args:
            params: 要更新的参数字典
        """
        if self.param is None:
            logger.warning(f"策略 [{self.strategy_id}] 参数未初始化，忽略更新: {params}")
            return
        for key, value in params.items():
            if hasattr(self.param, key):
                setattr(self.param, key, value)
                # 同步到内存配置，避免后续 init/回播从旧配置回读老合约
                self.config.params[key] = value
            else:
                logger.warning(f"策略 [{self.strategy_id}] 参数 {key} 不存在")

        self._sync_symbol_from_param()
        self.save_state()
        logger.info(f"策略 [{self.strategy_id}] 参数已更新: {params}")

    def _resolve_param_symbol(self, symbol: str) -> str | None:
        """
        解析参数中的主力连续代码（如IC999）为当前交易日实际合约，并回写参数

        连续代码解析失败时返回None（fail-fast，由调用方拒绝init或保持原合约）。

        Returns:
            实际合约代码；非连续代码原样返回；连续代码查表失败返回None
        """
        day = self.trading_day.date() if self.trading_day else datetime.now().date()
        resolved = resolve_symbol(symbol, day)
        if is_continuous_code(symbol) and resolved == symbol:
            # resolve_symbol查表失败时原样返回连续代码，视为解析失败
            return None
        # 连续代码仅保留在配置文件（yaml_params快照/CSV），加载后参数统一为实际合约；
        # 重载时从快照重读连续代码重新查表，实现换月跟随
        if resolved != symbol and self.param:
            self.param.symbol = resolved
            self.config.params["symbol"] = resolved
        return resolved

    def _sync_symbol_from_param(self) -> None:
        """参数更新后同步合约代码，合约切换时清理状态并重新订阅行情（换月场景）"""
        if not self.param or not self.param.symbol:
            return
        new_symbol = self._resolve_param_symbol(self.param.symbol)
        if new_symbol is None:
            logger.error(
                f"策略 [{self.strategy_id}] 主力连续代码解析失败，保持原合约: {self.param.symbol}"
            )
            return
        if new_symbol == self.symbol:
            return
        old_symbol = self.symbol
        self.symbol = new_symbol
        logger.info(f"策略 [{self.strategy_id}] 合约切换: {old_symbol} -> {self.symbol}")
        # 旧信号基于老合约价格产生，清理避免新合约价格误触发止盈止损
        self.clear_signal()
        # 清理老合约相关状态（指标缓存等）
        self._on_symbol_changed(old_symbol)
        if self.strategy_manager:
            self.strategy_manager.ensure_symbol_subscription(self)

    def _on_symbol_changed(self, old_symbol: str) -> None:
        """
        合约切换钩子，子类重写以清理老合约的指标状态

        Args:
            old_symbol: 切换前的合约代码
        """

    def update_signal(self, data: dict[str, Any]) -> None:
        """
        更新策略信号（内存更新后写入策略缓存）

        Args:
            data: 要更新的信号字典，带 signal_id 时定位对应信号，否则更新最新一条
        """
        data = dict(data)
        signal_id = data.pop("signal_id", "")
        sig = self.signal
        if signal_id:
            sig = next((s for s in self.signals if s.signal_id == signal_id), None)
            if sig is None:
                logger.warning(f"策略 [{self.strategy_id}] 信号更新失败: 未找到信号 [{signal_id}]")
                return
        if not sig:
            # 无信号时按新增处理（走add_signal生成确定性signal_id，避免空白信号写入缓存时ID重复）
            self.add_signal(data)
            return

        # side 为派生的兼容字段：前端传 side(+可选无符号entry_volume) 时转为带符号手数
        side = data.pop("side", None)
        if side:
            base_vol = abs(int(data.get("entry_volume") or 0)) or abs(sig.entry_volume)
            data["entry_volume"] = base_vol * int(side)

        # 一致性校验：手数链 退出成交 ≤ 建仓成交 ≤ |入场手数|；退出成交以退出日期为前提
        new_entry_volume = int(data.get("entry_volume", sig.entry_volume) or 0)
        new_entry_filled = int(data.get("entry_filled_volume", sig.entry_filled_volume) or 0)
        new_exit_filled = int(data.get("exit_filled_volume", sig.exit_filled_volume) or 0)
        new_exit_date = data.get("exit_date", sig.exit_date) or ""
        if new_entry_filled > abs(new_entry_volume):
            raise ValueError("建仓成交手数不能大于入场手数")
        if new_exit_filled > new_entry_filled:
            raise ValueError("退出成交手数不能大于建仓成交手数")
        if new_exit_filled > 0 and not new_exit_date:
            raise ValueError("设置退出成交手数需先设置退出日期")

        # 更新信号
        for key, value in data.items():
            if hasattr(sig, key):
                # 时刻字段：字符串转time，空串归一为None
                if key in ["entry_time", "exit_time"] and isinstance(value, str):
                    value = time.fromisoformat(value) if value else None
                setattr(sig, key, value)

        self.save_state()
        logger.info(f"策略 [{self.strategy_id}] 信号已更新: side={sig.side}")

    def add_signal(self, data: dict[str, Any]) -> None:
        """
        添加一条新信号（内存更新后随 update_signal 写入策略缓存）

        Args:
            data: 信号字段字典（无需 signal_id，自动生成）
        """
        today = self._today_str()
        sig = Signal(
            signal_id=self._new_signal_id(today),
            symbol=self.symbol,
            entry_date=today,
        )
        self.signal = sig
        try:
            self.update_signal({**data, "signal_id": sig.signal_id})
        except Exception:
            self.signals.remove(sig)
            raise
        logger.info(f"策略 [{self.strategy_id}] 信号已添加: {sig.signal_id}")

    def clear_signal(self) -> None:
        """清除策略信号（无信号状态），同步写入策略缓存（否则重启后复活）"""
        if self.signal:
            logger.info(f"策略 [{self.strategy_id}] 信号已清除 (原信号: {self.signal})")
            self.signal = None
            self.save_state()
        else:
            logger.debug(f"策略 [{self.strategy_id}] 无信号需要清除")

    def delete_signal(self, signal_id: str) -> None:
        """
        删除单条信号（内存移除后同步写入策略缓存）

        未了结信号允许删除：持仓归因随记录消失，策略净持仓与信号净头寸
        出现脱节（列表黄标提示），由人工核对处理；
        有在途指令的信号禁止删除——成交回报按signal_id路由，删除后回报无处回填

        Args:
            signal_id: 要删除的信号ID

        Raises:
            ValueError: 信号不存在或有在途指令
        """
        sig = next((s for s in self.signals if s.signal_id == signal_id), None)
        if sig is None:
            raise ValueError(f"信号不存在: {signal_id}")
        if self._has_pending_signal_cmd(signal_id):
            raise ValueError("该信号有进行中的报单指令，无法删除")
        self.signals.remove(sig)
        self.save_state()
        logger.info(f"策略 [{self.strategy_id}] 信号已删除: {sig}")

    # ==================== 信号执行引擎（台账制，锁仓交易） ====================

    def _lock_enabled(self) -> bool:
        """锁仓交易模式"""
        return bool(self.param and self.param.lock_position)

    def _exit_remaining(self, sig: Signal) -> int:
        """信号待退出手数（实际建仓成交 - 已退出成交）"""
        return sig.entry_filled_volume - sig.exit_filled_volume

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

    def _account_td_volume(self, symbol: str, closing_long: bool) -> int | None:
        """
        账户级当日同方向今仓手数（中金所平今认定依据：平仓时账户存在未匹配的
        当日开仓即按时间序认定平今，含其他策略/手动单的开仓）

        Args:
            symbol: 合约代码
            closing_long: True=将要平多（查今多仓），False=将要平空（查今空仓）

        Returns:
            今仓手数；非中金所合约返回0（平今为显式CLOSETODAY或先进先出规则，
            直接平仓即平昨）；引擎/合约信息缺失无法查证时返回None
        """
        engine = self.trading_engine
        if engine is None:
            return None
        contract = engine.get_contract(symbol)
        if contract is None:
            return None
        if contract.exchange != Exchange.CFFEX:
            return 0
        position = engine.get_position(engine.std_symbol(symbol))
        if position is None:
            return 0
        return int((position.pos_long_td if closing_long else position.pos_short_td) or 0)

    def _build_entry_cmds(self, sig: Signal, remaining: int) -> list[OrderCmd]:
        """
        建仓指令：锁仓模式下优先平锁对子反向腿激活（昨仓按普通平仓费），不足再开仓

        平空与开多同为BUY、平多与开空同为SELL，仅开平标志不同。
        激活平仓前查账户级今仓：当日同方向今仓>0时激活会被认定平今，
        跳过激活直接开仓（锁对子留待今仓清零后的入场再消耗）。
        """
        direction = Direction.BUY if sig.side == 1 else Direction.SELL
        side_text = "多头" if sig.side == 1 else "空头"
        close_vol = 0
        if self._lock_enabled():
            td = self._account_td_volume(sig.symbol, closing_long=(sig.side == -1))
            if td is not None and td > 0:
                logger.info(
                    f"策略 [{self.strategy_id}] 账户当日今仓{td}手，跳过锁仓激活直接开仓规避平今"
                )
            else:
                position = self._get_or_create_position(sig.symbol)
                long_used, short_used = self._active_used(sig.symbol)
                if sig.side == 1:
                    activatable = max(0, (position.pos_short or 0) - short_used)
                else:
                    activatable = max(0, (position.pos_long or 0) - long_used)
                close_vol = min(remaining, activatable)
                if close_vol > 0:
                    logger.info(
                        f"策略 [{self.strategy_id}] 锁仓激活: 平反向腿{close_vol}手代替开仓"
                    )
        cmds: list[OrderCmd] = []
        if close_vol > 0:
            cmds.append(
                OrderCmd(
                    symbol=sig.symbol,
                    offset=Offset.CLOSE,
                    direction=direction,
                    volume=close_vol,
                    price=sig.entry_price,
                    order_type=OrderType.MARKET,
                    signal_id=sig.signal_id,
                    remark=f"信号：开{side_text}(锁仓)",
                )
            )
        if remaining - close_vol > 0:
            cmds.append(
                OrderCmd(
                    symbol=sig.symbol,
                    offset=Offset.OPEN,
                    direction=direction,
                    volume=remaining - close_vol,
                    price=sig.entry_price,
                    order_type=OrderType.MARKET,
                    signal_id=sig.signal_id,
                    remark=f"信号：开{side_text}",
                )
            )
        return cmds

    def _build_exit_cmds(self, sig: Signal, remaining: int) -> list[OrderCmd]:
        """
        退出指令：非锁仓模式直接平仓；锁仓模式按账户级今仓动态决策——
        当日同方向今仓为0（含非中金所合约）时直接平仓即平昨，>0时
        反向开仓锁仓规避平今（锁对子由后续入场激活消耗），
        无法查证时维持锁仓（费安全兜底）

        平多与开空同为SELL、平空与开多同为BUY，仅开平标志不同。
        """
        direction = Direction.SELL if sig.side == 1 else Direction.BUY
        side_text = "多头" if sig.side == 1 else "空头"
        offset = Offset.CLOSE
        if self._lock_enabled():
            td = self._account_td_volume(sig.symbol, closing_long=(sig.side == 1))
            if td is None or td > 0:
                offset = Offset.OPEN
                logger.info(
                    f"策略 [{self.strategy_id}] 锁仓退出: {sig.signal_id} "
                    f"反向开仓{remaining}手代替平仓（账户今仓{td}）"
                )
        remark = f"信号：平{side_text}" + ("(锁仓)" if offset == Offset.OPEN else "")
        return [
            OrderCmd(
                symbol=sig.symbol,
                offset=offset,
                direction=direction,
                volume=remaining,
                price=sig.exit_price,
                order_type=OrderType.MARKET,
                signal_id=sig.signal_id,
                remark=remark,
            )
        ]

    # ==================== 策略缓存（state_cache） ====================

    def _account_id(self) -> str | None:
        if self.strategy_manager and self.strategy_manager.trading_engine:
            return self.strategy_manager.trading_engine.account_id
        return None

    def _load_state(self) -> StrategyState | None:
        """读取并校验策略缓存；无缓存或缓存不可用返回None"""
        account_id = self._account_id()
        if not account_id:
            return None
        data = state_cache.load_state(account_id, self.strategy_id)
        if data is None:
            return None
        try:
            return StrategyState.model_validate(data)
        except Exception:
            logger.exception("策略 [{}] 策略缓存内容无效，忽略", self.strategy_id)
            return None

    def restore_config(self) -> bool:
        """
        从缓存恢复策略配置与启停状态（生效参数、启用开关、停开停平）

        Returns:
            bool: 是否恢复成功（False表示无缓存，由调用方按配置文件加载）
        """
        state = self._load_state()
        # 无参数的缓存不可用（如参数缺失时启动写入的空缓存），回退到配置文件加载
        if state is None or not state.params:
            return False
        self.config.params.update(state.params)
        self.enabled = state.enabled
        self._persisted_enabled = state.enabled
        self.opening_paused = state.opening_paused
        self.closing_paused = state.closing_paused
        self._restored_positions = list(state.positions)
        logger.info(
            f"策略 [{self.strategy_id}] 已从缓存恢复配置: 启用={self.enabled} "
            f"停开={self.opening_paused} 停平={self.closing_paused}"
        )
        return True

    def restore_positions(self) -> None:
        """
        从缓存恢复策略持仓（需在init解析出当前合约之后调用，才能识别遗留合约）

        持仓取自restore_config读到的缓存而非重读文件：init过程中如有写缓存，
        此时内存还没有持仓，重读会拿到被清空的持仓
        """
        positions, self._restored_positions = self._restored_positions, []
        self.init_positions(positions)

    def _load_signals(self) -> None:
        """从策略缓存恢复有效信号"""
        self.signals = []
        state = self._load_state()
        if state is None:
            return
        self.signals = list(state.signals)
        if self.signals:
            open_count = sum(1 for s in self.signals if s.status != SignalStatus.FINISHED)
            logger.info(
                f"策略 [{self.strategy_id}] 恢复信号 {len(self.signals)} 条（未了结 {open_count}）"
            )

    def _effective_signals(self) -> list[Signal]:
        """需缓存的有效信号：未完结或完结日期为今天"""
        today = self._today_str()
        return [
            s for s in self.signals if s.status != SignalStatus.FINISHED or s.exit_date == today
        ]

    def save_state(self) -> None:
        """写入策略缓存（配置、启停、停开停平、有效信号、策略持仓）"""
        account_id = self._account_id()
        if not account_id:
            return
        try:
            state = StrategyState(
                account_id=account_id,
                strategy_id=self.strategy_id,
                updated_at=datetime.now(),
                enabled=self._persisted_enabled,
                opening_paused=self.opening_paused,
                closing_paused=self.closing_paused,
                params=self.config.params,
                signals=self._effective_signals(),
                positions=[p for p in self._positions.values() if p.total_pos > 0],
            )
            state_cache.save_state(
                account_id, self.strategy_id, state.model_dump(mode="json", exclude=_STATE_EXCLUDE)
            )
        except Exception:
            logger.exception("策略 [{}] 写入策略缓存失败", self.strategy_id)

    # ==================== 持仓管理（支持多合约）====================

    def _get_or_create_position(self, symbol: str) -> PositionData:
        """
        获取或创建指定合约的持仓对象

        Args:
            symbol: 合约代码

        Returns:
            PositionData: 持仓对象
        """
        if symbol not in self._positions:
            if self.trading_engine is None:
                raise Exception(f"策略 [{self.strategy_id}] 交易引擎未初始化")
            contract = self.trading_engine.get_contract(symbol)
            if not contract:
                logger.error(f"策略 [{self.strategy_id}] 未找到合约信息: {symbol}")
                raise Exception(f"策略 [{self.strategy_id}] 未找到合约信息: {symbol}")
            self._positions[symbol] = PositionData(
                symbol=symbol,
                exchange=contract.exchange,
                multiple=contract.multiple,
                strategy_id=self.strategy_id,
            )
        return self._positions[symbol]

    def get_position(self, symbol: str | None = None) -> PositionData | None:
        """
        获取指定合约的持仓信息

        Args:
            symbol: 合约代码，默认为None（返回主合约持仓）

        Returns:
            PositionData: 持仓数据，如果不存在则返回None
        """
        symbol = symbol or self.symbol
        return self._positions.get(symbol)

    def get_all_positions(self) -> dict[str, PositionData]:
        """
        获取所有合约的持仓

        Returns:
            dict[str, PositionData]: {symbol -> position}
        """
        return self._positions.copy()

    async def execute_signals(self) -> None:
        """
        信号台账执行引擎（支持锁仓模式）：按信号剩余手数发单——
        未退出信号补建仓（锁仓下优先激活反向腿），已退出信号补退出（锁仓下反向开仓），
        每信号互斥（有进行中指令则跳过），未完成部分下次调用自动重试。
        入场日期早于今日且仍入场中的信号不自动补入场（入场基准时点已过），
        需人工交易后通过前端编辑实际入场手数对齐台账
        """
        if self.param is None:
            return
        today = self._today_str()
        for sig in self.signals:
            if self._has_pending_signal_cmd(sig.signal_id):
                continue
            if sig.exit_date:
                remaining = self._exit_remaining(sig)
                if remaining > 0:
                    await self.send_order_cmds(self._build_exit_cmds(sig, remaining))
            else:
                remaining = abs(sig.entry_volume) - sig.entry_filled_volume
                if remaining > 0:
                    if today and sig.entry_date and sig.entry_date < today:
                        if sig.signal_id not in self._stale_entry_warned:
                            self._stale_entry_warned.add(sig.signal_id)
                            logger.warning(
                                f"策略 [{self.strategy_id}] 信号 {sig.signal_id} 入场日期为 "
                                f"{sig.entry_date}（早于今日）且仍入场中，不自动补入场；"
                                f"如需建仓请人工交易后通过前端调整实际入场手数"
                            )
                        continue
                    await self.send_order_cmds(self._build_entry_cmds(sig, remaining))

    async def close_stale_positions(self) -> None:
        """
        平掉与当前配置合约不一致的遗留持仓（换月场景）。
        由定时任务（JobManager.close_stale_positions）每日开盘后触发一次。
        平仓量以策略持仓记录为准，OrderCmd执行时会按账户实际持仓校验并拆今昨仓。
        未了结信号覆盖的旧合约属正常隔夜持仓，由信号引擎在原合约退出，跳过不平
        （此处平仓不带signal_id，成交不归因信号，引擎会重复退出导致反向超仓）。
        双腿串行平仓（先平多再平空），避免同时挂出互撞自成交。
        """
        if self.closing_paused:
            return
        protected = {s.symbol for s in self.signals if s.entry_filled_volume > s.exit_filled_volume}
        for symbol, position in list(self._positions.items()):
            if symbol == self.symbol or position.total_pos <= 0:
                continue
            if symbol in protected:
                logger.info(
                    f"策略 [{self.strategy_id}] 遗留持仓 {symbol} 有未了结信号覆盖，跳过平仓"
                )
                continue

            cmds: list[OrderCmd] = []
            if position.pos_long > 0:
                cmds.append(
                    OrderCmd(
                        symbol=symbol,
                        offset=Offset.CLOSE,
                        direction=Direction.SELL,
                        volume=position.pos_long,
                        price=0,
                        remark="换月：平多头",
                    )
                )
            if position.pos_short > 0:
                cmds.append(
                    OrderCmd(
                        symbol=symbol,
                        offset=Offset.CLOSE,
                        direction=Direction.BUY,
                        volume=position.pos_short,
                        price=0,
                        remark="换月：平空头",
                    )
                )
            if cmds:
                logger.info(
                    f"策略 [{self.strategy_id}] 平遗留持仓 {symbol} "
                    f"(多{position.pos_long}/空{position.pos_short})，"
                    f"与配置合约 {self.symbol} 不一致"
                )
                await self._send_cmds_serial(cmds)

    async def _send_cmds_serial(self, cmds: list[OrderCmd]) -> None:
        """
        串行发单：逐条等待完结再发下一条。
        锁对子双腿同时挂出时，薄盘口下先挂出的剩余单会成为最优对手价，
        可能被自己的后一腿撮合（自成交）；串行后两腿之间短暂单边敞口可接受。
        """
        loop = asyncio.get_running_loop()
        for cmd in cmds:
            await self.send_order_cmds([cmd])
            deadline = loop.time() + (cmd.cmd_timeout or 300) + 60
            while not cmd.is_finished and loop.time() < deadline:
                await asyncio.sleep(0.5)
            if not cmd.is_finished:
                logger.warning(
                    f"策略 [{self.strategy_id}] 指令等待完结超时，"
                    f"剩余腿留待次日任务重试: {cmd.cmd_id}"
                )
                return

    def _on_cmd_change(self, cmd: OrderCmd) -> None:
        """处理订单状态变化（支持多指令和多合约持仓）"""
        if not cmd.is_finished:
            return

        # 等报单指令完成，指令中的成交数量不会变化了，再更新持仓
        if cmd.filled_volume > 0:
            # 获取或创建对应合约的持仓对象
            position = self._get_or_create_position(cmd.symbol)

            # 使用 PositionData 的更新方法
            trade_data = TradeData(
                trade_id=cmd.cmd_id,
                order_id=cmd.cmd_id,
                symbol=cmd.symbol,
                direction=cmd.direction,
                offset=cmd.offset,
                price=cmd.filled_price,
                volume=cmd.filled_volume,
                account_id=position.extras.get("account_id", ""),
            )
            position.update_position(trade_data)

            logger.info(
                f"策略 [{self.strategy_id}] {cmd.symbol} 持仓更新: "
                f"方向={cmd.direction.value}, 开平={cmd.offset.value}, "
                f"数量={cmd.filled_volume}, 价格={cmd.filled_price}, "
                f"当前持仓 多={position.pos_long}({position.pos_long_td or 0}/{position.pos_long_yd or 0}) "
                f"空={position.pos_short}({position.pos_short_td or 0}/{position.pos_short_yd or 0})"
            )

            # 同步写入策略缓存
            self.save_state()

        if cmd.finish_reason and "报单被拒" in cmd.finish_reason:
            if cmd.offset == Offset.OPEN:
                self.opening_paused = True
            elif cmd.offset == Offset.CLOSE:
                self.closing_paused = True
            self.save_state()

        # 信号成交回填（按signal_id路由，一对多场景累计各cmd成交）
        if cmd.signal_id and cmd.filled_volume > 0:
            sig = next((s for s in self.signals if s.signal_id == cmd.signal_id), None)
            if sig is not None:
                self._accumulate_signal_fill(sig, cmd)

        # 从pending列表中移除完成的指令
        if cmd in self._pending_cmds:
            self._pending_cmds.remove(cmd)
        # 保存到历史
        self._hist_cmds[cmd.cmd_id] = cmd

    def _accumulate_signal_fill(self, sig: Signal, cmd: OrderCmd) -> None:
        """把cmd成交累计到信号上（加权均价），并触发子类钩子"""
        # 腿判定：顺信号方向为建仓腿、逆向为退出腿
        # （锁仓下开平标志与语义解耦——平空激活是CLOSE、锁仓退出是OPEN，但方向不变）
        if (cmd.direction == Direction.BUY) == (sig.side == 1):
            total = sig.entry_filled_volume + cmd.filled_volume
            sig.entry_fill_price = (
                sig.entry_fill_price * sig.entry_filled_volume
                + cmd.filled_price * cmd.filled_volume
            ) / total
            sig.entry_filled_volume = total
        else:
            total = sig.exit_filled_volume + cmd.filled_volume
            sig.exit_fill_price = (
                sig.exit_fill_price * sig.exit_filled_volume + cmd.filled_price * cmd.filled_volume
            ) / total
            sig.exit_filled_volume = total
        logger.info(
            f"策略 [{self.strategy_id}] 信号成交回填: {sig.signal_id} "
            f"开{sig.entry_filled_volume}手@{sig.entry_fill_price:.2f} "
            f"平{sig.exit_filled_volume}手@{sig.exit_fill_price:.2f}"
        )
        self._on_signal_fill(sig, cmd)

    def _on_signal_fill(self, sig: Signal, cmd: OrderCmd) -> None:
        """信号成交回填钩子：持久化信号台账（子类可重写追加逻辑）"""
        self.save_state()

    def get_trading_status(self) -> str:
        """是否正在交易中(开仓中，平仓中)"""
        open_count = sum(
            1 for cmd in self._pending_cmds if not cmd.is_finished and cmd.offset == Offset.OPEN
        )
        close_count = sum(
            1 for cmd in self._pending_cmds if not cmd.is_finished and cmd.offset == Offset.CLOSE
        )

        if open_count > 0:
            return f"开仓中({open_count})"
        if close_count > 0:
            return f"平仓中({close_count})"
        return ""

    def enable(self, status: bool = True, *, persist: bool = True) -> bool:
        """
        启用/停用策略

        Args:
            status: True启用，False停用
            persist: 是否写入策略缓存；回播等内部临时停用传False，重启后不保留该状态

        Returns:
            bool: 是否成功
        """
        self.enabled = status
        if persist:
            self._persisted_enabled = status
        logger.info(f"策略 [{self.strategy_id}] 启用" if status else "禁用")
        if persist:
            self.save_state()
        return True

    # ==================== 事件回调（异步版本）====================
    async def on_tick(self, tick: TickData) -> None:
        """Tick行情回调（异步版本）"""
        pass

    async def on_bar(self, bar: BarData) -> bool:
        """Bar行情回调公共部分：过滤非本策略合约并记录收bar日志

        子类覆写on_bar时以 `if not await super().on_bar(bar): return` 开头。

        Returns:
            bool: 是否为本策略合约的bar（False=已过滤，子类不应继续处理）
        """
        if bar.symbol != self.symbol:
            return False
        logger.info(
            f"策略 [{self.strategy_id}] 收到新bar: {bar.symbol} {bar.interval} {bar.datetime} "
            f"open:{bar.open_price} close:{bar.close_price} update:{bar.update_time} type:{bar.type}"
        )
        return True

    async def on_order(self, order: OrderData) -> None:
        """订单状态回调（异步版本）"""
        pass

    async def on_trade(self, trade: TradeData) -> None:
        """成交回调（异步版本）"""
        pass

    # ==================== 交易接口 ====================
    async def send_order_cmds(self, cmds: list[OrderCmd]) -> None:
        """发送报单指令（支持多指令）；回放期间抑制发单，恢复交易后由tick驱动的execute_signals统一补差"""
        if self.param is None:
            logger.error(f"策略 [{self.strategy_id}] 的参数未初始化")
            return
        if self._replaying:
            logger.info(
                f"策略 [{self.strategy_id}] 回放中，抑制报单: "
                f"{[(c.direction, c.offset, c.volume) for c in cmds]}"
            )
            return

        for cmd in cmds:
            if cmd.offset == Offset.CLOSE and self.closing_paused:
                logger.warning(f"策略 [{self.strategy_id}] 暂停平仓")
                continue
            if cmd.offset == Offset.OPEN and self.opening_paused:
                logger.warning(f"策略 [{self.strategy_id}] 暂停开仓")
                continue

            self._pending_cmds.append(cmd)
            self._hist_cmds[cmd.cmd_id] = cmd
            if cmd.on_change is None:
                cmd.on_change = self._on_cmd_change

            cmd.source = f"策略-{self.strategy_id}"
            cmd.order_timeout = self.param.order_timeout
            cmd.cmd_timeout = self.param.cmd_timeout
            cmd.volume_per_order = self.param.volume_per_order

            if self.strategy_manager is None:
                logger.error(f"策略 [{self.strategy_id}] 的 strategy_manager 未初始化")
                return
            await self.strategy_manager.send_order_cmd(self.strategy_id, cmd)

    def _has_pending_signal_cmd(self, signal_id: str) -> bool:
        """指定信号是否有进行中的指令（1:N重试的幂等保护）"""
        return any(cmd.signal_id == signal_id and not cmd.is_finished for cmd in self._pending_cmds)

    async def cancel_order_cmd(self, order_cmd: OrderCmd) -> None:
        """取消报单指令"""
        if self.strategy_manager is None:
            logger.error(f"策略 [{self.strategy_id}] 的 strategy_manager 未初始化")
            return
        await self.strategy_manager.cancel_order_cmd(self.strategy_id, order_cmd)

    def set_opening_paused(self, paused: bool) -> None:
        """
        设置开仓暂停状态

        Args:
            paused: True-暂停开仓, False-恢复开仓
        """
        self.opening_paused = paused
        status = "暂停" if paused else "恢复"
        logger.info(f"策略 [{self.strategy_id}] 开仓已{status}")
        self.save_state()

    def set_closing_paused(self, paused: bool) -> None:
        """
        设置平仓暂停状态

        Args:
            paused: True-暂停平仓, False-恢复平仓
        """
        self.closing_paused = paused
        status = "暂停" if paused else "恢复"
        logger.info(f"策略 [{self.strategy_id}] 平仓已{status}")
        self.save_state()
