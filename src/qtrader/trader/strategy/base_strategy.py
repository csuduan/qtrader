"""
策略基类（异步版本）
定义策略的接口和基本功能
"""

import asyncio
import json
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, Field, computed_field
from sqlalchemy import select

from qtrader.models.object import (
    BarData,
    Direction,
    Offset,
    OrderData,
    PositionData,
    TickData,
    TradeData,
)
from qtrader.models.po import SignalPo, SystemParamPo
from qtrader.trader.order_cmd import OrderCmd
from qtrader.utils.async_database import fetch_all, fetch_one, get_async_session
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.logger import get_logger

if TYPE_CHECKING:
    from qtrader.models.object import PositionData
    from qtrader.trader.strategy_manager import StrategyManager
    from qtrader.trader.trading_engine import TradingEngine

logger = get_logger(__name__)


class BaseParam(BaseModel):
    """策略公共参数"""

    symbol: str = Field(default="IM2603", title="合约代码")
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
    def status(self) -> str:
        """执行状态（派生自成交事实，不存储）: 入场中/持仓中/退出中/已结束"""
        vol = abs(self.entry_volume)
        if self.exit_date:
            # 该退的都退了（含无建仓成交的作废信号）即结束
            if (
                self.exit_filled_volume >= vol
                or self.exit_filled_volume >= self.entry_filled_volume
            ):
                return "已结束"
            return "退出中"
        if self.entry_filled_volume < vol:
            return "入场中"
        return "持仓中"

    def is_entry_done(self) -> bool:
        """建仓是否已全部成交"""
        return self.entry_filled_volume >= abs(self.entry_volume) > 0

    def is_exit_done(self) -> bool:
        """平仓是否已全部成交（未触发退出时视为未完成）"""
        return bool(self.exit_date) and self.exit_filled_volume >= abs(self.entry_volume)

    def __str__(self) -> str:
        return (
            f"Signal(id={self.signal_id}, {self.symbol} vol={self.entry_volume}, "
            f"entry={self.entry_price}@{self.entry_date} {self.entry_time}, "
            f"exit={self.exit_price}@{self.exit_date} {self.exit_time}, "
            f"exit_reason={self.exit_reason})"
        )


