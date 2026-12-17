"""
StrategyManager 单元测试

覆盖当前 API 的核心行为：事件注册与分发（tick/bar/order/trade）、
策略启停、订阅、结算、下单映射（order_strategy_map）、撤单校验、
策略持仓查询与保存、CSV 参数加载、回播（停用策略跳过）。不加载真实策略类与数据库。
"""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from qtrader.models.object import (
    BarData,
    Direction,
    Offset,
    OrderData,
    OrderStatus,
    PositionData,
    TickData,
    TradeData,
)
from qtrader.trader.order_cmd import OrderCmd
from qtrader.trader.strategy_manager import StrategyManager
from qtrader.utils.async_event_engine import EventTypes
from qtrader.utils.config_loader import StrategyConfig
from qtrader.utils.params_loader import load_csv_file, load_strategy_params


def make_config(symbol: str = "SHFE.rb2505", **overrides) -> StrategyConfig:
    config = StrategyConfig(enabled=True, type="rsi_strategy", bar="M1", params={"symbol": symbol})
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def make_strategy(
    strategy_id: str = "rsi_001", symbol: str = "SHFE.rb2505", enabled: bool = True
) -> MagicMock:
    s = MagicMock()
    s.strategy_id = strategy_id
    s.symbol = symbol
    s.enabled = enabled
    s.enable = Mock(return_value=True)
    s.on_tick = AsyncMock()
    s.on_bar = AsyncMock()
    s.on_order = AsyncMock()
    s.on_trade = AsyncMock()
    s.get_position.return_value = None
    s.get_all_positions.return_value = {}
    s.bar_subscriptions = [f"{symbol}-M1"]
    return s


def make_order(order_id: str, status: OrderStatus = OrderStatus.PENDING) -> OrderData:
    return OrderData(
        symbol="SHFE.rb2505",
        account_id="test_account_001",
        order_id=order_id,
        direction="BUY",
        offset="OPEN",
        volume=1,
        price=3500.0,
        status=status,
    )


def make_trade(trade_id: str) -> TradeData:
    return TradeData(
        symbol="SHFE.rb2505",
        account_id="test_account_001",
        order_id="order_001",
        trade_id=trade_id,
        direction="BUY",
        offset="OPEN",
        volume=1,
        price=3500.0,
    )


@pytest.fixture
def engine() -> MagicMock:
    e = MagicMock()
    e.account_id = "test_account_001"
    e.trading_day = "2026-09-03"
    order = Mock()
    order.order_id = "order_100"
    e.insert_order = Mock(return_value=order)
    e.cancel_order = Mock(return_value=True)
    e.get_kline.return_value = None
    return e


@pytest.fixture
def manager(engine) -> StrategyManager:
    return StrategyManager({}, engine)


@pytest.mark.unit
class TestInit:
    """初始化"""

    def test_init_state(self, manager):
        assert manager.strategies_configs == {}
        assert manager.strategies == {}
        assert manager.order_strategy_map == {}
        assert manager.subscribed_symbols == set()
        assert manager.trading_engine is not None

    def test_register_events(self, manager):
        event_engine = MagicMock()
        manager.event_engine = event_engine
        manager._register_events()

        registered = {call.args[0] for call in event_engine.register.call_args_list}
        assert registered == {
            EventTypes.TICK_UPDATE,
            EventTypes.KLINE_UPDATE,
            EventTypes.ORDER_UPDATE,
            EventTypes.TRADE_UPDATE,
        }

    def test_register_events_no_engine_skipped(self, manager):
        manager.event_engine = None
        manager._register_events()  # 仅告警，不抛错


