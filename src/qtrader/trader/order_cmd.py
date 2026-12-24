"""
报单指令模块

提供拆单和执行策略，支持简单拆单和TWAP拆单。
OrderCmd 是纯状态机，无外部依赖。
"""

import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

from qtrader.models.object import (
    Direction,
    Exchange,
    Offset,
    OrderCmdFinishReason,
    OrderData,
    OrderRequest,
    OrderStatus,
    OrderType,
    PositionData,
    TradeData,
)
from qtrader.utils.trading_session import is_symbol_trading_time


class OrderCmdStatus(str):
    """报单指令状态"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    CANCELING = "CANCELING"  # 取消中（有挂单需要撤销）
    FINISHED = "FINISHED"


class SplitStrategyType(str):
    """拆单策略类型"""

    DYNAMIC = "DYNAMIC"  # 动态拆单策略


@dataclass
class SplitOrder:
    """拆单后的单个订单"""

    volume: int
    delay_seconds: float = 0.0
    offset: Offset | None = None  # 开平类型（平仓策略使用）


@dataclass
class ActiveOrderInfo:
    """活动订单信息"""

    order_id: str
    volume: int  # 委托数量
    submit_time: float  # 下单时间戳
    retry_count: int = 0  # 已重试次数


class BaseSplitStrategy(ABC):
    """拆单策略基类"""

    def __init__(self, cmd: "OrderCmd"):
        self.cmd = cmd
        self._left_retry_times = 0
        self._order_queue: list[SplitOrder] = []

    @abstractmethod
    def split(self, pos: PositionData) -> int:
        """拆单"""
        pass

    def get_next(self) -> SplitOrder | None:
        """获取下一个订单"""
        if not self._order_queue:
            return None
        return self._order_queue.pop(0)


class SimpleSplitStrategy(BaseSplitStrategy):
    """简单拆单策略"""

    def split(self, pos: PositionData | None) -> int:
        cmd = self.cmd
        total_volume = cmd.volume
        min_volume = cmd.min_volume  # 最小开仓手数

        if cmd.offset != Offset.OPEN:
            # 平仓
            total_td_volume = 0
            if pos and cmd.offset == Offset.CLOSE:
                # 检查持仓是否足够
                pos_volume = pos.pos_long if cmd.direction == Direction.SELL else pos.pos_short
                if pos_volume < cmd.volume:
                    raise ValueError(f"持仓不足，实际持仓：{pos_volume}手")
                if pos.exchange in [Exchange.SHFE, Exchange.GFEX, Exchange.INE]:
                    # 上期所(SHFE)、广期所(GFEX)、上能源(INE)不支持平昨
                    td_volume = (
                        pos.pos_long_td if cmd.direction == Direction.SELL else pos.pos_short_td
                    )
                    if td_volume is not None:
                        total_td_volume = min(cmd.volume, td_volume)
                        total_volume = total_volume - total_td_volume
            # 拆单处理
            while total_td_volume > 0:
                # 平今拆单
                volume = min(total_td_volume, cmd.volume_per_order)
                self._order_queue.append(
                    SplitOrder(volume=volume, offset=Offset.CLOSETODAY, delay_seconds=0)
                )
                total_td_volume -= volume

            while total_volume > 0:
                # 平昨拆单
                volume = min(total_volume, cmd.volume_per_order)
                self._order_queue.append(
                    SplitOrder(volume=volume, offset=cmd.offset, delay_seconds=0)
                )
                total_volume -= volume
        else:
            # 开仓
            max_volume = max(cmd.volume_per_order, min_volume)  # 确保最大单次手数不小于最小开仓手数
            # 检查总手数是否满足最小开仓手数要求（仅开仓时检查）
            if total_volume < min_volume:
                raise ValueError(f"开仓手数{total_volume}小于最小开仓手数{min_volume}，无法下单")

            # 计算开仓/平昨的拆单
            remaining_volume = total_volume
            while remaining_volume > 0:
                # 判断本次拆单的手数
                if remaining_volume <= max_volume:
                    # 剩余手数小于等于最大单次手数，直接全部报单
                    volume = remaining_volume
                else:
                    # 剩余手数大于最大单次手数，需要拆单
                    after_this = remaining_volume - max_volume
                    if after_this < min_volume:
                        # 如果拆单后剩余的手数小于最小开仓手数，则本次拆单手数为剩余手数
                        volume = remaining_volume
                    else:
                        volume = max_volume
                self._order_queue.append(
                    SplitOrder(volume=volume, offset=cmd.offset, delay_seconds=0)
                )
                remaining_volume -= volume

        logger.info(
            f"拆单完成，拆成{len(self._order_queue)}个订单，每个订单最大手数{cmd.volume_per_order}, "
            f"最小开仓手数{min_volume},拆单手数列表{[order.volume for order in self._order_queue]}"
        )
        return len(self._order_queue)


class OrderCmd:
    """
    报单指令状态机 - 无外部依赖，纯业务逻辑

    职责：
    - 维护状态机状态（PENDING → RUNNING → FINISHED）
    - 拆单逻辑（SimpleSplitStrategy, TWAPSplitStrategy）
    - 状态更新（tick, update）

    不负责：
    - 事件订阅（由 OrderCmdExecutor 负责）
    - 报单触发（由 OrderCmdExecutor 负责）
    - 生命周期管理（由 OrderCmdExecutor 负责）
    """

    def __init__(
        self,
        symbol: str,
        direction: Direction,
        offset: Offset,
        volume: int,
        price: float | None = None,
        # 订单类型：LIMIT时price即报单价；MARKET时price仅为预期价格（对价成交，用于计算滑点）
        order_type: OrderType | None = None,
        # 拆单手数(默认5手)
        max_volume_per_order: int = 5,
        # 报单间隔(默认1秒)
        order_interval: float = 1,
        # 控制参数(默认5分钟)
        total_timeout: int = 60 * 2,
        # 单次报单超时时间(默认10秒)
        order_timeout: int = 10,
        # 来源标识
        source: str = "",
        # 备注（报单意图，如"信号：平多头(锁仓)"——开平标志与语义解耦时标明本意）
        remark: str = "",
        # 关联信号ID（信号→指令一对多，回报按此路由更新信号状态）
        signal_id: str = "",
        # 滑点
        slip: int = 0,
        on_change: (Callable[[Any], None]) | None = None,
    ):
        self.cmd_id = uuid.uuid4().hex
        self.symbol = symbol
        self.direction = direction
        self.offset = offset
        self.price = price  # 预期价格：LIMIT时即报单价，MARKET时仅作成交基准（计算滑点）
        # 未指定时按price推断：有价即限价，无价即市价（兼容手动限价单）
        self.order_type = order_type or (OrderType.LIMIT if price else OrderType.MARKET)
        self.volume_per_order = max_volume_per_order  # 最大单次手数
        self.order_interval = order_interval  # 报单间隔
        self.order_timeout = order_timeout  # 单次报单超时
        self.cmd_timeout = total_timeout  # 总超时时间
        self.source = source  # 来源标识，格式："策略-{strategy_id}" 或 "换仓-{strategy_id}"
        self.remark = remark  # 备注（报单意图）
        self.signal_id = signal_id  # 关联信号ID
        self.on_change = on_change  # 状态变化回调
        self.volume = volume  # 目标手数
        self.slip = slip  # 滑点
        self.min_volume = 1  # 最小开仓手数，默认1，拆单时会根据合约配置设置

        # 状态
        self.status = OrderCmdStatus.PENDING
        self.finish_reason: str | None = None
        self.filled_volume = 0  # 已成交
        self.filled_price = 0.0  # 已成交均价

        # 时间记录
        self.created_at = datetime.now()
        self.started_at: datetime | None = None
        self.finished_at: datetime | None = None

        # 所有订单id
        self.all_order_ids: list[str] = []
        # 单一活动订单（替代原来的 _pending_orders 字典）
        self._pending_order: OrderData | None = None
        self._active_order_info: ActiveOrderInfo | None = None
        self._pending_retry_volume: int = 0  # 待重试的手数
        self._left_retry_times = 0  # 剩余重试次数
        self._last_cancel_time: datetime | None = None  # 上次发出撤单请求时间
        self._session_pause_started: datetime | None = None  # 非交易时段空跑起始时刻
        self._engine_pause_started: datetime | None = None  # 引擎暂停空跑起始时刻
        # 拆单策略
        self._strategy: BaseSplitStrategy | None = None

        # 用于控制报单间隔
        self._last_order_time: datetime | None = None
        # 当前拆单
        self._cur_split_order: SplitOrder | None = None

    def split(self, pos: PositionData | None) -> None:
        """拆单"""
        self._strategy = SimpleSplitStrategy(self)
        count = self._strategy.split(pos)
        self._left_retry_times = max(2 * count + 1, 5)

    def _load_next_split_order(self) -> SplitOrder | None:
        """加载下一个拆单"""
        if self._strategy is None:
            return None
        # 当前拆单还没有结束
        if self._cur_split_order and self._cur_split_order.volume > 0:
            return self._cur_split_order

        # 获取新的拆单
        self._cur_split_order = self._strategy.get_next()
        return self._cur_split_order

    def freeze_if_paused(self, paused: bool, now: datetime) -> bool:
        """
        引擎暂停（人工暂停/回播）时冻结指令：空跑挂起不报单不撤单，
        恢复后把暂停时长从计时窗口剔除（总超时/报单间隔/撤单节流冻结）

        Args:
            paused: 交易引擎是否处于暂停状态
            now: 当前时刻

        Returns:
            是否处于冻结态（True=本轮应跳过trig）
        """
        if paused:
            if self._engine_pause_started is None:
                self._engine_pause_started = now
                logger.info(f"引擎暂停，指令空跑等待: {self.cmd_id} {self.symbol}")
            return True
        if self._engine_pause_started is not None:
            delta = now - self._engine_pause_started
            if self.started_at is not None:
                self.started_at += delta
            if self._last_order_time is not None:
                self._last_order_time += delta
            if self._last_cancel_time is not None:
                self._last_cancel_time += delta
            self._engine_pause_started = None
            logger.info(f"引擎恢复，指令继续执行: {self.cmd_id} {self.symbol}")
        return False

    def trig(self) -> (OrderRequest | OrderData) | None:
        """
        触发

        Args:
            position: 当前持仓信息（用于平仓指令动态调整）

        Returns:
            待提交的订单请求，如果无需下单则返回 None
        """
        now = datetime.now()

        if self.is_finished:
            return None

        # 1. 取消中处理（置于非交易时段空跑之前）：
        # "无挂单→FINISHED"是纯本地状态推进，不受非交易时段限制
        # （收盘后挂单被交易所撤掉时指令应立即结束，而非挂到次日开盘）；
        # 撤单请求仍受空跑限制（非交易时段发了必被交易所拒）
        if self.status == OrderCmdStatus.CANCELING:
            if not self._pending_order or not self._pending_order.is_active():
                self.status = OrderCmdStatus.FINISHED
                self._notify_change()
                return None
            if (
                is_symbol_trading_time(self.symbol, now)
                and self._pending_order.can_cancel()
                and self._cancel_ready(now)
            ):
                return self._pending_order
            return None

        # 0. 盘中非交易时段（小节休息/午休/闭市）：空跑挂起
        # 不报单不撤单（发了必被交易所拒），不消耗报单次数；
        # 时段恢复后把休息时长从计时窗口剔除（总超时/报单间隔/撤单节流冻结），
        # 继续执行剩余拆单
        if not is_symbol_trading_time(self.symbol, now):
            if self._session_pause_started is None:
                self._session_pause_started = now
                logger.info(f"盘中非交易时段，指令空跑等待: {self.cmd_id} {self.symbol}")
            return None
        if self._session_pause_started is not None:
            paused = now - self._session_pause_started
            if self.started_at is not None:
                self.started_at += paused
            if self._last_order_time is not None:
                self._last_order_time += paused
            if self._last_cancel_time is not None:
                self._last_cancel_time += paused
            self._session_pause_started = None

        # 2. 运行中处理
        # 检查总超时
        if self.started_at is not None:
            elapsed = now - self.started_at
            if elapsed.total_seconds() >= self.cmd_timeout:
                self._cancel(OrderCmdFinishReason.TIMEOUT)

        # 检查是否完成
        if self.filled_volume >= self.volume:
            self._cancel(OrderCmdFinishReason.ALL_COMPLETED)

        # 检查当前报单是否超时
        if self._pending_order and self._pending_order.can_cancel():
            insert_time = self._pending_order.insert_time
            if insert_time is not None:
                elapsed = now - insert_time
                # 当前报单已超时且剩余次数>0,撤单（节流：被拒后间隔重试）
                if (
                    elapsed.total_seconds() >= self.order_timeout
                    and self._left_retry_times > 0
                    and self._cancel_ready(now)
                ):
                    return self._pending_order

        # 重试处理
        if self._left_retry_times > 0:
            # 处理下一个拆单
            split_order = self._load_next_split_order()
            if split_order and not self._pending_order:
                # 控制拆单报单时间
                if (
                    self._last_order_time is None
                    or (now - self._last_order_time).total_seconds() >= self.order_interval
                ):
                    self._last_order_time = now
                    self._left_retry_times -= 1
                    return self._create_order_request(split_order)
                return None
        return None

    def update(self, event_type: str, data: Any) -> None:
        """
        事件驱动更新

        Args:
            event_type: ORDER_UPDATE 或 TRADE_UPDATE
            data: OrderData 或 TradeData
        """
        if event_type == "ORDER_UPDATE":
            self._handle_order_update(data)
        elif event_type == "TRADE_UPDATE":
            self._handle_trade_update(data)

    def close(self, reason: str = "指令已取消") -> None:
        """关闭指令（取消）"""
        if self.status in [OrderCmdStatus.FINISHED, OrderCmdStatus.CANCELING]:
            return
        self._cancel(reason)

    def get_pending_order(self) -> OrderData | None:
        """获取当前挂单"""
        return (
            self._pending_order if self._pending_order and self._pending_order.is_active() else None
        )

    def add_order(self, order: OrderData) -> None:
        """
        添加订单
        Args:
            order: 订单数据
        """
        self.all_order_ids.append(order.order_id)
        self._pending_order = order

    def _create_order_request(self, split_order: SplitOrder) -> OrderRequest | None:
        """创建拆单订单请求"""
        volume = split_order.volume
        # 使用 SplitOrder 中的 offset（如果有），否则使用命令的 offset
        req = OrderRequest(
            symbol=self.symbol,
            direction=self.direction,
            offset=split_order.offset or self.offset,
            volume=volume,
            # 市价指令不带价，由网关按对手价报单
            price=self.price if self.order_type == OrderType.LIMIT else None,
            slip=self.slip,
        )
        return req

    def _handle_order_update(self, order: OrderData) -> None:
        """处理订单更新"""
        if not self._pending_order or order.order_id != self._pending_order.order_id:
            return

        if order.status not in [OrderStatus.FINISHED, OrderStatus.REJECTED]:
            # 撤单请求被拒/未生效（如非交易时段）：订单仍为活跃挂单。
            # canceled 标志由 executor 在撤单受理时标记在本地挂单对象上，
            # 事件回报是网关构造的新对象（canceled 恒为 False），
            # 必须恢复本地挂单的可撤标志，否则状态机按节流间隔重试撤单而非永久卡死
            if self._pending_order.canceled:
                logger.warning(f"撤单未生效，恢复重试: {order.order_id} {order.status_msg}")
                self._pending_order.canceled = False
                self._last_cancel_time = datetime.now()
            return

        # 订单完成后清理
        self._pending_order = None
        traded = order.traded if order.traded is not None else 0
        if traded > 0:
            # 更新报单指令
            traded_price = float(order.traded_price or order.price or 0)
            total_cost = self.filled_volume * self.filled_price + traded * traded_price
            self.filled_volume += traded
            if self.filled_volume > 0:
                self.filled_price = total_cost / self.filled_volume
            logger.info(
                f"报单指令-更新成交: 均价={self.filled_price:.2f}, 累计成交: {self.filled_volume}"
            )
            # 更新拆单手数
            if self._cur_split_order is not None:
                self._cur_split_order.volume -= traded

        if order.status == OrderStatus.REJECTED:
            self._left_retry_times = 0
            self._cancel(f"报单被拒：{order.status_msg}")

        self._notify_change()

    def _handle_trade_update(self, trade: TradeData) -> None:
        """处理成交更新（成交统计已由订单更新处理）"""
        # 成交统计已在 _handle_order_update 中通过 traded 和 traded_price 完成
        # 这里只做完成检查
        pass

    def _cancel(self, reason: OrderCmdFinishReason | str) -> None:
        """结束指令（reason 使用 OrderCmdFinishReason 枚举值，便于下游按原因判断）"""
        if self.status == OrderCmdStatus.FINISHED or self.status == OrderCmdStatus.CANCELING:
            # 指令已完成或者取消中
            return

        if isinstance(reason, OrderCmdFinishReason):
            reason = reason.value

        if reason != OrderCmdFinishReason.ALL_COMPLETED.value:
            logger.error(f"报单指令取消：{self.cmd_id} {reason}")

        # 检查是否有未完成的挂单
        if self._pending_order and self._pending_order.is_active():
            # 有挂单需要撤销，进入取消中状态
            self.status = OrderCmdStatus.CANCELING
        else:
            # 无挂单，直接完成
            self.status = OrderCmdStatus.FINISHED
            self.finished_at = datetime.now()

        self.finish_reason = reason
        self._left_retry_times = 0
        self._notify_change()

    # 撤单重试最小间隔（秒）：撤单被拒后订单仍活跃，避免每轮主循环重发撤单
    CANCEL_RETRY_INTERVAL = 3.0

    def _cancel_ready(self, now: datetime) -> bool:
        """撤单节流判断，通过时记录本次撤单时间"""
        if (
            self._last_cancel_time is None
            or (now - self._last_cancel_time).total_seconds() >= self.CANCEL_RETRY_INTERVAL
        ):
            self._last_cancel_time = now
            return True
        return False

    def _notify_change(self) -> None:
        """通知指令状态变更"""
        logger.info(
            f"指令结束: 原因={self.finish_reason} 目标={self.volume} 成交={self.filled_volume} 均价={self.filled_price:.2f},  状态={self.status},已报单次数={len(self.all_order_ids)}"
        )
        if self.on_change:
            self.on_change(self)

    @property
    def remaining_volume(self) -> int:
        """剩余手数"""
        return self.volume - self.filled_volume

    @property
    def is_active(self) -> bool:
        """是否活跃（CANCELING状态也视为活跃，因为有挂单需要撤销）"""
        return self.status not in [OrderCmdStatus.FINISHED]

    @property
    def is_finished(self) -> bool:
        """是否完成(状态完成且没有挂单)"""
        return self.status == OrderCmdStatus.FINISHED

    @property
    def slippage(self) -> float | None:
        """滑点（价格单位，不利为正）：买=成交均价-预期价，卖=预期价-成交均价；无成交或无预期价时为None"""
        if self.filled_volume <= 0 or not self.price:
            return None
        diff = self.filled_price - self.price
        return round(diff if self.direction == Direction.BUY else -diff, 4)

    def to_dict(self) -> dict[str, Any]:
        """转换为字典"""
        # 计算进行中手数（当前挂单中尚未成交的手数）
        pending_volume = 0
        if self._pending_order and self._pending_order.is_active():
            pending_volume = self._pending_order.volume_left

        return {
            "cmd_id": self.cmd_id,
            "status": (
                self.status.value
                if isinstance(self.status, (OrderStatus, Direction, Offset))
                else self.status
            ),
            "finish_reason": self.finish_reason if self.finish_reason else None,
            "symbol": self.symbol,
            "direction": (
                self.direction.value
                if isinstance(self.direction, (Direction, Offset))
                else self.direction
            ),
            "offset": (
                self.offset.value if isinstance(self.offset, (Direction, Offset)) else self.offset
            ),
            "volume": self.volume,
            "order_type": self.order_type.value,
            "price": self.price,
            "filled_volume": self.filled_volume,
            "filled_price": round(self.filled_price, 2),
            "remaining_volume": self.remaining_volume,
            "pending_volume": pending_volume,
            "is_active": self.is_active,
            "source": self.source,
            "remark": self.remark,
            "signal_id": self.signal_id,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "total_orders": len(self.all_order_ids),
            "order_ids": list(self.all_order_ids),
            "slippage": self.slippage,
            "max_volume_per_order": self.volume_per_order,
            "order_interval": self.order_interval,
            "order_timeout": self.order_timeout,
            "cmd_timeout": self.cmd_timeout,
            "slip": self.slip,
        }