class BaseStrategy:
    """策略基类（异步版本）"""

    # 订阅bar列表（格式："symbol-interval"）
    def __init__(self, strategy_id: str, strategy_config: StrategyConfig):
        # 策略配置
        self.config: StrategyConfig = strategy_config
        # 策略ID
        self.strategy_id = strategy_id
        # 合约代码
        self.symbol: str = strategy_config.symbol
        # 目标手数
        self.volume: int = strategy_config.volume
        # k线类型
        self.bar_type: str = strategy_config.bar

        self.inited: bool = False
        self.enabled: bool = True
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

        # 暂停状态
        self.opening_paused: bool = False
        self.closing_paused: bool = False

        # 运行中信息
        self._pending_cmds: list[OrderCmd] = []
        self._hist_cmds: dict[str, OrderCmd] = {}

        # 后台任务引用（防止fire-and-forget任务被GC回收）
        self._bg_tasks: set[asyncio.Task[None]] = set()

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
            self.symbol = self.param.symbol
            self.volume = self.param.volume
        else:
            self.enabled = False
            logger.error(f"策略 [{self.strategy_id}] 未配置参数")
            return False

        return True

    def init_positions(self, positions: list[PositionData]) -> None:
        """
        初始化策略持仓（从数据库加载）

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

    def get_signal(self) -> (dict[str, Any]) | None:
        """获取今日最新一条信号（列表页展示用；无entry_date的历史/手动信号视为今日）"""
        today = self._today_str()
        today_signals = [s for s in self.signals if s.entry_date in ("", today)]
        return today_signals[-1].model_dump() if today_signals else None

    def get_signals(self) -> list[dict[str, Any]]:
        """获取全部信号（含历史批次）"""
        return [s.model_dump() for s in self.signals]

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
        更新策略参数（只更新内存，不写入文件）
        合约切换（换月）时同步合约代码、清理老合约状态并重新订阅行情；
        盘中切换后如需重建指标状态，需手动触发行情回播

        Args:
            params: 要更新的参数字典
        """
        for key, value in params.items():
            if hasattr(self.param, key):
                setattr(self.param, key, value)
                # 同步到内存配置，避免后续 init/回播从旧配置回读老合约
                self.config.params[key] = value
            else:
                logger.warning(f"策略 [{self.strategy_id}] 参数 {key} 不存在")

        self._sync_symbol_from_param()
        logger.info(f"策略 [{self.strategy_id}] 参数已更新: {params}")

    def _sync_symbol_from_param(self) -> None:
        """参数更新后同步合约代码，合约切换时清理状态并重新订阅行情（换月场景）"""
        if not self.param or not self.param.symbol or self.param.symbol == self.symbol:
            return
        old_symbol = self.symbol
        self.symbol = self.param.symbol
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
        更新策略信号（只更新内存，不写入文件）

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
            self.signal = Signal()
            sig = self.signal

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

        logger.info(f"策略 [{self.strategy_id}] 信号已更新: side={sig.side}")

    def add_signal(self, data: dict[str, Any]) -> None:
        """
        添加一条新信号（只更新内存，不写入文件）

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
        """清除策略信号（无信号状态）"""
        if self.signal:
            logger.info(f"策略 [{self.strategy_id}] 信号已清除 (原信号: {self.signal})")
            self.signal = None
        else:
            logger.debug(f"策略 [{self.strategy_id}] 无信号需要清除")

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

    def _build_exit_cmds(self, sig: Signal, remaining: int) -> list[OrderCmd]:
        """
        退出指令：锁仓模式一律反向开仓锁仓（开仓永不收平今费，无需判断当日开平额度；
        锁对子由后续入场激活或清理消耗）；非锁仓模式直接平仓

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

    async def _cleanup_residual_pairs(self) -> None:
        """锁仓模式：今日无信号时平掉残留锁对子双腿（本策略当日无交易，按普通平仓费）"""
        if not self._lock_enabled():
            return
        today = self._today_str()
        if any(s.entry_date == today for s in self.signals):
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

    # ==================== 信号持久化（signals表 + 旧版KV迁移） ====================

    def _signals_key(self) -> str:
        """旧版KV迁移读取用的key（子类可覆盖为历史key）"""
        return f"strategy_signals.{self.strategy_id}"

    def _account_id(self) -> str | None:
        if self.strategy_manager and self.strategy_manager.trading_engine:
            return self.strategy_manager.trading_engine.account_id
        return None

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

    def _signal_from_dict(self, d: dict[str, Any]) -> Signal:
        """旧版KV信号反序列化（子类可重写兼容历史格式）"""
        return Signal(**d)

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
                    f"策略 [{self.strategy_id}] 恢复信号 {len(self.signals)} 条（未了结 {open_count}）"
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

    def save_positions(self) -> None:
        """保存持仓到数据库（异步保存，不阻塞交易主循环）"""
        if not self.strategy_manager:
            return
        # 快照拷贝：落库期间持仓对象可能被后续回调修改
        positions = [p.model_copy() for p in self._positions.values() if p.total_pos > 0]
        if not positions:
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._save_positions_async(positions))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            # 无事件循环（如脚本直接调用），跳过并提示
            logger.warning(f"策略 [{self.strategy_id}] 无事件循环，跳过持仓保存")

    async def _save_positions_async(self, positions: list[PositionData]) -> None:
        if self.strategy_manager is None:
            return
        for position in positions:
            await self.strategy_manager.save_strategy_position(position)

    async def execute_signal(self) -> None:
        """执行信号（支持锁仓模式）"""
        if not self.signal or self.param is None:
            return

        signal = self.signal
        if signal.exit_time:
            # 平仓处理
            if self.param.lock_position:
                await self._handle_lock_close(signal)
            else:
                await self._handle_normal_close(signal)
        else:
            # 开仓处理
            if self.param.lock_position:
                await self._handle_lock_open(signal)
            else:
                await self._handle_normal_open(signal)

    async def close_stale_positions(self) -> None:
        """
        平掉与当前配置合约不一致的遗留持仓（换月场景）。
        由定时任务（JobManager.close_stale_positions）每日开盘后触发一次。
        平仓量以策略持仓记录为准，OrderCmd执行时会按账户实际持仓校验并拆今昨仓。
        """
        if self.closing_paused:
            return
        for symbol, position in list(self._positions.items()):
            if symbol == self.symbol or position.total_pos <= 0:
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
                    )
                )
            if cmds:
                logger.info(
                    f"策略 [{self.strategy_id}] 平遗留持仓 {symbol} "
                    f"(多{position.pos_long}/空{position.pos_short})，"
                    f"与配置合约 {self.symbol} 不一致"
                )
                await self.send_order_cmds(cmds)

    async def _handle_normal_close(self, signal: Signal) -> None:
        """正常模式平仓处理"""
        if self._has_pending_close_cmd():
            # 已有进行中的平仓指令
            return

        position = self.get_position(self.symbol)
        if not position:
            logger.error(f"策略 [{self.strategy_id}] 未找到持仓信息: {self.symbol}")
            return

        pos = position.pos_long if signal.side == 1 else position.pos_short
        if pos > 0:
            exit_cmd = OrderCmd(
                symbol=self.symbol,
                offset=Offset.CLOSE,
                direction=Direction.SELL if signal.side == 1 else Direction.BUY,
                volume=pos,
                price=0,
                signal_id=signal.signal_id,
            )
            await self.send_order_cmds([exit_cmd])

    async def _handle_lock_close(self, signal: Signal) -> None:
        """锁仓模式平仓：反向开仓实现锁仓，不平今，保证净头寸为0"""
        if self._has_pending_cmd():
            # 已有进行中的平仓指令
            return

        position = self._get_or_create_position(self.symbol)
        pos_net = position.pos
        if pos_net > 0:
            # 锁仓：净头寸为多，需要开空
            lock_cmd = OrderCmd(
                symbol=self.symbol,
                offset=Offset.OPEN,
                direction=Direction.SELL,
                volume=pos_net,
                price=0,
            )
            await self.send_order_cmds([lock_cmd])
        elif pos_net < 0:
            # 锁仓：净头寸为空，需要开多
            lock_cmd = OrderCmd(
                symbol=self.symbol,
                offset=Offset.OPEN,
                direction=Direction.BUY,
                volume=-pos_net,
                price=0,
            )
            await self.send_order_cmds([lock_cmd])

    async def _handle_normal_open(self, signal: Signal) -> None:
        """正常模式开仓处理"""
        if self._has_pending_cmd():
            return

        position = self._get_or_create_position(self.symbol)
        pos = position.pos_long if signal.side == 1 else position.pos_short
        if pos < self.volume:
            entry_cmd = OrderCmd(
                symbol=self.symbol,
                offset=Offset.OPEN,
                direction=Direction.BUY if signal.side == 1 else Direction.SELL,
                volume=self.volume - pos,
                price=0,
                signal_id=signal.signal_id,
            )
            await self.send_order_cmds([entry_cmd])

    async def _handle_lock_open(self, signal: Signal) -> None:
        """锁仓模式开仓：先平反向昨仓，再开新仓"""
        if self._has_pending_cmd():
            return

        position = self._get_or_create_position(self.symbol)
        cmds: list[OrderCmd] = []

        if signal.side == 1:
            pos_net = position.pos
            if pos_net > self.volume:
                # 净多超过目标手数了，优先平多(昨)，剩余开空
                target_volume = pos_net - self.volume
                close_volume = min(target_volume, position.pos_long_yd or 0)
                open_volume = target_volume - close_volume
                logger.info(
                    f"开多，净多头[{pos_net}]超过目标手数[{self.volume}]，优先平多(昨)[{close_volume}]手，剩余开空[{open_volume}]手"
                )
                if close_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.CLOSE,
                            direction=Direction.SELL,
                            volume=close_volume,
                            price=0,
                        )
                    )
                if open_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.OPEN,
                            direction=Direction.BUY,
                            volume=open_volume,
                            price=0,
                        )
                    )

            elif position.pos < self.volume:
                # 净多不足目标手数了，优先平空(昨)，剩余开多
                target_volume = self.volume - position.pos
                close_volume = min(target_volume, position.pos_short_yd or 0)
                open_volume = target_volume - close_volume
                logger.info(
                    f"开多，净多头[{position.pos}]不足目标手数[{self.volume}]，优先平空(昨)[{close_volume}]手，剩余开多[{open_volume}]手"
                )
                if close_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.CLOSE,
                            direction=Direction.BUY,
                            volume=close_volume,
                            price=0,
                        )
                    )
                if open_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.OPEN,
                            direction=Direction.BUY,
                            volume=open_volume,
                            price=0,
                        )
                    )
        if signal.side == -1:
            pos_net = -position.pos
            if pos_net > self.volume:
                # 净空超过目标手数了，优先平空(昨)，剩余开多
                target_volume = pos_net - self.volume
                close_volume = min(target_volume, position.pos_short_yd or 0)
                open_volume = target_volume - close_volume
                logger.info(
                    f"开空，净空头[{pos_net}]超过目标手数[{self.volume}]，优先平空(昨)[{close_volume}]手，剩余开多[{open_volume}]手"
                )
                if close_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.CLOSE,
                            direction=Direction.BUY,
                            volume=close_volume,
                            price=0,
                        )
                    )
                if open_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.OPEN,
                            direction=Direction.BUY,
                            volume=open_volume,
                            price=0,
                        )
                    )
            elif position.pos > -self.volume:
                # 净空不足目标手数了，优先平多(昨)，剩余开空
                target_volume = self.volume - (-position.pos)
                close_volume = min(target_volume, position.pos_long_yd or 0)
                open_volume = target_volume - close_volume
                logger.info(
                    f"开空，净空头[{pos_net}]不足目标手数[{self.volume}]，优先平多(昨)[{close_volume}]手，剩余开空[{open_volume}]手"
                )
                if close_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.CLOSE,
                            direction=Direction.SELL,
                            volume=close_volume,
                            price=0,
                        )
                    )
                if open_volume > 0:
                    cmds.append(
                        OrderCmd(
                            symbol=self.symbol,
                            offset=Offset.OPEN,
                            direction=Direction.SELL,
                            volume=open_volume,
                            price=0,
                        )
                    )

        if cmds and len(cmds) > 0:
            await self.send_order_cmds(cmds)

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

            # 保存到数据库
            self.save_positions()

        if cmd.finish_reason and "报单被拒" in cmd.finish_reason:
            if cmd.offset == Offset.OPEN:
                self.opening_paused = True
            elif cmd.offset == Offset.CLOSE:
                self.closing_paused = True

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
        self._save_signals_bg()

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

    def enable(self, status: bool = True) -> bool:
        """启用策略"""
        self.enabled = status
        logger.info(f"策略 [{self.strategy_id}] 启用" if status else "禁用")
        return True

    def calc_position_profit(self, symbol: str, last_price: float, multiple: int = 1) -> float:
        """
        计算指定合约的持仓盈亏（查询时使用，不保存到持仓对象）

        Args:
            symbol: 合约代码
            last_price: 最新价格
            multiple: 合约乘数，默认为1

        Returns:
            持仓盈亏金额
        """
        position = self._positions.get(symbol)
        if not position or last_price <= 0 or multiple <= 0:
            return 0.0

        # 计算多头持仓盈亏
        long_profit = 0.0
        if position.pos_long > 0 and (position.hold_price_long or 0) > 0:
            long_profit = (
                (last_price - (position.hold_price_long or 0)) * position.pos_long * multiple
            )

        # 计算空头持仓盈亏
        short_profit = 0.0
        if position.pos_short > 0 and (position.hold_price_short or 0) > 0:
            short_profit = (
                ((position.hold_price_short or 0) - last_price) * position.pos_short * multiple
            )

        return long_profit + short_profit

    # ==================== 事件回调（异步版本）====================
    async def on_tick(self, tick: TickData) -> None:
        """Tick行情回调（异步版本）"""
        pass

    async def on_bar(self, bar: BarData) -> None:
        """Bar行情回调（异步版本）"""
        pass

    async def on_order(self, order: OrderData) -> None:
        """订单状态回调（异步版本）"""
        pass

    async def on_trade(self, trade: TradeData) -> None:
        """成交回调（异步版本）"""
        pass

    # ==================== 交易接口 ====================
    async def send_order_cmds(self, cmds: list[OrderCmd]) -> None:
        """发送报单指令（支持多指令）"""
        if self.param is None:
            logger.error(f"策略 [{self.strategy_id}] 的参数未初始化")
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

    async def _cancel_pending_cmds(self) -> None:
        """取消所有进行中的指令"""
        if self.strategy_manager is None:
            return
        for cmd in list(self._pending_cmds):
            if not cmd.is_finished:
                await self.strategy_manager.cancel_order_cmd(self.strategy_id, cmd)
        self._pending_cmds.clear()

    def _has_pending_cmd(self) -> bool:
        """是否有进行中的指令"""
        return any(not cmd.is_finished for cmd in self._pending_cmds)

    def _has_pending_signal_cmd(self, signal_id: str) -> bool:
        """指定信号是否有进行中的指令（1:N重试的幂等保护）"""
        return any(cmd.signal_id == signal_id and not cmd.is_finished for cmd in self._pending_cmds)

    def _has_pending_open_cmd(self) -> bool:
        """是否有进行中的开仓指令"""
        return any(not cmd.is_finished and cmd.offset == Offset.OPEN for cmd in self._pending_cmds)

    def _has_pending_close_cmd(self) -> bool:
        """是否有进行中的平仓指令"""
        return any(not cmd.is_finished and cmd.offset == Offset.CLOSE for cmd in self._pending_cmds)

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

    def set_closing_paused(self, paused: bool) -> None:
        """
        设置平仓暂停状态

        Args:
            paused: True-暂停平仓, False-恢复平仓
        """
        self.closing_paused = paused
        status = "暂停" if paused else "恢复"
        logger.info(f"策略 [{self.strategy_id}] 平仓已{status}")