@pytest.mark.unit
class TestEventDispatch:
    """事件分发"""

    @pytest.mark.asyncio
    async def test_on_tick_dispatches_to_matching_strategy(self, manager):
        strategy = make_strategy()
        other = make_strategy("rsi_002", symbol="SHFE.hc2505")
        manager.strategies = {"rsi_001": strategy, "rsi_002": other}
        tick = TickData.model_construct(symbol="SHFE.rb2505", last_price=3500.0)

        await manager._on_tick(tick)

        strategy.on_tick.assert_awaited_once_with(tick)
        other.on_tick.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_on_tick_disabled_strategy_skipped(self, manager):
        strategy = make_strategy(enabled=False)
        manager.strategies = {"rsi_001": strategy}
        tick = TickData.model_construct(symbol="SHFE.rb2505", last_price=3500.0)

        await manager._on_tick(tick)

        strategy.on_tick.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_on_tick_updates_existing_position(self, manager):
        strategy = make_strategy()
        position = MagicMock()
        strategy.get_position.return_value = position
        manager.strategies = {"rsi_001": strategy}
        tick = TickData.model_construct(symbol="SHFE.rb2505", last_price=3500.0)

        await manager._on_tick(tick)

        position.update_position.assert_called_once_with(tick)

    @pytest.mark.asyncio
    async def test_on_tick_swallows_strategy_errors(self, manager):
        strategy = make_strategy()
        strategy.on_tick.side_effect = RuntimeError("boom")
        manager.strategies = {"rsi_001": strategy}
        tick = TickData.model_construct(symbol="SHFE.rb2505", last_price=3500.0)

        await manager._on_tick(tick)  # 不应抛出

    @pytest.mark.asyncio
    async def test_on_bar_dispatches_by_symbol(self, manager):
        strategy = make_strategy()
        manager.strategies = {"rsi_001": strategy}
        bar = BarData.model_construct(symbol="SHFE.rb2505", interval="M1")

        await manager._on_bar(bar)

        strategy.on_bar.assert_awaited_once_with(bar)

    @pytest.mark.asyncio
    async def test_on_order_routed_by_map(self, manager):
        strategy = make_strategy()
        manager.strategies = {"rsi_001": strategy}
        manager.order_strategy_map["order_001"] = "rsi_001"

        await manager._on_order(make_order("order_001"))

        strategy.on_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_on_order_unmapped_skipped(self, manager):
        strategy = make_strategy()
        manager.strategies = {"rsi_001": strategy}

        await manager._on_order(make_order("order_unknown"))

        strategy.on_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_on_order_terminal_status_cleans_map(self, manager):
        strategy = make_strategy()
        manager.strategies = {"rsi_001": strategy}
        manager.order_strategy_map["order_001"] = "rsi_001"
        manager.order_strategy_map["order_002"] = "rsi_001"

        await manager._on_order(make_order("order_001", OrderStatus.FINISHED))
        await manager._on_order(make_order("order_002", OrderStatus.PENDING))

        assert "order_001" not in manager.order_strategy_map
        assert "order_002" in manager.order_strategy_map

    @pytest.mark.asyncio
    async def test_on_trade_routed_by_map(self, manager):
        strategy = make_strategy()
        manager.strategies = {"rsi_001": strategy}
        manager.order_strategy_map["order_001"] = "rsi_001"

        await manager._on_trade(make_trade("trade_001"))

        strategy.on_trade.assert_awaited_once()


@pytest.mark.unit
class TestStrategyControl:
    """策略启停与订阅"""

    def test_enable_disable_strategy(self, manager):
        strategy = make_strategy()
        manager.strategies = {"rsi_001": strategy}

        assert manager.enable_strategy("rsi_001") is True
        strategy.enable.assert_called_once_with()

        assert manager.disable_strategy("rsi_001") is True
        strategy.enable.assert_called_with(False)

    def test_enable_unknown_strategy(self, manager):
        assert manager.enable_strategy("nope") is False
        assert manager.disable_strategy("nope") is False

    def test_subscribe_symbol_with_interval(self, manager, engine):
        assert manager.subscribe_symbol("SHFE.rb2505", "M1") is True
        engine.subscribe_symbol.assert_called_once_with("SHFE.rb2505")
        engine.subscribe_bars.assert_called_once_with("SHFE.rb2505", "M1")

    def test_subscribe_symbol_without_interval(self, manager, engine):
        manager.subscribe_symbol("SHFE.rb2505", "")
        engine.subscribe_symbol.assert_called_once()
        engine.subscribe_bars.assert_not_called()

    def test_subscribe_symbol_no_engine(self, engine):
        manager = StrategyManager({}, None)
        assert manager.subscribe_symbol("SHFE.rb2505", "M1") is False


