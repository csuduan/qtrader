"""
策略管理器（支持异步 TradingEngine）
负责策略实例化、启动/停止管理、事件路由、参数加载
"""

from datetime import datetime, timedelta
from typing import Any, Optional

import pandas as pd

from qtrader.app_context import get_app_context
from qtrader.models.object import (
    BarData,
    OrderData,
    OrderStatus,
    PositionData,
    TickData,
    TradeData,
)
from qtrader.trader.order_cmd import OrderCmd
from qtrader.trader.strategy.base_strategy import BaseStrategy
from qtrader.trader.trading_engine import TradingEngine
from qtrader.utils.async_event_engine import AsyncEventEngine, EventTypes
from qtrader.utils.bar_generator import MultiSymbolBarGenerator
from qtrader.utils.config_loader import StrategyConfig, get_config_loader
from qtrader.utils.logger import get_logger
from qtrader.utils.params_loader import load_strategy_params

ctx = get_app_context()


logger = get_logger(__name__)


class StrategyManager:
    """策略管理器"""

    def __init__(
        self,
        strategies_config: dict[str, StrategyConfig],
        trading_engine: TradingEngine,
        account_id: str | None = None,
    ):
        self.strategies_configs: dict[str, StrategyConfig] = strategies_config or {}
        self.strategies: dict[str, BaseStrategy] = {}
        self.trading_engine: TradingEngine = trading_engine
        self.account_id: str | None = account_id
        self.subscribed_symbols: set[str] = set()
        # 订单ID -> 策略ID 的映射关系
        self.order_strategy_map: dict[str, str] = {}
        # cmd_id -> 策略ID 的映射关系
        self.event_engine: AsyncEventEngine | None = None

        # Bar生成器管理器 (symbol -> BarGenerator)
        self._bar_generators: dict[str, MultiSymbolBarGenerator] = {}
        # 策略bar订阅映射 (symbol -> {strategy_id -> [interval_str]})
        self._strategy_bar_subscriptions: dict[str, dict[str, list[str]]] = {}

    async def start(self) -> bool:
        """
        启动策略管理器

        Returns:
            bool: 初始化是否成功
        """
        try:
            self.event_engine = ctx.get_event_engine()
            # 加载并实例化策略
            await self._load_strategies()
            # 注册事件到 AsyncEventEngine
            self._register_events()
            logger.info("策略管理器初始化完成")
            return True

        except Exception:
            logger.exception("策略管理器初始化失败")
            return False

    async def _load_strategies(self) -> None:
        """从配置加载并实例化策略（优先从策略缓存恢复，无缓存按配置文件初始化）"""
        from qtrader.trader.strategy import get_strategy_class

        for name, config in self.strategies_configs.items():
            if not config.enabled:
                logger.info(f"策略 {name} 未启用，跳过")
                continue
            try:
                # 创建策略
                strategy_type = config.type
                strategy_class = get_strategy_class(strategy_type)
                if strategy_class is None:
                    logger.warning(f"未找到策略类: {strategy_type}")
                    continue
                strategy: BaseStrategy = strategy_class(name, config)
                strategy.strategy_manager = self
                strategy.trading_engine = self.trading_engine
                self.strategies[name] = strategy

                # 初始化策略（缓存恢复成功则不再重读配置文件，init内从缓存恢复信号）
                restored = strategy.restore_config()
                inited = await self.init_strategy(strategy, reload_params=not restored)
                strategy.restore_positions()
                # init失败（如参数缺失）不写缓存，避免空状态覆盖有效缓存
                if inited:
                    strategy.save_state()

                logger.info(f"添加策略: {name}")
            except Exception:
                logger.exception("创建策略 {} 失败", name)

    def flush_strategies(self) -> None:
        """强制刷新所有策略的缓存（进程退出前调用）"""
        for strategy in self.strategies.values():
            strategy.save_state()

    async def init_strategy(self, strategy: BaseStrategy, reload_params: bool = True) -> bool:
        """
        初始化策略（不写策略缓存，由调用方在持仓恢复后写入）

        Args:
            strategy: 策略实例
            reload_params: 是否从配置文件（yaml/CSV）重新加载参数

        Returns:
            bool: 策略init是否成功
        """
        if not strategy:
            return False
        if reload_params:
            load_strategy_params(strategy.config, strategy.strategy_id)
        inited = await strategy.init(self.trading_engine.trading_day)
        # 换月后合约可能已切换，确保新合约行情已订阅（init失败不订阅）
        if inited:
            self.ensure_symbol_subscription(strategy)
        return inited

    def ensure_symbol_subscription(self, strategy: BaseStrategy) -> None:
        """
        确保策略当前合约的行情已订阅

        无条件重订当前合约的 tick 和 K 线（网关统一入口幂等：未连接时落账、
        连接后整体重放），并更新策略的 bar 订阅记录（供回播使用）；
        随后退订不再被任何策略引用的旧合约K线（行情订阅不退订）。

        Args:
            strategy: 策略实例
        """
        symbol = strategy.symbol
        if not symbol:
            return
        interval = strategy.config.bar
        subscription = f"{symbol}-{interval}"
        old_subscriptions = list(strategy.bar_subscriptions)
        self.subscribe_symbol(symbol, interval)
        strategy.bar_subscriptions.clear()
        strategy.bar_subscriptions.append(subscription)
        if subscription not in old_subscriptions and old_subscriptions:
            logger.info(
                f"策略 [{strategy.strategy_id}] 合约切换: {old_subscriptions} -> {subscription}，已重新订阅行情"
            )
        self._prune_bar_subscriptions()

    def _prune_bar_subscriptions(self) -> None:
        """退订不再被任何策略引用的K线订阅（行情订阅不退订：旧合约平仓仍需对手价）"""
        if not self.trading_engine:
            return
        keep: set[str] = set()
        for s in self.strategies.values():
            keep.update(s.bar_subscriptions)
        self.trading_engine.prune_bar_subscriptions(keep)

    def _get_account_id(self) -> str | None:
        """获取当前账户ID"""
        if self.trading_engine and self.trading_engine.account:
            return self.trading_engine.account.account_id
        return None

    def get_strategy_position(self, strategy_id: str, symbol: str) -> Optional["PositionData"]:
        """
        获取策略的持仓信息

        Args:
            strategy_id: 策略ID
            symbol: 合约代码

        Returns:
            PositionData: 持仓对象，不存在返回None
        """
        strategy = self.strategies.get(strategy_id)
        if strategy:
            return strategy.get_position(symbol)
        return None

    def get_all_strategy_positions(self, strategy_id: str) -> dict[str, Any]:
        """
        获取策略的所有持仓

        Args:
            strategy_id: 策略ID

        Returns:
            dict: {symbol -> position_dict}
        """
        strategy = self.strategies.get(strategy_id)
        if not strategy:
            return {}
        positions = strategy.get_all_positions()
        return {symbol: pos.model_dump() for symbol, pos in positions.items()}

    def _register_events(self) -> None:
        """注册策略事件到 AsyncEventEngine"""
        if not self.event_engine:
            logger.warning("AsyncEventEngine 未设置，跳过事件注册")
            return

        # 注册事件
        self.event_engine.register(EventTypes.TICK_UPDATE, self._on_tick)
        self.event_engine.register(EventTypes.KLINE_UPDATE, self._on_bar)
        self.event_engine.register(EventTypes.ORDER_UPDATE, self._on_order)
        self.event_engine.register(EventTypes.TRADE_UPDATE, self._on_trade)

        logger.info("策略事件已注册到AsyncEventEngine")

    async def _on_tick(self, data: TickData) -> None:
        """处理tick事件"""
        tick: TickData = data
        for name, strategy in self.strategies.items():
            if strategy.enabled and strategy.symbol == tick.symbol:
                try:
                    # 检查是否有持仓
                    position = strategy.get_position(tick.symbol)
                    if position:
                        position.update_position(tick)
                    await strategy.on_tick(tick)
                except Exception:
                    logger.exception("策略 {} on_tick 失败", name)

    async def _on_bar(self, data: BarData) -> None:
        """处理bar事件"""
        bar: BarData = data
        for name, strategy in self.strategies.items():
            if strategy.enabled and strategy.symbol == bar.symbol:
                try:
                    await strategy.on_bar(bar)
                except Exception:
                    logger.exception("策略 {} on_bar 失败", name)

    async def _on_order(self, data: OrderData) -> None:
        """处理订单事件（按 order_strategy_map 分发，未映射订单不分发给策略）"""
        order: OrderData = data
        strategy_id = self.order_strategy_map.get(order.order_id)
        if not strategy_id:
            return
        strategy = self.strategies.get(strategy_id)
        if strategy and strategy.enabled:
            try:
                await strategy.on_order(order)
            except Exception:
                logger.exception("策略 {} on_order 失败", strategy_id)
        # 订单终态后清理映射，避免字典无界增长
        if order.status in (OrderStatus.FINISHED, OrderStatus.REJECTED):
            self.order_strategy_map.pop(order.order_id, None)

    async def _on_trade(self, data: TradeData) -> None:
        """处理成交事件（按 order_strategy_map 分发）"""
        trade: TradeData = data
        strategy_id = self.order_strategy_map.get(trade.order_id)
        if not strategy_id:
            return
        strategy = self.strategies.get(strategy_id)
        if strategy and strategy.enabled:
            try:
                await strategy.on_trade(trade)
            except Exception:
                logger.exception("策略 {} on_trade 失败", strategy_id)

    def enable_strategy(self, name: str) -> bool:
        """启用策略"""
        if name not in self.strategies:
            return False
        return self.strategies[name].enable()

    def disable_strategy(self, name: str) -> bool:
        """禁用策略"""
        if name not in self.strategies:
            return False
        return self.strategies[name].enable(False)

    def subscribe_symbol(self, symbol: str, interval: str) -> bool:
        """订阅合约行情（按需订阅）"""
        if not self.trading_engine:
            return False
        self.trading_engine.subscribe_symbol(symbol)
        if interval:
            self.trading_engine.subscribe_bars(symbol, interval)
        return True

    async def reset_strategies(self) -> None:
        """重置所有策略状态（重读配置文件刷新参数后写缓存，重启不回退）"""
        _ = self.trading_engine.trading_day
        self._refresh_yaml_params()
        for strategy in self.strategies.values():
            if await self.init_strategy(strategy):
                strategy.save_state()

    def _refresh_yaml_params(self) -> None:
        """重读账户yaml刷新参数快照与params_file（盘中手改yaml后重置即生效；失败保留旧快照）"""
        if not self.account_id:
            return
        try:
            account = get_config_loader()._load_account_config(self.account_id)
        except Exception:
            logger.exception("账户 [{}] 重读配置刷新参数快照失败，保留启动时快照", self.account_id)
            return
        for name, config in self.strategies_configs.items():
            fresh = account.strategies.get(name) if account.strategies else None
            if fresh is not None:
                config.yaml_params = dict(fresh.yaml_params)
                config.params_file = fresh.params_file

    def settle_positions(self) -> None:
        """结算所有持仓"""
        for strategy in self.strategies.values():
            positions = strategy.get_all_positions()
            for position in positions.values():
                if position.pos_long > 0:
                    position.hold_price_long = position.last_price or 0
                    position.pos_long_yd = position.pos_long
                    position.pos_long_td = 0
                if position.pos_short > 0:
                    position.hold_price_short = position.last_price or 0
                    position.pos_short_yd = position.pos_short
                    position.pos_short_td = 0

    # ==================== 交易接口 ====================

    async def send_order_cmd(self, strategy_id: str, order_cmd: OrderCmd) -> None:
        """
        发送订单指令 - 通过 TradingEngine

        Args:
            strategy_id: 策略ID
            order_cmd: 订单指令对象
        """
        try:
            self.trading_engine.insert_order_cmd(order_cmd)
            logger.info(f"策略 [{strategy_id}] 发送订单指令: {order_cmd}")
        except Exception:
            logger.exception("策略 [{}] 发送订单指令失败", strategy_id)

    async def cancel_order_cmd(self, strategy_id: str, order_cmd: OrderCmd) -> None:
        """
        取消订单指令 - 通过 TradingEngine

        Args:
            strategy_id: 策略ID
            order_cmd: 订单指令对象
        """
        try:
            await self.trading_engine.cancel_order_cmd(order_cmd.cmd_id)
            logger.info(f"策略 [{strategy_id}] 取消订单指令: {order_cmd}")
        except Exception as e:
            logger.error("策略 [{}] 取消订单指令失败: {!r}", strategy_id, e)

    def get_position(self, symbol: str) -> Optional["PositionData"]:
        """
        获取指定合约的持仓信息

        Args:
            symbol: 合约代码

        Returns:
            PositionData: 持仓数据，如果不存在则返回None
        """

        if self.trading_engine and self.trading_engine.positions:
            # 先直接用 symbol 查找
            pos = self.trading_engine.positions.get(symbol)
            if pos:
                return pos
            # 如果没找到，尝试遍历所有持仓（可能 symbol 格式不一致）
            for p in self.trading_engine.positions.values():
                if p.symbol == symbol:
                    return p
        return None

    async def cancel_order(self, strategy_id: str, order_id: str) -> bool:
        """
        撤单 - 通过 TradingEngine（异步版本）

        Args:
            strategy_id: 策略ID
            order_id: 订单ID

        Returns:
            是否成功
        """
        if not self.trading_engine:
            logger.warning("TradingEngine 未设置，无法执行撤单")
            return False

        # 验证订单是否属于该策略
        mapped_strategy_id = self.order_strategy_map.get(order_id)
        if mapped_strategy_id and mapped_strategy_id != strategy_id:
            logger.warning(
                f"订单 {order_id} 属于策略 {mapped_strategy_id}，策略 {strategy_id} 无法撤销"
            )
            return False

        try:
            success = self.trading_engine.cancel_order(order_id)
            if success:
                logger.info(f"策略 [{strategy_id}] 撤单成功: {order_id}")
            return success
        except Exception as e:
            logger.error("策略 [{}] 撤单失败: {!r}", strategy_id, e)
            return False

    async def replay_strategy(self, strategy: BaseStrategy) -> bool:
        """
        回播策略行情，重算信号台账（仅回播启用中的策略，停用的策略跳过且保持停用）
        流程：
        1. 暂停策略交易，暂停接收实时tick、bar推送
        2. 清除待重算的信号及其在途指令（日内策略清当日，隔夜策略清全部）
        3. 按交易日分段回放（日内策略仅当日，隔夜策略含上一交易日）：
           每段init重置日界状态，回放该日bar；回放期间报单被抑制
           （_replaying），重算的信号经孤儿持仓认领对齐既有仓位
        4. 回放结束刷盘缓存，恢复策略启用态；引擎仍处人工确认前的暂停态，
           补差不在此执行（报单必被拒），推迟到恢复交易后由tick驱动的
           execute_signals收敛

        Args:
            strategy: 要回播的策略

        Returns:
            bool: 回播是否成功（停用策略跳过，返回False）
        """
        from datetime import timedelta

        strategy_id = strategy.strategy_id
        # 获取当前交易日期
        trading_date = self.trading_engine.trading_day
        # 停用的策略不回播：回播靠enable(False)/enable()暂停与恢复，回播会把它重新启用
        if not strategy.enabled:
            logger.info(f"策略 [{strategy_id}] 已停用，跳过回播")
            return False
        logger.info(f"策略 [{strategy_id}] 开始回播{trading_date}日bar")

        try:
            # 1. 暂停策略（内部临时停用，不写入策略缓存）
            strategy.enable(False, persist=False)
            # 2. 清除待重算信号（含在途指令撤单），回播重算
            await strategy.clear_signals_for_replay()
            # 3. 按交易日分段回放
            days = await strategy.replay_trading_days(trading_date)
            strategy._replaying = True
            total_bars = 0
            for day in days:
                await strategy.init(day)
                if len(strategy.bar_subscriptions) == 0:
                    logger.error(f"策略 [{strategy_id}] 未配置bar订阅")
                    return False
                symbol, interval = strategy.bar_subscriptions[0].split("-")
                trading_bars = await self.load_hist_bars(
                    symbol, interval, day, day + timedelta(days=1)
                )
                for bar in trading_bars:
                    await strategy.on_bar(bar)
                # 段末落盘：下一段init从缓存读回已重建的信号台账
                strategy.save_state()
                total_bars += len(trading_bars)
            logger.info(
                f"策略 [{strategy_id}] K线回播完成,回放{len(days)}个交易日共{total_bars}根bar"
            )
            # 4. 不在回播收尾补差：引擎仍处人工确认前的暂停态，报单必被拒；
            # 恢复交易后由tick驱动的execute_signals按最终台账收敛补差
            return True

        except Exception:
            logger.exception("策略 [{}] 回播失败", strategy_id)
            return False

        finally:
            # 5. 恢复策略交易（回到回播前的启用态，与缓存一致，无需写缓存）
            strategy._replaying = False
            strategy.enable(persist=False)

    async def replay_all_strategies(self) -> dict[str, Any]:
        """
        回播所有有效策略行情

        对所有启用的策略执行回播操作，用于系统启动后或每日开盘后
        将历史K线数据回播给策略，使其能够建立技术指标等状态。
        回播期间暂停交易，结束后保持暂停（不自动resume）：
        由人工确认信号台账后手动恢复交易，恢复后由tick驱动的
        execute_signals按最终台账收敛补差

        Returns:
            dict: {"success": bool, "replayed_count": int, "message": str}
        """

        logger.info("开始回播所有有效策略")

        if not self.trading_engine or not self.trading_engine.gateway:
            logger.error("网关未连接，无法回播策略")
            return {"success": False, "message": "网关未连接", "replayed_count": 0}

        gateway = self.trading_engine.gateway
        if not hasattr(gateway, "_klines"):
            logger.info(f"网关无内存K线（{type(gateway).__name__}），回播使用数据库K线数据")

        # 1. 暂停交易
        self.trading_engine.pause()
        try:
            # 停用的策略不回播（replay_strategy内跳过），保持停用
            skipped_count = sum(1 for s in self.strategies.values() if not s.enabled)
            replayed_count = 0
            # 2. 对每个策略执行回播
            for strategy in self.strategies.values():
                ret = await self.replay_strategy(strategy)
                if ret:
                    replayed_count += 1
            logger.info(
                f"所有策略回播完成，成功回播 {replayed_count} 个策略，"
                f"跳过停用策略 {skipped_count} 个"
            )
            logger.warning(
                "回播结束，交易保持暂停：请人工确认信号台账后恢复交易，恢复后由tick驱动自动补差"
            )

            return {
                "success": True,
                "replayed_count": replayed_count,
                "skipped_count": skipped_count,
                "message": f"成功回播 {replayed_count} 个策略",
            }

        except Exception as e:
            logger.exception("回播所有策略失败")
            return {"success": False, "message": f"回播失败: {e}", "replayed_count": 0}

    async def get_hist_start(
        self, symbol: str, interval: str, trading_day: datetime, n_days: int = 5
    ) -> datetime:
        """
        查询历史K线最近n个交易日的加载起点（按trading_day列回数，节假日不占天数）

        历史表无数据或查询失败时回退为自然日估算。

        Args:
            symbol: 合约代码
            interval: K线周期
            trading_day: 当前交易日
            n_days: 往回数的交易日个数

        Returns:
            历史加载起始时间
        """
        from qtrader.trader.dao.bar_dao import BarDao

        try:
            start = await BarDao().query_hist_trading_day_start(
                symbol, interval, trading_day.date(), n_days
            )
            if start is not None:
                return start
            logger.warning(f"历史表无 {symbol} {interval} 的K线，按自然日估算加载起点")
        except Exception:
            logger.exception(f"查询历史K线交易日起点失败: {symbol} {interval}")
        return trading_day - timedelta(days=n_days)

    async def load_hist_bars(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[BarData]:
        """
        加载历史K线数据（异步，DB查询在线程池执行避免阻塞事件循环）

        数据来源（按优先级合并，时间去重）：
        1. bars_history 历史表（Manager盘后通过米筐统一更新）
        2. 网关内存K线（TQ含官方历史+当日；CTP仅启动后合成的当日bar）
        3. bars_today 当日表（各Trader盘中实时写入，兜底补缺）

        Args:
            symbol: 合约代码
            interval: K线周期
            start: 起始时间（含）
            end: 结束时间（含）

        Returns:
            按时间升序的BarData列表
        """
        from qtrader.trader.dao.bar_dao import BarDao

        bars: dict[datetime, BarData] = {}

        # 1. 历史表
        try:
            history_pos = await BarDao().query_history_bars(symbol, interval, start, end)
            for po in history_pos:
                bars[po.bar_time] = BarData(
                    symbol=symbol,
                    interval=interval,
                    datetime=po.bar_time,
                    open_price=float(po.open_price),
                    high_price=float(po.high_price),
                    low_price=float(po.low_price),
                    close_price=float(po.close_price),
                    volume=float(po.volume or 0),
                    type="history",
                    update_time=po.bar_time + timedelta(minutes=1),
                )
        except Exception:
            logger.exception("查询历史K线表失败: {} {}", symbol, interval)

        # 2. 网关内存K线（覆盖写入，内存数据最新）
        kline_df = self.trading_engine.get_kline(symbol, interval)
        if kline_df is not None:
            for _, row in kline_df.iterrows():
                bar_datetime = row["datetime"]
                # 统一转换为datetime，避免Timestamp与datetime混合导致去重失效
                if isinstance(bar_datetime, pd.Timestamp):
                    bar_datetime = bar_datetime.to_pydatetime()
                if start <= bar_datetime <= end:
                    bars[bar_datetime] = BarData(
                        symbol=symbol,
                        interval=interval,
                        datetime=bar_datetime,
                        open_price=float(row["open"]),
                        high_price=float(row["high"]),
                        low_price=float(row["low"]),
                        close_price=float(row["close"]),
                        volume=float(row["volume"]),
                        type="history",
                        update_time=bar_datetime + timedelta(minutes=1),
                    )

        # 3. 当日表兜底补缺（仅补内存和历史表都没有的时间点）
        try:
            today_pos = await BarDao().query_today_bars(symbol, interval, start, end)
            for today_po in today_pos:
                if today_po.bar_time not in bars:
                    bars[today_po.bar_time] = BarData(
                        symbol=symbol,
                        interval=interval,
                        datetime=today_po.bar_time,
                        open_price=float(today_po.open_price),
                        high_price=float(today_po.high_price),
                        low_price=float(today_po.low_price),
                        close_price=float(today_po.close_price),
                        volume=float(today_po.volume or 0),
                        type="history",
                        update_time=today_po.bar_time + timedelta(minutes=1),
                    )
        except Exception:
            logger.exception("查询当日K线表失败: {} {}", symbol, interval)

        if not bars:
            logger.warning(f"未找到 {symbol} {interval} 从 {start} 到 {end} 的K线数据")
            return []

        return [bars[t] for t in sorted(bars.keys())]