@pytest.mark.unit
class TestTrading:
    """交易接口与订单映射"""

    @pytest.mark.asyncio
    async def test_cancel_order_success(self, manager, engine):
        manager.order_strategy_map["order_100"] = "rsi_001"
        assert await manager.cancel_order("rsi_001", "order_100") is True

    @pytest.mark.asyncio
    async def test_cancel_order_wrong_strategy(self, manager, engine):
        manager.order_strategy_map["order_100"] = "rsi_002"
        assert await manager.cancel_order("rsi_001", "order_100") is False
        engine.cancel_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_order_exception(self, manager, engine):
        engine.cancel_order.side_effect = RuntimeError("boom")
        assert await manager.cancel_order("rsi_001", "order_x") is False

    @pytest.mark.asyncio
    async def test_send_order_cmd(self, manager, engine):
        cmd = OrderCmd(symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=1)
        await manager.send_order_cmd("rsi_001", cmd)
        engine.insert_order_cmd.assert_called_once_with(cmd)

    @pytest.mark.asyncio
    async def test_send_order_cmd_swallows_errors(self, manager, engine):
        engine.insert_order_cmd.side_effect = RuntimeError("boom")
        cmd = OrderCmd(symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=1)
        await manager.send_order_cmd("rsi_001", cmd)  # 不应抛出

    @pytest.mark.asyncio
    async def test_cancel_order_cmd(self, manager, engine):
        engine.cancel_order_cmd = AsyncMock()
        cmd = OrderCmd(symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=1)
        await manager.cancel_order_cmd("rsi_001", cmd)
        engine.cancel_order_cmd.assert_awaited_once_with(cmd.cmd_id)


@pytest.mark.unit
class TestSettlePositions:
    """持仓结算"""

    def test_settle_long_position(self, manager):
        strategy = make_strategy()
        pos = PositionData(
            symbol="SHFE.rb2505",
            exchange="SHFE",
            pos_long_td=3,
            pos_long_yd=2,
            hold_price_long=3500.0,
        )
        pos.last_price = 3600.0
        strategy.get_all_positions.return_value = {"SHFE.rb2505": pos}
        manager.strategies = {"rsi_001": strategy}

        manager.settle_positions()

        assert pos.pos_long_yd == 5  # 今仓转为昨仓
        assert pos.pos_long_td == 0
        assert pos.hold_price_long == 3600.0  # 以最新价重置成本

    def test_settle_short_position(self, manager):
        strategy = make_strategy()
        pos = PositionData(
            symbol="SHFE.rb2505",
            exchange="SHFE",
            pos_short_td=2,
            hold_price_short=3500.0,
        )
        pos.last_price = 3450.0
        strategy.get_all_positions.return_value = {"SHFE.rb2505": pos}
        manager.strategies = {"rsi_001": strategy}

        manager.settle_positions()

        assert pos.pos_short_yd == 2
        assert pos.pos_short_td == 0
        assert pos.hold_price_short == 3450.0


@pytest.mark.unit
class TestStrategyPositions:
    """策略持仓查询与保存"""

    def test_get_strategy_position(self, manager):
        strategy = make_strategy()
        expected = PositionData(symbol="SHFE.rb2505", exchange="SHFE", pos_long_td=1)
        strategy.get_position.return_value = expected
        manager.strategies = {"rsi_001": strategy}

        assert manager.get_strategy_position("rsi_001", "SHFE.rb2505") is expected
        strategy.get_position.assert_called_once_with("SHFE.rb2505")

    def test_get_strategy_position_unknown(self, manager):
        assert manager.get_strategy_position("nope", "SHFE.rb2505") is None

    def test_get_all_strategy_positions(self, manager):
        strategy = make_strategy()
        pos = PositionData(symbol="SHFE.rb2505", exchange="SHFE", pos_long_td=1)
        strategy.get_all_positions.return_value = {"SHFE.rb2505": pos}
        manager.strategies = {"rsi_001": strategy}

        result = manager.get_all_strategy_positions("rsi_001")

        assert result["SHFE.rb2505"]["symbol"] == "SHFE.rb2505"

    def test_get_all_strategy_positions_unknown(self, manager):
        assert manager.get_all_strategy_positions("nope") == {}

    def test_get_position_from_engine(self, manager, engine):
        pos = PositionData(symbol="SHFE.rb2505", exchange="SHFE", pos_long_td=1)
        engine.positions = {"SHFE.rb2505": pos}

        assert manager.get_position("SHFE.rb2505") is pos

    def test_get_position_none_when_empty(self, manager, engine):
        engine.positions = {}
        assert manager.get_position("SHFE.rb2505") is None


@pytest.mark.unit
class TestParamLoading:
    """CSV 参数加载"""

    def test_load_csv_file(self, tmp_path):
        csv_path = tmp_path / "params.csv"
        csv_path.write_text(
            "strategy_id,k1,k2\nrsi_001,10,20\nrsi_002,30,\n,99,99\n",
            encoding="utf-8",
        )

        with patch("qtrader.utils.params_loader._csv_cache", {}):
            result = load_csv_file(str(csv_path))

        assert result["rsi_001"]["k1"] == "10"
        assert "rsi_002" in result
        assert len(result) == 2  # 空 strategy_id 行被忽略

    def test_load_csv_file_missing(self):
        with patch("qtrader.utils.params_loader._csv_cache", {}):
            assert load_csv_file("/nonexistent/x.csv") == {}

    def test_load_strategy_params_merges_csv(self, tmp_path):
        """无快照时以当前params为底，CSV覆盖同名键"""
        config = make_config()
        config.params_file = "params_20260903.csv"
        app_config = MagicMock()
        app_config.paths.params = str(tmp_path)
        (tmp_path / "params_20260903.csv").write_text(
            "strategy_id,rsi_period\nrsi_001,14\n", encoding="utf-8"
        )

        with (
            patch("qtrader.utils.params_loader._csv_cache", {}),
            patch("qtrader.utils.params_loader.get_config_loader") as mock_loader,
        ):
            mock_loader.return_value._load_app_config.return_value = app_config
            params = load_strategy_params(config, "rsi_001")

        assert params["rsi_period"] == "14"
        assert config.params["rsi_period"] == "14"
        assert params["symbol"] == "SHFE.rb2505"

    def test_load_strategy_params_no_file(self):
        """无params_file且无快照：保留当前params"""
        config = make_config()
        config.params_file = None
        assert load_strategy_params(config, "rsi_001") == {"symbol": "SHFE.rb2505"}
        assert config.params == {"symbol": "SHFE.rb2505"}

    def test_load_strategy_params_no_row(self, tmp_path):
        """CSV无对应行：保留yaml params快照（清除缓存污染值）"""
        config = make_config()
        config.params_file = "params.csv"
        config.yaml_params = {"symbol": "IM999", "volume": 1}
        config.params = {"symbol": "IM2612"}  # 模拟缓存恢复污染
        app_config = MagicMock()
        app_config.paths.params = str(tmp_path)
        (tmp_path / "params.csv").write_text("strategy_id,rsi_period\nother,14\n", encoding="utf-8")

        with (
            patch("qtrader.utils.params_loader._csv_cache", {}),
            patch("qtrader.utils.params_loader.get_config_loader") as mock_loader,
        ):
            mock_loader.return_value._load_app_config.return_value = app_config
            params = load_strategy_params(config, "rsi_001")

        assert params == {"symbol": "IM999", "volume": 1}
        assert config.params == params

    def test_load_strategy_params_csv_overrides_yaml_params(self, tmp_path):
        """有快照时CSV覆盖快照同名键，快照其余键保留"""
        config = make_config()
        config.params_file = "params.csv"
        config.yaml_params = {"symbol": "IM999", "volume": 1}
        config.params = {"symbol": "IM2612"}  # 模拟缓存恢复污染
        app_config = MagicMock()
        app_config.paths.params = str(tmp_path)
        (tmp_path / "params.csv").write_text(
            "strategy_id,symbol\nrsi_001,IC999\n", encoding="utf-8"
        )

        with (
            patch("qtrader.utils.params_loader._csv_cache", {}),
            patch("qtrader.utils.params_loader.get_config_loader") as mock_loader,
        ):
            mock_loader.return_value._load_app_config.return_value = app_config
            params = load_strategy_params(config, "rsi_001")

        # strategy_id列为CSV行自带字段，随行进入params（原有行为）
        assert params == {"symbol": "IC999", "volume": 1, "strategy_id": "rsi_001"}


# ==================== Test Ensure Symbol Subscription ====================


class TestEnsureSymbolSubscription:
    """测试 ensure_symbol_subscription 换月重订阅"""

    def _make_strategy(self, symbol="SHFE.rb2510", bar="M1", subs=None):
        strategy = make_strategy(symbol=symbol)
        strategy.config.bar = bar
        strategy.bar_subscriptions = subs if subs is not None else []
        return strategy

    def test_subscribe_new_symbol(self, manager, engine):
        """首次订阅：订阅 tick 和 K 线并记录 bar 订阅"""
        strategy = self._make_strategy()

        manager.ensure_symbol_subscription(strategy)

        engine.subscribe_symbol.assert_called_once_with("SHFE.rb2510")
        engine.subscribe_bars.assert_called_once_with("SHFE.rb2510", "M1")
        assert strategy.bar_subscriptions == ["SHFE.rb2510-M1"]

    def test_resubscribe_even_when_already_subscribed(self, manager, engine):
        """无条件重订（幂等由网关统一入口保证，避免重连后订阅丢失）"""
        strategy = self._make_strategy(subs=["SHFE.rb2510-M1"])

        manager.ensure_symbol_subscription(strategy)

        engine.subscribe_symbol.assert_called_once_with("SHFE.rb2510")
        engine.subscribe_bars.assert_called_once_with("SHFE.rb2510", "M1")
        assert strategy.bar_subscriptions == ["SHFE.rb2510-M1"]

    def test_prunes_unreferenced_bar_subscriptions(self, manager, engine):
        """退订不再被任何策略引用的旧合约K线"""
        strategy = self._make_strategy(subs=["SHFE.rb2505-M1"])
        manager.strategies["s1"] = strategy

        manager.ensure_symbol_subscription(strategy)

        engine.prune_bar_subscriptions.assert_called_once_with({"SHFE.rb2510-M1"})

    def test_resubscribe_on_symbol_change(self, manager, engine):
        """换月场景：合约从 rb2505 切换到 rb2510 时重新订阅"""
        strategy = self._make_strategy(symbol="SHFE.rb2510", subs=["SHFE.rb2505-M1"])

        manager.ensure_symbol_subscription(strategy)

        engine.subscribe_symbol.assert_called_once_with("SHFE.rb2510")
        engine.subscribe_bars.assert_called_once_with("SHFE.rb2510", "M1")
        assert strategy.bar_subscriptions == ["SHFE.rb2510-M1"]

    def test_empty_symbol_noop(self, manager, engine):
        """合约为空时不订阅"""
        strategy = self._make_strategy(symbol="")

        manager.ensure_symbol_subscription(strategy)

        engine.subscribe_symbol.assert_not_called()
        engine.subscribe_bars.assert_not_called()


@pytest.mark.unit
class TestReplay:
    """回播：仅回播启用中的策略，停用的策略跳过且保持停用"""

    @staticmethod
    def _strategy(strategy_id: str, enabled: bool) -> MagicMock:
        """构造策略mock：enable()如实改写enabled并记录调用，init成功"""
        s = make_strategy(strategy_id, enabled=enabled)
        calls: list[tuple[bool, bool]] = []
        s.enable_calls = calls

        def enable(status: bool = True, *, persist: bool = True) -> bool:
            calls.append((status, persist))
            s.enabled = status
            return True

        s.enable = enable
        s.init = AsyncMock(return_value=True)
        s.clear_signals_for_replay = AsyncMock()
        s.replay_trading_days = AsyncMock(side_effect=lambda trading_date: [trading_date])
        s.execute_signals = AsyncMock()
        s._replaying = False
        return s

    @staticmethod
    def _prepare(manager, engine, n_bars: int = 2) -> None:
        engine.trading_day = datetime(2026, 9, 3)
        manager.load_hist_bars = AsyncMock(return_value=[Mock() for _ in range(n_bars)])

    @pytest.mark.asyncio
    async def test_replay_enabled_strategy(self, manager, engine):
        """启用中的策略：暂停 -> 清信号 -> 初始化 -> 回放当日bar -> 恢复启用（补差推迟到恢复交易后tick驱动）"""
        self._prepare(manager, engine)
        s = self._strategy("on", enabled=True)

        assert await manager.replay_strategy(s) is True

        s.clear_signals_for_replay.assert_awaited_once()
        s.init.assert_awaited_once()
        assert s.on_bar.await_count == 2
        # 回播结束刷盘：推演出的信号随缓存落盘
        s.save_state.assert_called_once()
        # 回播收尾不再立即补差（引擎仍处人工确认前的暂停态，报单必被拒）
        s.execute_signals.assert_not_awaited()
        assert s._replaying is False
        # 内部暂停/恢复不写缓存（persist=False），重启后不保留回播暂停态
        assert s.enable_calls == [(False, False), (True, False)]
        assert s.enabled is True

    @pytest.mark.asyncio
    async def test_replay_multi_day_segments(self, manager, engine):
        """分段回放：replay_trading_days返回多日时逐日init+回放+段末落盘"""
        self._prepare(manager, engine)
        s = self._strategy("on", enabled=True)
        day1 = datetime(2026, 9, 2)
        day2 = datetime(2026, 9, 3)
        s.replay_trading_days = AsyncMock(return_value=[day1, day2])

        assert await manager.replay_strategy(s) is True

        assert s.init.await_count == 2
        assert [c.args[0] for c in s.init.await_args_list] == [day1, day2]
        assert manager.load_hist_bars.await_count == 2
        assert s.on_bar.await_count == 4  # 每日2根
        assert s.save_state.call_count == 2  # 段末各落盘一次
        s.execute_signals.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_replay_skips_disabled_strategy(self, manager, engine):
        """停用的策略不回播：不初始化不放bar，也不被重新启用"""
        self._prepare(manager, engine)
        s = self._strategy("off", enabled=False)

        assert await manager.replay_strategy(s) is False

        s.init.assert_not_awaited()
        s.on_bar.assert_not_awaited()
        manager.load_hist_bars.assert_not_awaited()
        s.save_state.assert_not_called()
        assert s.enable_calls == []
        assert s.enabled is False

    @pytest.mark.asyncio
    async def test_replay_all_keeps_disabled_strategy_disabled(self, manager, engine):
        """回播全部：停用策略跳过且保持停用，启用策略回播后恢复启用"""
        self._prepare(manager, engine)
        on = self._strategy("on", enabled=True)
        off = self._strategy("off", enabled=False)
        manager.strategies = {"on": on, "off": off}

        result = await manager.replay_all_strategies()

        assert result == {
            "success": True,
            "replayed_count": 1,
            "skipped_count": 1,
            "message": "成功回播 1 个策略",
        }
        off.init.assert_not_awaited()
        off.on_bar.assert_not_awaited()
        assert off.enable_calls == [] and off.enabled is False
        assert on.on_bar.await_count == 2 and on.enabled is True
        engine.pause.assert_called_once()

    @pytest.mark.asyncio
    async def test_replay_all_all_enabled_reports_zero_skipped(self, manager, engine):
        """全部启用时跳过数为0，逐个回播"""
        self._prepare(manager, engine)
        manager.strategies = {sid: self._strategy(sid, True) for sid in ("a", "b")}

        result = await manager.replay_all_strategies()

        assert result["replayed_count"] == 2 and result["skipped_count"] == 0


# ==================== TestStartupRestore ====================


@pytest.mark.unit
class TestStartupRestore:
    """启动恢复：缓存优先，回退配置文件；退出前强刷缓存"""

    @staticmethod
    def _fake_class(restored: bool = False, inited: bool = True):
        """构造可实例化的假策略类，记录创建的实例

        Args:
            restored: restore_config 返回值（缓存是否命中）
            inited: init 返回值（策略初始化是否成功）
        """
        created: list = []

        class FakeStrategy:
            def __init__(self, strategy_id: str, config: StrategyConfig):
                self.strategy_id = strategy_id
                self.config = config
                self.symbol = config.params.get("symbol", "")
                self.bar_subscriptions: list[str] = []
                self.restore_config = Mock(return_value=restored)
                self.restore_positions = Mock()
                self.save_state = Mock()
                self.init = AsyncMock(return_value=inited)
                created.append(self)

        return FakeStrategy, created

    def _run_load(self, manager, fake_class):
        manager.strategies_configs = {"rsi_001": make_config()}
        with (
            patch("qtrader.trader.strategy.get_strategy_class", return_value=fake_class),
            patch("qtrader.trader.strategy_manager.load_strategy_params") as reload_params,
        ):
            asyncio.run(manager._load_strategies())
            return reload_params

    def test_config_fallback_when_no_cache(self, manager, engine):
        """无缓存：restore_config返回False → 重读配置文件参数，init后写缓存"""
        fake_class, created = self._fake_class()
        reload_params = self._run_load(manager, fake_class)

        assert len(created) == 1
        created[0].init.assert_awaited_once()
        reload_params.assert_called_once()
        created[0].restore_positions.assert_called_once()
        created[0].save_state.assert_called_once()

    def test_cache_first_skips_param_reload(self, manager, engine):
        """缓存命中：不再重读配置文件参数，init后写缓存"""
        fake_class, created = self._fake_class(restored=True)
        reload_params = self._run_load(manager, fake_class)

        reload_params.assert_not_called()
        created[0].save_state.assert_called_once()
        created[0].restore_positions.assert_called_once()

    def test_init_failure_skips_save(self, manager, engine):
        """init失败不写缓存（避免空状态覆盖有效缓存）"""
        fake_class, created = self._fake_class(inited=False)
        self._run_load(manager, fake_class)

        created[0].save_state.assert_not_called()

    def test_flush_strategies_saves_all(self, manager):
        """进程退出前逐策略强刷缓存"""
        s1, s2 = make_strategy("a"), make_strategy("b")
        manager.strategies = {"a": s1, "b": s2}

        manager.flush_strategies()

        s1.save_state.assert_called_once()
        s2.save_state.assert_called_once()

    async def test_reset_strategies_reloads_and_saves(self, manager, engine):
        """定时重载/初始化按钮：重读配置文件参数后写缓存（重启不回退）"""
        s = make_strategy("rsi_001")
        s.init = AsyncMock(return_value=True)
        manager.strategies = {"rsi_001": s}

        with patch("qtrader.trader.strategy_manager.load_strategy_params") as reload_params:
            await manager.reset_strategies()

        reload_params.assert_called_once()
        s.save_state.assert_called_once()

    async def test_reset_refreshes_yaml_params(self, manager, engine):
        """重置时重读账户yaml刷新参数快照与params_file（盘中手改yaml无需重启）"""
        s = make_strategy("rsi_001")
        s.init = AsyncMock(return_value=True)
        config = make_config()
        config.yaml_params = {"symbol": "IM999", "volume": 1}
        manager.account_id = "DQ"
        manager.strategies = {"rsi_001": s}
        manager.strategies_configs = {"rsi_001": config}

        fresh = make_config()
        fresh.yaml_params = {"symbol": "IC999", "volume": 2}
        fresh.params_file = "new.csv"
        account = MagicMock()
        account.strategies = {"rsi_001": fresh}

        with patch("qtrader.trader.strategy_manager.get_config_loader") as mock_loader:
            mock_loader.return_value._load_account_config.return_value = account
            await manager.reset_strategies()

        assert config.yaml_params == {"symbol": "IC999", "volume": 2}
        assert config.params_file == "new.csv"

    async def test_reset_refresh_failure_keeps_snapshot(self, manager, engine):
        """重读配置失败时保留启动时快照，重置流程继续"""
        s = make_strategy("rsi_001")
        s.init = AsyncMock(return_value=True)
        config = make_config()
        config.yaml_params = {"symbol": "IM999"}
        manager.account_id = "DQ"
        manager.strategies = {"rsi_001": s}
        manager.strategies_configs = {"rsi_001": config}

        with patch(
            "qtrader.trader.strategy_manager.get_config_loader",
            side_effect=FileNotFoundError("配置不存在"),
        ):
            await manager.reset_strategies()

        assert config.yaml_params == {"symbol": "IM999"}
        s.save_state.assert_called_once()
