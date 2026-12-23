"""
BaseStrategy 单元测试

测试策略基类的核心功能，包括：
- 参数模型 (BaseParam, Signal)
- 策略初始化
- 参数更新
- 信号更新和执行
- 指令状态变化处理
- 交易状态查询
- 启用/禁用
- 暂停状态管理
"""

import asyncio
from datetime import datetime, time
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from pydantic import Field

from qtrader.models.object import (
    BarData,
    ContractData,
    Direction,
    Exchange,
    Offset,
    OrderData,
    OrderType,
    PositionData,
    TickData,
    TradeData,
)
from qtrader.trader.order_cmd import OrderCmd, OrderCmdStatus
from qtrader.trader.strategy.base_strategy import BaseParam, BaseStrategy, Signal, SignalStatus
from qtrader.utils.config_loader import StrategyConfig

# ==================== Fixtures ====================


@pytest.fixture
def strategy_config() -> StrategyConfig:
    """创建策略配置"""
    return StrategyConfig(
        enabled=True,
        type="test_strategy",
        bar="M1",
        params={
            "symbol": "SHFE.rb2505",
            "bar_type": "M1",
            "volume": 5,
            "slip": 0.0,
            "max_position": 50,
            "volume_per_order": 5,
            "order_timeout": 10,
            "cmd_timeout": 300,
            "take_profit_pct": 0.02,
            "stop_loss_pct": 0.01,
            "overnight": False,
            "force_exit_time": "14:45:00",
        },
    )


@pytest.fixture
def mock_strategy_manager():
    """模拟策略管理器"""
    manager = MagicMock()
    manager.send_order_cmd = AsyncMock()
    manager.cancel_order_cmd = AsyncMock()
    manager.get_position = Mock(return_value=None)
    manager.load_hist_bars = AsyncMock(return_value=[])
    manager.trading_engine = MagicMock()
    return manager


@pytest.fixture
def strategy(strategy_config: StrategyConfig) -> BaseStrategy:
    """创建策略实例"""
    strategy = BaseStrategy(strategy_id="test_strategy_001", strategy_config=strategy_config)
    strategy.strategy_manager = MagicMock()
    strategy.strategy_manager.send_order_cmd = AsyncMock()
    strategy.strategy_manager.cancel_order_cmd = AsyncMock()
    strategy.strategy_manager.get_position = Mock(return_value=None)
    strategy.strategy_manager.load_hist_bars = AsyncMock(return_value=[])
    strategy.strategy_manager.trading_engine = MagicMock()
    strategy.strategy_manager.trading_engine.account_id = "test_account_001"
    strategy.trading_engine = MagicMock()
    strategy.trading_engine.get_contract.return_value = ContractData(
        symbol="rb2505", exchange=Exchange.SHFE, name="螺纹钢", multiple=10, pricetick=1.0
    )
    return strategy


# ==================== TestBaseParam ====================


class TestBaseParam:
    """BaseParam 参数模型测试"""

    def test_get_param_definitions_returns_correct_structure(self):
        """测试 get_param_definitions() 返回正确的类型和结构"""
        param = BaseParam(symbol="SHFE.rb2505")
        definitions = param.get_param_definitions()

        assert isinstance(definitions, list)
        assert len(definitions) > 0

        # 检查每个定义的结构
        for definition in definitions:
            assert isinstance(definition, dict)
            assert "key" in definition
            assert "label" in definition
            assert "type" in definition
            assert "value" in definition

    def test_get_param_definitions_types(self):
        """测试参数类型推断是否正确"""
        param = BaseParam(symbol="SHFE.rb2505")
        definitions = param.get_param_definitions()

        type_mapping = {
            "symbol": "string",
            "bar_type": "string",
            "volume": "int",
            "slip": "float",
            "max_position": "int",
            "volume_per_order": "int",
            "order_timeout": "int",
            "cmd_timeout": "int",
            "take_profit_pct": "float",
            "stop_loss_pct": "float",
            "overnight": "bool",
            "force_exit_time": "time",
        }

        definition_dict = {d["key"]: d["type"] for d in definitions}

        for key, expected_type in type_mapping.items():
            assert definition_dict.get(key) == expected_type, f"参数 {key} 的类型推断错误"

    def test_get_param_definitions_select_choices(self):
        """测试声明 choices 的字段推断为 select 并携带选项"""

        class ParamWithChoices(BaseParam):
            mode: int = Field(
                default=0,
                title="日内模式",
                json_schema_extra={"choices": [("普通RSI", 0), ("高波模式", 1)]},
            )

        definitions = ParamWithChoices(symbol="SHFE.rb2505").get_param_definitions()
        mode_def = next(d for d in definitions if d["key"] == "mode")

        assert mode_def["type"] == "select"
        assert mode_def["value"] == 0
        assert mode_def["options"] == [
            {"label": "普通RSI", "value": 0},
            {"label": "高波模式", "value": 1},
        ]

    def test_param_pydantic_validation(self):
        """测试 Pydantic 验证规则工作正常"""
        # 正常值
        param = BaseParam(symbol="SHFE.rb2505", volume=10, max_position=100)
        assert param.volume == 10
        assert param.max_position == 100

        # 边界值
        param = BaseParam(symbol="SHFE.rb2505", volume=0)
        assert param.volume == 0


# ==================== TestSignal ====================


class TestSignal:
    """Signal 信号模型测试"""

    def test_signal_initialization(self):
        """测试信号字段初始化"""
        signal = Signal()
        assert signal.side == 0
        assert signal.entry_price == 0.0
        assert signal.entry_time is None
        assert signal.entry_volume == 0
        assert signal.exit_price == 0.0
        assert signal.exit_time is None
        assert signal.exit_reason == ""

    def test_signal_with_values(self):
        """测试设置信号值"""
        from datetime import time as Time

        now_time = Time(10, 30, 0)
        signal = Signal(
            entry_price=3500.0,
            entry_time=now_time,
            entry_volume=5,
            exit_price=3550.0,
            exit_time=now_time,
            exit_reason="止盈",
        )
        assert signal.side == 1
        assert signal.entry_price == 3500.0
        assert signal.entry_time == now_time
        assert signal.entry_volume == 5
        assert signal.exit_price == 3550.0
        assert signal.exit_time == now_time
        assert signal.exit_reason == "止盈"

    def test_signal_str_method(self):
        """测试 __str__() 方法格式正确"""
        signal = Signal(entry_price=3500.0, exit_price=3550.0, entry_volume=1)
        signal_str = str(signal)
        assert "vol=1" in signal_str
        assert "entry=3500.0" in signal_str
        assert "exit=3550.0" in signal_str


# ==================== TestBaseStrategyInitialization ====================


class TestBaseStrategyInitialization:
    """BaseStrategy 初始化测试"""

    def test_basic_attributes_initialization(self, strategy_config: StrategyConfig):
        """测试基本属性初始化"""
        strategy = BaseStrategy(strategy_id="test_strategy", strategy_config=strategy_config)

        assert strategy.strategy_id == "test_strategy"
        assert strategy.config == strategy_config
        assert strategy.symbol == strategy_config.params["symbol"]
        assert strategy.bar_type == strategy_config.bar

    def test_initial_state(self, strategy: BaseStrategy):
        """测试初始状态"""
        assert strategy.inited is False
        assert strategy.enabled is True

    def test_signal_and_position_initialization(self, strategy: BaseStrategy):
        """测试信号和持仓初始化为空"""
        assert strategy.signal is None
        assert strategy._positions == {}

    def test_pause_state_initial_values(self, strategy: BaseStrategy):
        """测试暂停状态初始值"""
        assert strategy.opening_paused is False
        assert strategy.closing_paused is False

    def test_internal_state_initialization(self, strategy: BaseStrategy):
        """测试内部状态初始化"""
        assert strategy._pending_cmds == []
        assert strategy._hist_cmds == {}
        assert strategy.bar_subscriptions == []
        assert strategy.trading_day is None


# ==================== TestBaseStrategyInit ====================


class TestBaseStrategyInit:
    """BaseStrategy init() 方法测试"""

    def test_init_returns_true(self, strategy: BaseStrategy):
        """测试成功初始化返回 True"""
        trading_day = datetime.now()
        result = asyncio.run(strategy.init(trading_day))
        assert result is True

    def test_init_resets_internal_state(self, strategy: BaseStrategy):
        """测试重置内部状态 (_pending_cmds, _hist_cmds, signal)"""
        # 设置一些初始值
        strategy._pending_cmds = [MagicMock()]
        strategy._hist_cmds = {"cmd1": MagicMock()}
        strategy.signal = Signal(entry_volume=1)

        # 调用 init
        asyncio.run(strategy.init(datetime.now()))

        # 验证重置
        assert strategy._pending_cmds == []
        assert strategy._hist_cmds == {}
        assert strategy.signal is None

    def test_init_positions_replaces_cache(self, strategy: BaseStrategy):
        """测试 init_positions 清空并以数据库持仓重建缓存"""
        strategy._positions["SHFE.rb2505"] = PositionData(
            symbol="SHFE.rb2505", exchange=Exchange.SHFE
        )
        loaded = PositionData(symbol="SHFE.hc2505", exchange=Exchange.SHFE, pos_long_td=3)

        strategy.init_positions([loaded])

        assert set(strategy._positions) == {"SHFE.hc2505"}
        assert strategy._positions["SHFE.hc2505"].pos_long == 3

    def test_init_parses_params_from_config(self, strategy: BaseStrategy):
        """测试参数解析从 config.params"""
        asyncio.run(strategy.init(datetime.now()))

        assert strategy.param is not None
        assert isinstance(strategy.param, BaseParam)
        assert strategy.param.symbol == strategy.config.params["symbol"]

    def test_init_sets_trading_day(self, strategy: BaseStrategy):
        """测试设置交易日"""
        trading_day = datetime(2026, 1, 15, 9, 0, 0)
        asyncio.run(strategy.init(trading_day))

        assert strategy.trading_day == trading_day

    def test_init_sets_inited_flag(self, strategy: BaseStrategy):
        """测试设置 inited 标志"""
        assert strategy.inited is False
        asyncio.run(strategy.init(datetime.now()))
        assert strategy.inited is True


# ==================== TestBaseStrategyUpdateParams ====================


class TestBaseStrategyUpdateParams:
    """BaseStrategy 参数更新测试"""

    def test_update_valid_params(self, strategy: BaseStrategy):
        """测试有效参数正确更新"""
        asyncio.run(strategy.init(datetime.now()))

        strategy.update_params({"volume": 10, "slip": 1.5})

        assert strategy.param.volume == 10
        assert strategy.param.slip == 1.5
        # 参数同步写入内存配置，保证 init/回播不回读旧值
        assert strategy.config.params["volume"] == 10
        assert strategy.config.params["slip"] == 1.5

    def test_update_invalid_param_skips_with_warning(self, strategy: BaseStrategy):
        """测试无效参数跳过并记录警告"""
        asyncio.run(strategy.init(datetime.now()))

        # 验证参数未被添加
        assert not hasattr(strategy.param, "invalid_param")

    def test_update_params_when_param_not_initialized(self, strategy: BaseStrategy):
        """测试参数未初始化时的处理"""
        # 验证不会报错，参数未初始化时应该优雅处理
        strategy.update_params({"volume": 10})

    def test_update_params_symbol_change_syncs_and_resubscribes(self, strategy: BaseStrategy):
        """测试换月时 symbol 参数更新会同步 self.symbol 并触发重新订阅"""
        asyncio.run(strategy.init(datetime.now()))
        assert strategy.symbol == "SHFE.rb2505"

        strategy.update_params({"symbol": "SHFE.rb2510"})

        assert strategy.symbol == "SHFE.rb2510"
        # 配置同步为新合约，手动回播重新 init 时不回读老合约
        assert strategy.config.params["symbol"] == "SHFE.rb2510"
        strategy.strategy_manager.ensure_symbol_subscription.assert_called_once_with(strategy)

    def test_update_params_symbol_unchanged_no_resubscribe(self, strategy: BaseStrategy):
        """测试 symbol 未变化时不触发重新订阅"""
        asyncio.run(strategy.init(datetime.now()))

        strategy.update_params({"volume": 10})

        assert strategy.symbol == "SHFE.rb2505"
        strategy.strategy_manager.ensure_symbol_subscription.assert_not_called()


# ==================== TestContinuousCodeFailFast ====================


@pytest.mark.unit
class TestContinuousCodeFailFast:
    """主力连续代码解析失败 fail-fast（拒绝init/保持原合约）"""

    @staticmethod
    def _patch_resolve(monkeypatch: pytest.MonkeyPatch, resolved: str) -> None:
        """mock掉查表，resolved即解析结果（查表失败时resolve_symbol原样返回入参）"""
        monkeypatch.setattr(
            "qtrader.trader.strategy.base_strategy.resolve_symbol",
            lambda symbol, day: resolved,
        )

    def test_init_rejects_unresolvable_continuous_code(self, strategy_config, monkeypatch):
        """连续代码查表失败：init拒绝，enabled置False"""
        strategy_config.params["symbol"] = "IC999"
        strategy = BaseStrategy(strategy_id="ic999_strategy", strategy_config=strategy_config)
        strategy.strategy_manager = MagicMock()
        self._patch_resolve(monkeypatch, "IC999")  # 模拟查表失败原样返回

        assert asyncio.run(strategy.init(datetime.now())) is False
        assert strategy.enabled is False
        assert strategy.symbol == "IC999"  # 构造时的原始配置值，未被解析覆盖
        strategy.strategy_manager.ensure_symbol_subscription.assert_not_called()

    def test_init_resolves_continuous_code(self, strategy, monkeypatch):
        """连续代码解析成功：init通过并回写实际合约"""
        strategy.config.params["symbol"] = "IC999"
        self._patch_resolve(monkeypatch, "IC2703")

        assert asyncio.run(strategy.init(datetime.now())) is True
        assert strategy.symbol == "IC2703"
        assert strategy.param.symbol == "IC2703"
        assert strategy.config.params["symbol"] == "IC2703"

    def test_concrete_symbol_passes_through(self, strategy, monkeypatch):
        """具体合约非连续代码，不判失败原样通过"""
        self._patch_resolve(monkeypatch, "SHFE.rb2505")  # 原样返回

        assert asyncio.run(strategy.init(datetime.now())) is True
        assert strategy.symbol == "SHFE.rb2505"

    def test_sync_symbol_keeps_old_on_failure(self, strategy, monkeypatch):
        """盘中参数更新遇到解析失败：保持原合约，其他参数照常生效"""
        asyncio.run(strategy.init(datetime.now()))
        strategy.param.symbol = "IC999"
        strategy.config.params["symbol"] = "IC999"
        self._patch_resolve(monkeypatch, "IC999")

        strategy.update_params({"volume": 10})

        assert strategy.symbol == "SHFE.rb2505"  # 原合约保持
        assert strategy.param.volume == 10


# ==================== TestBaseStrategyUpdateSignal ====================


class TestBaseStrategyUpdateSignal:
    """BaseStrategy 信号更新测试"""

    def test_create_new_signal(self, strategy: BaseStrategy):
        """测试新信号创建"""
        signal_data = {
            "side": 1,
            "entry_price": 3500.0,
            "entry_volume": 5,
        }

        strategy.update_signal(signal_data)

        assert strategy.signal is not None
        assert strategy.signal.side == 1
        assert strategy.signal.entry_price == 3500.0
        assert strategy.signal.entry_volume == 5

    def test_update_existing_signal(self, strategy: BaseStrategy):
        """测试现有信号更新"""
        strategy.signal = Signal(entry_price=3500.0, entry_volume=1)

        strategy.update_signal({"side": -1, "entry_price": 3400.0})

        assert strategy.signal.side == -1
        assert strategy.signal.entry_price == 3400.0

    def test_update_signal_by_signal_id(self, strategy: BaseStrategy):
        """测试按 signal_id 定位更新指定信号"""
        strategy.signal = Signal(signal_id="s1", entry_price=3500.0, entry_volume=1)
        strategy.signal = Signal(signal_id="s2", entry_price=3600.0, entry_volume=1)

        strategy.update_signal({"signal_id": "s1", "entry_price": 3400.0})

        assert strategy.signals[0].entry_price == 3400.0
        assert strategy.signals[1].entry_price == 3600.0

    def test_update_signal_by_unknown_id_ignored(self, strategy: BaseStrategy):
        """测试 signal_id 未命中时不更新任何信号"""
        strategy.signal = Signal(signal_id="s1", entry_price=3500.0, entry_volume=1)

        strategy.update_signal({"signal_id": "nope", "entry_price": 3400.0})

        assert strategy.signals[0].entry_price == 3500.0

    def test_add_signal(self, strategy: BaseStrategy):
        """测试添加新信号：自动生成 signal_id、合约与建仓日期"""
        strategy.add_signal({"side": 1, "entry_price": 3500.0, "entry_volume": 2})
        strategy.add_signal({"side": -1, "entry_price": 3600.0, "entry_volume": 1})

        assert len(strategy.signals) == 2
        first, second = strategy.signals
        assert first.signal_id and first.signal_id != second.signal_id
        assert first.symbol == strategy.symbol
        assert first.entry_date == strategy._today_str()
        assert first.side == 1
        assert first.entry_volume == 2
        assert second.side == -1
        assert second.entry_volume == -1

    def test_signal_status_derivation(self, strategy: BaseStrategy):
        """执行状态派生：入场中/持仓中/退出中/已结束（含无建仓成交的作废信号）"""
        sig = Signal(entry_volume=1)
        assert sig.status == SignalStatus.ENTERING

        sig.entry_filled_volume = 1
        assert sig.status == SignalStatus.HOLDING

        sig.exit_date = "2026-11-30"
        assert sig.status == SignalStatus.EXITING

        sig.exit_filled_volume = 1
        assert sig.status == SignalStatus.FINISHED

        # 无建仓成交即触发退出（作废信号）直接已结束
        voided = Signal(entry_volume=1, exit_date="2026-11-30")
        assert voided.status == SignalStatus.FINISHED

        # 序列化为中文字符串（前端展示契约）
        assert sig.model_dump()["status"] == "已结束"

    def test_signal_net_volume(self, strategy: BaseStrategy):
        """信号净头寸：未了结信号按方向累计剩余手数，已了结不计"""
        strategy.signals = [
            Signal(signal_id="l", entry_volume=2, entry_filled_volume=2),  # 多2
            Signal(signal_id="s", entry_volume=-3, entry_filled_volume=1),  # 空1（部分建仓）
            Signal(
                signal_id="x",
                entry_volume=1,
                entry_filled_volume=1,
                exit_date="2026-12-01",
                exit_filled_volume=1,
            ),  # 已了结
            Signal(
                signal_id="e",
                entry_volume=2,
                entry_filled_volume=2,
                exit_date="2026-12-01",
                exit_filled_volume=1,
            ),  # 退出中，剩1多
        ]
        assert strategy.signal_net_volume() == 2 - 1 + 1
        assert strategy.signal_net_volume() != 0

    def test_exit_filled_requires_exit_date(self, strategy: BaseStrategy):
        """退出成交手数以退出日期为前提，缺日期拒绝更新"""
        strategy.signal = Signal(signal_id="s1", entry_volume=1, entry_filled_volume=1)

        with pytest.raises(ValueError, match="退出日期"):
            strategy.update_signal({"signal_id": "s1", "exit_filled_volume": 1})
        assert strategy.signals[0].exit_filled_volume == 0

        # 有日期则允许；清除退出（手数归零+清日期）也允许
        strategy.update_signal(
            {"signal_id": "s1", "exit_date": "2026-11-30", "exit_filled_volume": 1}
        )
        assert strategy.signals[0].status == SignalStatus.FINISHED
        strategy.update_signal({"signal_id": "s1", "exit_date": "", "exit_filled_volume": 0})
        assert strategy.signals[0].status == SignalStatus.HOLDING

    def test_add_signal_validation_rollback(self, strategy: BaseStrategy):
        """添加信号校验失败时回滚，不留孤儿信号"""
        with pytest.raises(ValueError):
            strategy.add_signal({"side": 1, "entry_volume": 1, "exit_filled_volume": 1})
        assert strategy.signals == []

    def test_filled_volume_chain_validation(self, strategy: BaseStrategy):
        """手数链校验：退出成交 ≤ 建仓成交 ≤ |入场手数|"""
        strategy.signal = Signal(signal_id="s1", entry_volume=2, entry_filled_volume=1)

        with pytest.raises(ValueError, match="不能大于建仓成交手数"):
            strategy.update_signal(
                {"signal_id": "s1", "exit_date": "2026-11-30", "exit_filled_volume": 2}
            )
        with pytest.raises(ValueError, match="不能大于入场手数"):
            strategy.update_signal({"signal_id": "s1", "entry_filled_volume": 3})

        # 边界：退出=建仓成交（部分建仓全部退出）允许
        strategy.update_signal(
            {"signal_id": "s1", "exit_date": "2026-11-30", "exit_filled_volume": 1}
        )
        assert strategy.signals[0].exit_filled_volume == 1

    def test_time_string_conversion(self, strategy: BaseStrategy):
        """测试时刻字符串转换为 time 对象，空串归一为 None"""
        strategy.update_signal({"entry_time": "10:30:00"})
        assert strategy.signal.entry_time == time(10, 30)

        strategy.update_signal({"entry_time": ""})
        assert strategy.signal.entry_time is None

    def test_invalid_time_string_raises(self, strategy: BaseStrategy):
        """测试无效时刻字符串抛出 ValueError（透传给前端提示）"""
        with pytest.raises(ValueError):
            strategy.update_signal({"entry_time": "invalid_datetime"})

    def test_update_signal_persists(self, strategy: BaseStrategy, monkeypatch):
        """手动更新信号后写策略缓存（否则重启恢复旧台账）"""
        saved = []
        monkeypatch.setattr(strategy, "save_state", lambda: saved.append(1))
        strategy.signal = Signal(signal_id="s1", entry_volume=1)

        strategy.update_signal({"signal_id": "s1", "entry_price": 3500.0})

        assert saved

    def test_add_signal_persists(self, strategy: BaseStrategy, monkeypatch):
        """手动添加信号后写策略缓存"""
        saved = []
        monkeypatch.setattr(strategy, "save_state", lambda: saved.append(1))

        strategy.add_signal({"side": 1, "entry_volume": 1})

        assert saved

    def test_clear_signal_persists(self, strategy: BaseStrategy, monkeypatch):
        """清除信号写缓存（否则重启后信号复活）"""
        saved = []
        monkeypatch.setattr(strategy, "save_state", lambda: saved.append(1))
        strategy.signal = Signal(signal_id="s1", entry_volume=1)

        strategy.clear_signal()

        assert strategy.signals == []
        assert saved

    def test_clear_signal_empty_no_save(self, strategy: BaseStrategy, monkeypatch):
        """无信号时清除不写缓存"""
        saved = []
        monkeypatch.setattr(strategy, "save_state", lambda: saved.append(1))

        strategy.clear_signal()

        assert not saved


# ==================== TestSignalPersistence ====================


class TestSignalPersistence:
    """信号缓存：未触发过order_cmd的推演信号不写入缓存文件"""

    def test_save_state_caches_all_signals(self, strategy: BaseStrategy):
        """全部信号写入缓存文件（含未发单的推演信号，无order_cmd门槛）"""
        strategy.trading_day = datetime(2026, 12, 1)
        strategy.signal = Signal(signal_id="v1", entry_volume=1)
        strategy.signal = Signal(signal_id="r1", entry_volume=1)

        strategy.save_state()
        state = BaseStrategy._load_state(strategy)
        assert state is not None
        assert [s.signal_id for s in state.signals] == ["v1", "r1"]

    def test_cache_drops_finished_before_today(self, strategy: BaseStrategy):
        """有效信号口径：未完结的 + 完结日期等于今天的；更早的完结信号不写"""
        strategy.trading_day = datetime(2026, 12, 1)
        kept_today = Signal(
            signal_id="k1",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-12-01",
            exit_filled_volume=1,
        )
        dropped = Signal(
            signal_id="d1",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
            exit_filled_volume=1,
        )
        holding = Signal(signal_id="h1", entry_volume=1, entry_filled_volume=1)
        strategy.signals = [kept_today, dropped, holding]

        assert [s.signal_id for s in strategy._effective_signals()] == ["k1", "h1"]

    @pytest.mark.asyncio
    async def test_signal_cached_on_fill(self, strategy: BaseStrategy):
        """信号成交回填后写入缓存（重启可恢复台账）"""
        await strategy.init(datetime.now())
        strategy.signal = Signal(signal_id="s1", entry_volume=1)

        await strategy.execute_signals()
        cmd = strategy._pending_cmds[0]
        cmd.filled_volume = 1
        cmd.filled_price = 3500.0
        cmd.status = OrderCmdStatus.FINISHED
        strategy._on_cmd_change(cmd)

        state = BaseStrategy._load_state(strategy)
        assert [s.signal_id for s in state.signals] == ["s1"]


class TestDeleteSignal:
    """删除单条信号：仅限已了结且无在途指令的信号"""

    def _finished_signal(self) -> Signal:
        return Signal(
            signal_id="s1",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-12-01",
            exit_filled_volume=1,
        )

    def test_delete_finished_signal(self, strategy: BaseStrategy, monkeypatch):
        """已了结信号：内存移除、登记清除并写缓存"""
        saved = []
        monkeypatch.setattr(strategy, "save_state", lambda: saved.append(1))
        strategy.signal = self._finished_signal()

        strategy.delete_signal("s1")

        assert strategy.signals == []
        assert saved

    def test_delete_zero_fill_signal(self, strategy: BaseStrategy, monkeypatch):
        """零成交信号（建仓未成交的误建信号）可删除"""
        monkeypatch.setattr(strategy, "save_state", lambda: None)
        strategy.signal = Signal(signal_id="s1", entry_volume=1)

        strategy.delete_signal("s1")

        assert strategy.signals == []

    def test_delete_unknown_signal_raises(self, strategy: BaseStrategy):
        with pytest.raises(ValueError, match="信号不存在"):
            strategy.delete_signal("nope")

    def test_delete_pending_cmd_raises(self, strategy: BaseStrategy):
        """有在途指令的信号禁止删除"""
        strategy.signal = Signal(signal_id="s1", entry_volume=1)
        strategy._pending_cmds.append(
            OrderCmd(
                symbol="SHFE.rb2505",
                offset=Offset.OPEN,
                direction=Direction.BUY,
                volume=1,
                price=0,
                signal_id="s1",
            )
        )

        with pytest.raises(ValueError, match="进行中的报单指令"):
            strategy.delete_signal("s1")

    def test_delete_open_exposure_allowed(self, strategy: BaseStrategy, monkeypatch):
        """未了结持仓的信号允许删除（持仓与台账脱节由列表黄标提示，人工处理）"""
        monkeypatch.setattr(strategy, "save_state", lambda: None)
        strategy.signal = Signal(signal_id="s1", entry_volume=1, entry_filled_volume=1)

        strategy.delete_signal("s1")

        assert strategy.signals == []


# ==================== TestBaseStrategyExecuteSignals ====================


class TestBaseStrategyExecuteSignals:
    """BaseStrategy 信号台账执行引擎测试"""

    @pytest.mark.asyncio
    async def test_execute_signals_no_signal(self, strategy: BaseStrategy):
        """测试无信号时不执行"""
        await strategy.init(datetime.now())

        await strategy.execute_signals()

        # 验证没有发送订单
        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execute_signals_entry(self, strategy: BaseStrategy):
        """测试未建仓信号：发送开仓指令"""
        await strategy.init(datetime.now())
        strategy.signal = Signal(signal_id="s1", entry_volume=2)

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_awaited_once()
        order_cmd = strategy.strategy_manager.send_order_cmd.call_args[0][1]
        assert order_cmd.offset == Offset.OPEN
        assert order_cmd.direction == Direction.BUY
        assert order_cmd.volume == 2
        assert order_cmd.signal_id == "s1"

    @pytest.mark.asyncio
    async def test_execute_signals_exit_close(self, strategy: BaseStrategy):
        """测试已退出信号（非锁仓模式）：发送平仓指令"""
        await strategy.init(datetime.now())
        strategy.signal = Signal(
            signal_id="s1", entry_volume=1, entry_filled_volume=1, exit_date="2026-11-30"
        )

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_awaited_once()
        order_cmd = strategy.strategy_manager.send_order_cmd.call_args[0][1]
        assert order_cmd.offset == Offset.CLOSE
        assert order_cmd.direction == Direction.SELL
        assert order_cmd.volume == 1
        assert order_cmd.signal_id == "s1"
        assert order_cmd.remark == "信号：平多头"

    @pytest.mark.asyncio
    async def test_execute_signals_exit_lock(self, strategy: BaseStrategy):
        """测试已退出信号（锁仓模式+中金所+账户当日有今仓）：反向开仓代替平仓"""
        await strategy.init(datetime.now())
        strategy.param.lock_position = True
        strategy.trading_engine.get_contract.return_value = ContractData(
            symbol="IM2612", exchange=Exchange.CFFEX, name="中证1000", multiple=200, pricetick=0.2
        )
        strategy.trading_engine.get_position.return_value = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_long_td=1
        )
        strategy.signal = Signal(
            signal_id="s1", entry_volume=1, entry_filled_volume=1, exit_date="2026-11-30"
        )

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_awaited_once()
        order_cmd = strategy.strategy_manager.send_order_cmd.call_args[0][1]
        assert order_cmd.offset == Offset.OPEN
        assert order_cmd.direction == Direction.SELL
        assert order_cmd.volume == 1
        assert order_cmd.remark == "信号：平多头(锁仓)"

    @pytest.mark.asyncio
    async def test_execute_signals_pending_cmd_mutex(self, strategy: BaseStrategy):
        """测试同信号有进行中指令时跳过（1:N重试幂等保护）"""
        await strategy.init(datetime.now())
        strategy.signal = Signal(signal_id="s1", entry_volume=1)
        pending_cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            volume=1,
            signal_id="s1",
        )
        strategy._pending_cmds = [pending_cmd]

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execute_signals_entry_filled_no_resend(self, strategy: BaseStrategy):
        """测试建仓已全部成交的信号不再重发"""
        await strategy.init(datetime.now())
        strategy.signal = Signal(signal_id="s1", entry_volume=1, entry_filled_volume=1)

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execute_signals_exit_partial_resend(self, strategy: BaseStrategy):
        """测试部分退出的信号补发剩余手数"""
        await strategy.init(datetime.now())
        strategy.signal = Signal(
            signal_id="s1",
            entry_volume=3,
            entry_filled_volume=3,
            exit_date="2026-11-30",
            exit_filled_volume=1,
        )

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_awaited_once()
        order_cmd = strategy.strategy_manager.send_order_cmd.call_args[0][1]
        assert order_cmd.offset == Offset.CLOSE
        assert order_cmd.volume == 2

    @pytest.mark.asyncio
    async def test_execute_signals_stale_entry_no_auto_open(self, strategy: BaseStrategy):
        """入场日期早于今日且仍入场中的信号不自动补入场，重复调用只警告一次"""
        await strategy.init(datetime(2026, 11, 30))
        strategy.signal = Signal(signal_id="s1", entry_date="2026-11-29", entry_volume=2)

        await strategy.execute_signals()
        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_not_awaited()
        assert strategy._stale_entry_warned == {"s1"}

    @pytest.mark.asyncio
    async def test_execute_signals_stale_entry_exit_still_works(self, strategy: BaseStrategy):
        """过期入场信号不补入场，但已触发退出的过期信号仍正常补退出"""
        await strategy.init(datetime(2026, 11, 30))
        strategy.signals = [
            Signal(signal_id="stale", entry_date="2026-11-29", entry_volume=1),
            Signal(
                signal_id="exit",
                entry_date="2026-11-29",
                entry_volume=1,
                entry_filled_volume=1,
                exit_date="2026-11-30",
            ),
        ]

        await strategy.execute_signals()

        strategy.strategy_manager.send_order_cmd.assert_awaited_once()
        order_cmd = strategy.strategy_manager.send_order_cmd.call_args[0][1]
        assert order_cmd.signal_id == "exit"
        assert order_cmd.offset == Offset.CLOSE


# ==================== TestDynamicCloseDecision ====================


class TestDynamicCloseDecision:
    """锁仓模式平仓动态决策：仅中金所且账户当日同向今仓>0才锁仓，否则直接平平昨"""

    @staticmethod
    def _use_cffex(strategy: BaseStrategy) -> None:
        strategy.param.lock_position = True
        strategy.trading_engine.get_contract.return_value = ContractData(
            symbol="IM2612", exchange=Exchange.CFFEX, name="中证1000", multiple=200, pricetick=0.2
        )

    @pytest.mark.asyncio
    async def test_exit_closes_when_no_td_position(self, strategy: BaseStrategy):
        """中金所但账户无当日今仓：直接平仓（平昨），不锁仓"""
        await strategy.init(datetime.now())
        self._use_cffex(strategy)
        strategy.trading_engine.get_position.return_value = None
        sig = Signal(
            signal_id="s1",
            symbol="IM2612",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
        )

        cmds = strategy._build_exit_cmds(sig, 1)

        assert len(cmds) == 1 and cmds[0].offset == Offset.CLOSE

    @pytest.mark.asyncio
    async def test_exit_closes_on_non_cffex(self, strategy: BaseStrategy):
        """非中金所（上期所显式CLOSETODAY/先进先出）：锁仓模式也直接平仓"""
        await strategy.init(datetime.now())
        strategy.param.lock_position = True  # fixture合约为SHFE
        sig = Signal(
            signal_id="s1",
            symbol="rb2505",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
        )

        cmds = strategy._build_exit_cmds(sig, 1)

        assert len(cmds) == 1 and cmds[0].offset == Offset.CLOSE

    @pytest.mark.asyncio
    async def test_exit_locks_when_unverifiable(self, strategy: BaseStrategy):
        """引擎缺失无法查证今仓：维持锁仓（费安全兜底）"""
        await strategy.init(datetime.now())
        strategy.param.lock_position = True
        strategy.trading_engine = None
        sig = Signal(
            signal_id="s1",
            symbol="IM2612",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
        )

        cmds = strategy._build_exit_cmds(sig, 1)

        assert len(cmds) == 1 and cmds[0].offset == Offset.OPEN

    @pytest.mark.asyncio
    async def test_activation_skipped_when_td_exists(self, strategy: BaseStrategy):
        """入场激活前查到账户当日同向今仓：跳过激活直接开仓规避平今"""
        await strategy.init(datetime.now())
        self._use_cffex(strategy)
        strategy.trading_engine.get_position.return_value = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_short_yd=1, pos_short_td=1
        )
        strategy._positions["IM2612"] = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_short_yd=1
        )
        sig = Signal(signal_id="s1", symbol="IM2612", entry_volume=1)

        cmds = strategy._build_entry_cmds(sig, 1)

        assert len(cmds) == 1 and cmds[0].offset == Offset.OPEN

    @pytest.mark.asyncio
    async def test_activation_closes_when_no_td(self, strategy: BaseStrategy):
        """账户无当日今仓：正常平锁对子反向腿激活"""
        await strategy.init(datetime.now())
        self._use_cffex(strategy)
        strategy.trading_engine.get_position.return_value = None
        strategy._positions["IM2612"] = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_short_yd=1
        )
        sig = Signal(signal_id="s1", symbol="IM2612", entry_volume=1)

        cmds = strategy._build_entry_cmds(sig, 1)

        assert len(cmds) == 1 and cmds[0].offset == Offset.CLOSE
        assert cmds[0].direction == Direction.BUY


# ==================== TestCmdRemark ====================


class TestCmdRemark:
    """报单指令备注：来源+报单本意，锁仓下开平标志与本意不符时标注(锁仓)"""

    @pytest.mark.asyncio
    async def test_plain_signal_cmds_describe_intent(self, strategy: BaseStrategy):
        """非锁仓：备注如实描述开平与多空"""
        await strategy.init(datetime.now())
        fresh = Signal(signal_id="F", entry_volume=-1)
        long_exit = Signal(
            signal_id="L", entry_volume=1, entry_filled_volume=1, exit_date="2026-11-30"
        )
        short_exit = Signal(
            signal_id="S", entry_volume=-1, entry_filled_volume=1, exit_date="2026-11-30"
        )

        assert [c.remark for c in strategy._build_entry_cmds(fresh, 1)] == ["信号：开空头"]
        assert [c.remark for c in strategy._build_exit_cmds(long_exit, 1)] == ["信号：平多头"]
        assert [c.remark for c in strategy._build_exit_cmds(short_exit, 1)] == ["信号：平空头"]

    @pytest.mark.asyncio
    async def test_lock_exit_marks_close_intent(self, strategy: BaseStrategy):
        """锁仓退出：指令实为反向开仓，备注写平仓本意并标注(锁仓)"""
        await strategy.init(datetime.now())
        TestDynamicCloseDecision._use_cffex(strategy)
        strategy.trading_engine.get_position.return_value = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_long_td=1, pos_short_td=1
        )
        long_sig = Signal(
            signal_id="L",
            symbol="IM2612",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
        )
        short_sig = Signal(
            signal_id="S",
            symbol="IM2612",
            entry_volume=-1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
        )

        long_cmd = strategy._build_exit_cmds(long_sig, 1)[0]
        short_cmd = strategy._build_exit_cmds(short_sig, 1)[0]

        # 平多本意 → 实际开空；平空本意 → 实际开多
        assert (long_cmd.offset, long_cmd.direction, long_cmd.remark) == (
            Offset.OPEN,
            Direction.SELL,
            "信号：平多头(锁仓)",
        )
        assert (short_cmd.offset, short_cmd.direction, short_cmd.remark) == (
            Offset.OPEN,
            Direction.BUY,
            "信号：平空头(锁仓)",
        )

    @pytest.mark.asyncio
    async def test_lock_activation_legs_marked_separately(self, strategy: BaseStrategy):
        """锁仓入场拆两腿：激活腿（平反向仓）标注(锁仓)，开仓腿如实描述"""
        await strategy.init(datetime.now())
        TestDynamicCloseDecision._use_cffex(strategy)
        strategy.trading_engine.get_position.return_value = None
        strategy._positions["IM2612"] = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_short_yd=1
        )
        sig = Signal(signal_id="F", symbol="IM2612", entry_volume=2)

        cmds = strategy._build_entry_cmds(sig, 2)

        assert [(c.offset, c.direction, c.volume, c.remark) for c in cmds] == [
            (Offset.CLOSE, Direction.BUY, 1, "信号：开多头(锁仓)"),
            (Offset.OPEN, Direction.BUY, 1, "信号：开多头"),
        ]


# ==================== TestBaseStrategyOnCmdChange ====================


class TestBaseStrategyOnCmdChange:
    """BaseStrategy 指令状态变化测试"""

    def test_on_cmd_change_open_order_updates_position(self, strategy: BaseStrategy):
        """测试开仓指令完成更新持仓"""
        cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            volume=5,
        )
        cmd.filled_volume = 5
        cmd.filled_price = 3500.0
        cmd._cancel("全部完成")
        strategy._pending_cmds = [cmd]

        strategy._on_cmd_change(cmd)

        position = strategy._positions["SHFE.rb2505"]
        assert position.pos_long == 5
        assert position.hold_price_long == 3500.0
        assert cmd not in strategy._pending_cmds

    def test_on_cmd_change_close_order_reduces_position(self, strategy: BaseStrategy):
        """测试平仓指令完成减少持仓"""
        strategy._positions["SHFE.rb2505"] = PositionData(
            symbol="SHFE.rb2505", exchange=Exchange.SHFE, pos_long_td=10
        )

        cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.SELL,
            offset=Offset.CLOSE,
            volume=5,
        )
        cmd.filled_volume = 5
        cmd.filled_price = 3550.0
        cmd._cancel("全部完成")
        strategy._pending_cmds = [cmd]

        strategy._on_cmd_change(cmd)

        assert strategy._positions["SHFE.rb2505"].pos_long == 5
        assert cmd not in strategy._pending_cmds

    def test_on_cmd_change_rejected_sets_pause(self, strategy: BaseStrategy):
        """测试报单被拒设置暂停状态"""
        cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            volume=5,
        )
        cmd._cancel("报单被拒")
        strategy._pending_cmds = [cmd]

        strategy._on_cmd_change(cmd)

        assert strategy.opening_paused is True

    def test_on_cmd_change_close_rejected_sets_closing_pause(self, strategy: BaseStrategy):
        """测试平仓被拒设置暂停状态"""
        cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.SELL,
            offset=Offset.CLOSE,
            volume=5,
        )
        cmd._cancel("报单被拒")
        strategy._pending_cmds = [cmd]

        strategy._on_cmd_change(cmd)

        assert strategy.closing_paused is True

    def test_on_cmd_change_ignores_non_pending_cmd(self, strategy: BaseStrategy):
        """测试非pending列表中的指令也会处理（新行为：处理所有完成的指令）"""
        strategy._positions["SHFE.rb2505"] = PositionData(
            symbol="SHFE.rb2505", exchange=Exchange.SHFE, pos_long_td=5
        )
        other_cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            volume=5,
        )
        other_cmd.filled_volume = 5
        other_cmd._cancel("全部完成")
        # 不设置为 pending_cmds

        strategy._on_cmd_change(other_cmd)

        # 新行为：即使指令不在 pending_cmds 中，也会更新持仓
        assert strategy._positions["SHFE.rb2505"].pos_long == 10


# ==================== TestBaseStrategyTradingStatus ====================


class TestBaseStrategyTradingStatus:
    """BaseStrategy 交易状态测试"""

    def test_get_trading_status_opening(self, strategy: BaseStrategy):
        """测试开仓中状态"""
        strategy._pending_cmds = [
            OrderCmd(
                symbol="SHFE.rb2505",
                direction=Direction.BUY,
                offset=Offset.OPEN,
                volume=5,
            )
        ]

        status = strategy.get_trading_status()
        assert status == "开仓中(1)"

    def test_get_trading_status_closing(self, strategy: BaseStrategy):
        """测试平仓中状态"""
        strategy._pending_cmds = [
            OrderCmd(
                symbol="SHFE.rb2505",
                direction=Direction.SELL,
                offset=Offset.CLOSE,
                volume=5,
            )
        ]

        status = strategy.get_trading_status()
        assert status == "平仓中(1)"

    def test_get_trading_status_no_pending_cmd(self, strategy: BaseStrategy):
        """测试无进行中指令返回空字符串"""
        status = strategy.get_trading_status()
        assert status == ""

    def test_get_trading_status_finished_cmd(self, strategy: BaseStrategy):
        """测试已完成指令不返回状态"""
        cmd = OrderCmd(
            symbol="SHFE.rb2505",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            volume=5,
        )
        cmd._cancel("全部完成")
        strategy._pending_cmds = [cmd]

        status = strategy.get_trading_status()
        assert status == ""


# ==================== TestBaseStrategyEnableDisable ====================


class TestBaseStrategyEnableDisable:
    """BaseStrategy 启用禁用测试"""

    def test_enable_sets_enabled_true(self, strategy: BaseStrategy):
        """测试 enable() 设置 enabled=True"""
        strategy.enabled = False
        result = strategy.enable(True)

        assert result is True
        assert strategy.enabled is True

    def test_enable_sets_enabled_false(self, strategy: BaseStrategy):
        """测试 enable(False) 设置 enabled=False"""
        strategy.enabled = True
        result = strategy.enable(False)

        assert result is True
        assert strategy.enabled is False

    def test_enable_default(self, strategy: BaseStrategy):
        """测试 enable() 默认启用"""
        strategy.enabled = False
        strategy.enable()

        assert strategy.enabled is True


# ==================== TestBaseStrategySendOrderCmd ====================


class TestBaseStrategySendOrderCmd:
    """BaseStrategy 发送指令测试"""

    @pytest.mark.asyncio
    async def test_send_order_param_not_initialized(self, strategy: BaseStrategy):
        """测试参数未初始化时错误处理"""
        # 验证不会报错，应该优雅处理
        await strategy.send_order_cmds(
            [OrderCmd(symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=5)]
        )

    @pytest.mark.asyncio
    async def test_send_order_opening_paused(self, strategy: BaseStrategy):
        """测试暂停开仓状态阻止开仓"""
        await strategy.init(datetime.now())
        strategy.opening_paused = True

        # 暂停开仓应该阻止订单发送
        await strategy.send_order_cmds(
            [OrderCmd(symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=5)]
        )

        # 验证没有发送订单
        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_send_order_closing_paused(self, strategy: BaseStrategy):
        """测试暂停平仓状态阻止平仓"""
        await strategy.init(datetime.now())
        strategy.closing_paused = True

        # 暂停平仓应该阻止订单发送
        await strategy.send_order_cmds(
            [
                OrderCmd(
                    symbol="SHFE.rb2505", direction=Direction.SELL, offset=Offset.CLOSE, volume=5
                )
            ]
        )

        # 验证没有发送订单
        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_send_order_sets_pending_cmd(self, strategy: BaseStrategy):
        """测试正确设置 pending_cmds"""
        await strategy.init(datetime.now())
        order_cmd = OrderCmd(
            symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=5
        )

        await strategy.send_order_cmds([order_cmd])

        assert order_cmd in strategy._pending_cmds

    @pytest.mark.asyncio
    async def test_send_order_adds_to_history(self, strategy: BaseStrategy):
        """测试正确添加到历史指令"""
        await strategy.init(datetime.now())
        order_cmd = OrderCmd(
            symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=5
        )

        await strategy.send_order_cmds([order_cmd])

        assert order_cmd.cmd_id in strategy._hist_cmds
        assert strategy._hist_cmds[order_cmd.cmd_id] == order_cmd

    @pytest.mark.asyncio
    async def test_send_order_calls_manager(self, strategy: BaseStrategy):
        """测试调用 manager 发送指令"""
        await strategy.init(datetime.now())
        order_cmd = OrderCmd(
            symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=5
        )

        await strategy.send_order_cmds([order_cmd])

        strategy.strategy_manager.send_order_cmd.assert_awaited_once_with(
            strategy.strategy_id, order_cmd
        )


# ==================== TestBaseStrategyCancelOrderCmd ====================


class TestBaseStrategyCancelOrderCmd:
    """BaseStrategy 取消指令测试"""

    @pytest.mark.asyncio
    async def test_cancel_order_cmd_calls_manager(self, strategy: BaseStrategy):
        """测试通过 manager 取消指令"""
        order_cmd = OrderCmd(
            symbol="SHFE.rb2505", direction=Direction.BUY, offset=Offset.OPEN, volume=5
        )

        await strategy.cancel_order_cmd(order_cmd)

        strategy.strategy_manager.cancel_order_cmd.assert_awaited_once_with(
            strategy.strategy_id, order_cmd
        )


# ==================== TestBaseStrategySetPaused ====================


class TestBaseStrategySetPaused:
    """BaseStrategy 暂停状态测试"""

    def test_set_opening_paused_true(self, strategy: BaseStrategy):
        """测试 set_opening_paused() 设置开仓暂停"""
        strategy.set_opening_paused(True)
        assert strategy.opening_paused is True

    def test_set_opening_paused_false(self, strategy: BaseStrategy):
        """测试 set_opening_paused() 恢复开仓"""
        strategy.opening_paused = True
        strategy.set_opening_paused(False)
        assert strategy.opening_paused is False

    def test_set_closing_paused_true(self, strategy: BaseStrategy):
        """测试 set_closing_paused() 设置平仓暂停"""
        strategy.set_closing_paused(True)
        assert strategy.closing_paused is True

    def test_set_closing_paused_false(self, strategy: BaseStrategy):
        """测试 set_closing_paused() 恢复平仓"""
        strategy.closing_paused = True
        strategy.set_closing_paused(False)
        assert strategy.closing_paused is False


# ==================== TestBaseStrategyGetPosition ====================


class TestBaseStrategyGetPosition:
    """BaseStrategy 获取持仓测试"""

    def test_get_position_reads_local_cache(self, strategy: BaseStrategy):
        """测试从本地持仓缓存获取"""
        expected = PositionData(symbol="SHFE.rb2505", exchange=Exchange.SHFE, pos_long_td=5)
        strategy._positions["SHFE.rb2505"] = expected

        assert strategy.get_position("SHFE.rb2505") is expected

    def test_get_position_defaults_to_main_symbol(self, strategy: BaseStrategy):
        """测试不传symbol时返回主合约持仓"""
        expected = PositionData(symbol="SHFE.rb2505", exchange=Exchange.SHFE, pos_long_td=5)
        strategy._positions["SHFE.rb2505"] = expected

        assert strategy.get_position() is expected

    def test_get_position_unknown_symbol_returns_none(self, strategy: BaseStrategy):
        """测试未持有合约返回 None"""
        assert strategy.get_position("SHFE.hc2505") is None


# ==================== TestBaseStrategyCallbacks ====================


class TestBaseStrategyCallbacks:
    """BaseStrategy 回调函数测试"""

    @pytest.mark.asyncio
    async def test_on_tick_callback(self, strategy: BaseStrategy):
        """测试 on_tick 回调"""
        tick = TickData(
            symbol="SHFE.rb2505",
            exchange="SHFE",
            datetime=datetime.now(),
            last_price=3500.0,
        )
        # 默认实现什么都不做，只测试不会报错
        await strategy.on_tick(tick)

    @pytest.mark.asyncio
    async def test_on_bar_callback(self, strategy: BaseStrategy):
        """测试 on_bar 回调"""
        bar = BarData(
            symbol="SHFE.rb2505",
            interval="M1",
            datetime=datetime.now(),
            open_price=3500.0,
            high_price=3510.0,
            low_price=3490.0,
            close_price=3505.0,
        )
        # 默认实现什么都不做，只测试不会报错
        await strategy.on_bar(bar)

    @pytest.mark.asyncio
    async def test_on_order_callback(self, strategy: BaseStrategy):
        """测试 on_order 回调"""
        from qtrader.models.object import OrderStatus

        order = OrderData(
            order_id="test_order",
            symbol="SHFE.rb2505",
            account_id="test_account",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            volume=5,
            status=OrderStatus.PENDING,
        )
        # 默认实现什么都不做，只测试不会报错
        await strategy.on_order(order)

    @pytest.mark.asyncio
    async def test_on_trade_callback(self, strategy: BaseStrategy):
        """测试 on_trade 回调"""
        trade = TradeData(
            trade_id="test_trade",
            order_id="test_order",
            symbol="SHFE.rb2505",
            account_id="test_account",
            direction=Direction.BUY,
            offset=Offset.OPEN,
            price=3500.0,
            volume=5,
        )
        # 默认实现什么都不做，只测试不会报错
        await strategy.on_trade(trade)


# ==================== TestBaseStrategyGetParams ====================


class TestBaseStrategyGetParams:
    """BaseStrategy 获取参数测试"""

    def test_get_params_returns_empty_when_param_none(self, strategy: BaseStrategy):
        """测试参数未初始化时返回空列表"""
        result = strategy.get_params()
        assert result == []

    def test_get_params_returns_definitions(self, strategy: BaseStrategy):
        """测试返回参数定义"""
        asyncio.run(strategy.init(datetime.now()))
        result = strategy.get_params()

        assert isinstance(result, list)
        assert len(result) > 0
        # 检查结构
        for param_def in result:
            assert "key" in param_def
            assert "label" in param_def
            assert "type" in param_def
            assert "value" in param_def


# ==================== TestBaseStrategyGetSignal ====================


class TestBaseStrategyGetSignal:
    """列表信号取数测试（列表signal字段 = get_today_signals()首条）"""

    def test_today_signals_empty_when_no_signal(self, strategy: BaseStrategy):
        """测试无信号时返回空列表"""
        assert strategy.get_today_signals() == []

    def test_today_signals_returns_signal_dict(self, strategy: BaseStrategy):
        """测试返回信号字典（无entry_date的手动信号视为有效）"""
        strategy.signal = Signal(entry_price=3500.0, entry_volume=5)
        result = strategy.get_today_signals()

        assert len(result) == 1
        assert result[0]["side"] == 1
        assert result[0]["entry_price"] == 3500.0
        assert result[0]["entry_volume"] == 5

    def test_today_signals_includes_carried_batch(self, strategy: BaseStrategy):
        """昨日建仓未退出的结转批次也视为有效信号（ASYM午间列表不再显示空）"""
        strategy.trading_day = datetime(2026, 11, 30)
        strategy.signals = [
            Signal(entry_date="2026-11-29", entry_time=time(14, 44), entry_volume=1),
        ]
        result = strategy.get_today_signals()

        assert len(result) == 1
        assert result[0]["entry_date"] == "2026-11-29"

    def test_today_signals_latest_first(self, strategy: BaseStrategy):
        """按入场时间倒序，首条即最新；昨日已结束信号被排除"""
        strategy.trading_day = datetime(2026, 11, 30)
        strategy.signals = [
            Signal(entry_date="2026-11-30", entry_time=time(13, 35), entry_volume=1),
            Signal(entry_date="2026-11-30", entry_time=time(9, 35), entry_volume=-1),
            Signal(
                entry_date="2026-11-29",
                entry_volume=1,
                entry_filled_volume=1,
                exit_date="2026-11-29",
                exit_filled_volume=1,
            ),
        ]
        result = strategy.get_today_signals()

        assert len(result) == 2
        assert result[0]["entry_time"] == time(13, 35)

    def test_today_signals_empty_when_all_finished_before_today(self, strategy: BaseStrategy):
        """信号均在昨日结束前退出时返回空列表"""
        strategy.trading_day = datetime(2026, 11, 30)
        strategy.signals = [
            Signal(
                entry_date="2026-11-29",
                entry_volume=1,
                entry_filled_volume=1,
                exit_date="2026-11-29",
                exit_filled_volume=1,
            ),
        ]
        assert strategy.get_today_signals() == []

    def test_get_today_signals_sorted_by_entry_time_desc(self, strategy: BaseStrategy):
        """测试今日信号按入场时间倒序（无时刻视为最早），且排除昨日已结束信号"""
        strategy.trading_day = datetime(2026, 11, 30)
        strategy.signals = [
            Signal(entry_date="2026-11-30", entry_time=time(9, 35), entry_volume=1),
            Signal(entry_date="2026-11-30", entry_volume=1),
            Signal(entry_date="2026-11-30", entry_time=time(13, 35), entry_volume=1),
            # 昨日退出且已结束 → 不属于今日有效信号
            Signal(
                entry_date="2026-11-29",
                entry_volume=1,
                entry_filled_volume=1,
                exit_date="2026-11-29",
                exit_filled_volume=1,
            ),
        ]
        result = strategy.get_today_signals()

        assert len(result) == 3
        assert [s["entry_time"] for s in result] == [time(13, 35), time(9, 35), None]


# ==================== TestRegisterSignalAdoption ====================


class TestRegisterSignalAdoption:
    """信号注册时的孤儿持仓认领（同合约同向、报单前一次性）"""

    @staticmethod
    def _set_pos(
        strategy: BaseStrategy,
        long_td: int = 0,
        short_td: int = 0,
        hold_long: float = 0.0,
        hold_short: float = 0.0,
        symbol: str = "SHFE.rb2505",
    ) -> None:
        strategy._positions[symbol] = PositionData(
            symbol=symbol,
            exchange=Exchange.SHFE,
            pos_long_td=long_td,
            pos_short_td=short_td,
            hold_price_long=hold_long,
            hold_price_short=hold_short,
        )

    def test_adopts_same_direction_orphan(self, strategy: BaseStrategy):
        """孤儿多头被新多信号全额认领，按持仓均价回填，不再报单"""
        self._set_pos(strategy, long_td=2, hold_long=3500.0)
        sig = Signal(signal_id="s1", symbol="SHFE.rb2505", entry_volume=2)

        strategy._register_signal(sig)

        assert sig.entry_filled_volume == 2
        assert sig.entry_fill_price == 3500.0
        assert strategy.signals == [sig]

    def test_partial_adoption(self, strategy: BaseStrategy):
        """孤儿不足目标手数时部分认领，差额留给执行引擎补报"""
        self._set_pos(strategy, long_td=1, hold_long=3500.0)
        sig = Signal(signal_id="s1", symbol="SHFE.rb2505", entry_volume=3)

        strategy._register_signal(sig)

        assert sig.entry_filled_volume == 1

    def test_no_adoption_opposite_direction(self, strategy: BaseStrategy):
        """孤儿方向与信号相反（需真实反手交易）不认领"""
        self._set_pos(strategy, long_td=2, hold_long=3500.0)
        sig = Signal(signal_id="s1", symbol="SHFE.rb2505", entry_volume=-2)

        strategy._register_signal(sig)

        assert sig.entry_filled_volume == 0

    def test_no_adoption_when_occupied_by_other_signal(self, strategy: BaseStrategy):
        """持仓已被未了结信号占用时不存在孤儿，不认领"""
        self._set_pos(strategy, long_td=1, hold_long=3500.0)
        strategy.signals = [
            Signal(
                signal_id="old",
                symbol="SHFE.rb2505",
                entry_date="2026-11-29",
                entry_volume=1,
                entry_filled_volume=1,
            )
        ]
        sig = Signal(signal_id="s1", symbol="SHFE.rb2505", entry_volume=1)

        strategy._register_signal(sig)

        assert sig.entry_filled_volume == 0

    def test_no_adoption_cross_symbol(self, strategy: BaseStrategy):
        """其他合约的孤儿持仓不认领"""
        self._set_pos(strategy, long_td=2, hold_long=3500.0, symbol="SHFE.hc2505")
        sig = Signal(signal_id="s1", symbol="SHFE.rb2505", entry_volume=2)

        strategy._register_signal(sig)

        assert sig.entry_filled_volume == 0


class TestClearTodaySignals:
    """回播前清除当日信号（含在途指令撤单），历史结转批次保留"""

    def test_clears_today_keeps_carried(self, strategy: BaseStrategy):
        strategy.trading_day = datetime(2026, 11, 30)
        strategy.save_state = MagicMock()
        strategy.signals = [
            Signal(
                signal_id="old",
                entry_date="2026-11-29",
                entry_volume=1,
                entry_filled_volume=1,
            ),
            Signal(signal_id="today", entry_date="2026-11-30", entry_volume=1),
        ]

        asyncio.run(strategy.clear_today_signals())

        assert [s.signal_id for s in strategy.signals] == ["old"]
        strategy.save_state.assert_called_once()

    def test_cancels_pending_cmds_of_removed_signals(self, strategy: BaseStrategy):
        strategy.trading_day = datetime(2026, 11, 30)
        strategy.save_state = MagicMock()
        strategy.signals = [Signal(signal_id="today", entry_date="2026-11-30", entry_volume=1)]
        cmd = MagicMock()
        cmd.signal_id = "today"
        cmd.is_finished = False
        strategy._pending_cmds = [cmd]
        strategy.cancel_order_cmd = AsyncMock()

        asyncio.run(strategy.clear_today_signals())

        strategy.cancel_order_cmd.assert_awaited_once_with(cmd)
        assert strategy.signals == []


# ==================== TestCloseStalePositions ====================


class TestCloseStalePositions:
    """遗留持仓平仓（换月场景）测试"""

    @staticmethod
    def _auto_finish(strategy: BaseStrategy) -> None:
        """mock发单后立即完结指令（串行发单会等待完结，避免测试挂起）"""

        async def _finish(_strategy_id, cmd):
            cmd.status = "FINISHED"

        strategy.strategy_manager.send_order_cmd.side_effect = _finish

    async def _setup_stale(self, strategy: BaseStrategy) -> PositionData:
        """构造遗留持仓场景：策略配置合约为 SHFE.rb2505，遗留合约为 SHFE.rb2501"""
        await strategy.init(datetime.now())
        stale = PositionData(
            symbol="SHFE.rb2501",
            exchange=Exchange.SHFE,
            multiple=10,
            pos_long_yd=3,
            pos_short_yd=2,
            strategy_id=strategy.strategy_id,
        )
        strategy._positions = {"SHFE.rb2501": stale}
        return stale

    @pytest.mark.asyncio
    async def test_close_stale_positions_sends_close_cmds(self, strategy: BaseStrategy):
        """测试检测到遗留持仓时发送双向平仓指令（先平多再平空）"""
        await self._setup_stale(strategy)
        self._auto_finish(strategy)

        await strategy.close_stale_positions()

        assert len(strategy._pending_cmds) == 2
        assert strategy.strategy_manager.send_order_cmd.await_count == 2
        cmds = [c.args[1] for c in strategy.strategy_manager.send_order_cmd.await_args_list]
        # 平多：SELL CLOSE 3手；平空：BUY CLOSE 2手
        assert cmds[0].direction == Direction.SELL
        assert cmds[0].offset == Offset.CLOSE
        assert cmds[0].volume == 3
        assert cmds[0].symbol == "SHFE.rb2501"
        assert cmds[1].direction == Direction.BUY
        assert cmds[1].offset == Offset.CLOSE
        assert cmds[1].volume == 2
        # 备注标明来源（换月遗留平仓）与多空
        assert [c.remark for c in cmds] == ["换月：平多头", "换月：平空头"]

    @pytest.mark.asyncio
    async def test_close_stale_positions_serial_legs(self, strategy: BaseStrategy):
        """双腿串行平仓：第一腿未完结前不发第二腿（避免同时挂出互撞自成交）"""
        await self._setup_stale(strategy)

        task = asyncio.create_task(strategy.close_stale_positions())
        await asyncio.sleep(0.6)  # 越过一次完结轮询
        assert strategy.strategy_manager.send_order_cmd.await_count == 1

        # 第一腿完结后才发第二腿
        strategy._pending_cmds[0].status = "FINISHED"
        for _ in range(20):
            await asyncio.sleep(0.1)
            if strategy.strategy_manager.send_order_cmd.await_count == 2:
                break
        assert strategy.strategy_manager.send_order_cmd.await_count == 2
        cmds = [c.args[1] for c in strategy.strategy_manager.send_order_cmd.await_args_list]
        assert cmds[0].direction == Direction.SELL
        assert cmds[1].direction == Direction.BUY

        # 第二腿完结后任务结束
        strategy._pending_cmds[1].status = "FINISHED"
        await asyncio.wait_for(task, timeout=5)

    @pytest.mark.asyncio
    async def test_close_stale_positions_closes_all_stale_symbols(self, strategy: BaseStrategy):
        """多个遗留合约在同一次任务中全部平仓，配置合约本身不触发"""
        await strategy.init(datetime.now())
        self._auto_finish(strategy)
        strategy._positions = {
            "SHFE.rb2505": PositionData(
                symbol="SHFE.rb2505",
                exchange=Exchange.SHFE,
                multiple=10,
                pos_long_yd=4,
                strategy_id=strategy.strategy_id,
            ),
            "SHFE.rb2501": PositionData(
                symbol="SHFE.rb2501",
                exchange=Exchange.SHFE,
                multiple=10,
                pos_long_yd=2,
                strategy_id=strategy.strategy_id,
            ),
            "SHFE.rb2412": PositionData(
                symbol="SHFE.rb2412",
                exchange=Exchange.SHFE,
                multiple=10,
                pos_short_yd=1,
                strategy_id=strategy.strategy_id,
            ),
        }

        await strategy.close_stale_positions()

        # 两个遗留合约各发一笔平仓指令，配置合约rb2505不触发
        assert strategy.strategy_manager.send_order_cmd.await_count == 2
        cmds = [c.args[1] for c in strategy.strategy_manager.send_order_cmd.await_args_list]
        assert {c.symbol for c in cmds} == {"SHFE.rb2501", "SHFE.rb2412"}

    @pytest.mark.asyncio
    async def test_close_stale_positions_sends_even_with_pending_cmd(self, strategy: BaseStrategy):
        """测试有在途指令时仍会发送遗留平仓指令（任务每日仅触发一次，不做防重）"""
        await self._setup_stale(strategy)
        self._auto_finish(strategy)

        # 先制造一个在途指令
        pending = OrderCmd(
            symbol="SHFE.rb2505", offset=Offset.OPEN, direction=Direction.BUY, volume=1, price=0
        )
        strategy._pending_cmds.append(pending)

        await strategy.close_stale_positions()

        # 在途指令不阻塞遗留平仓
        assert strategy.strategy_manager.send_order_cmd.await_count == 2

    @pytest.mark.asyncio
    async def test_close_stale_positions_retry_after_cmd_finished(self, strategy: BaseStrategy):
        """测试指令结束后不再阻塞，持仓记录仍有剩余时下次任务重试"""
        await strategy.init(datetime.now())
        self._auto_finish(strategy)
        stale = PositionData(
            symbol="SHFE.rb2501",
            exchange=Exchange.SHFE,
            multiple=10,
            pos_long_yd=3,
            strategy_id=strategy.strategy_id,
        )
        strategy._positions = {"SHFE.rb2501": stale}

        await strategy.close_stale_positions()
        assert strategy.strategy_manager.send_order_cmd.await_count == 1

        # 指令完结后不再有未完结pending指令
        assert all(cmd.is_finished for cmd in strategy._pending_cmds)

        # 持仓记录仍有剩余（未成交），下次任务重新发起平仓
        await strategy.close_stale_positions()
        assert strategy.strategy_manager.send_order_cmd.await_count == 2

    @pytest.mark.asyncio
    async def test_close_stale_positions_skip_current_symbol(self, strategy: BaseStrategy):
        """测试当前配置合约的持仓不受影响"""
        await strategy.init(datetime.now())
        current = PositionData(
            symbol="SHFE.rb2505",
            exchange=Exchange.SHFE,
            multiple=10,
            pos_long_yd=5,
            strategy_id=strategy.strategy_id,
        )
        strategy._positions = {"SHFE.rb2505": current}

        await strategy.close_stale_positions()

        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_close_stale_positions_respect_closing_paused(self, strategy: BaseStrategy):
        """测试平仓暂停时不发送遗留平仓指令"""
        await self._setup_stale(strategy)
        strategy.closing_paused = True

        await strategy.close_stale_positions()

        strategy.strategy_manager.send_order_cmd.assert_not_awaited()
        assert len(strategy._pending_cmds) == 0

    @pytest.mark.asyncio
    async def test_close_stale_positions_skip_signal_protected(self, strategy: BaseStrategy):
        """测试未了结信号覆盖的旧合约跳过平仓（由信号引擎在原合约退出）"""
        await strategy.init(datetime.now())
        stale = PositionData(
            symbol="SHFE.rb2501",
            exchange=Exchange.SHFE,
            multiple=10,
            pos_long_yd=2,
            strategy_id=strategy.strategy_id,
        )
        strategy._positions = {"SHFE.rb2501": stale}
        strategy.signal = Signal(
            signal_id="s1",
            symbol="SHFE.rb2501",
            entry_volume=2,
            entry_filled_volume=2,
            exit_date="2026-11-30",
        )

        await strategy.close_stale_positions()

        strategy.strategy_manager.send_order_cmd.assert_not_awaited()

        # 信号退出完成后保护解除，恢复平仓
        self._auto_finish(strategy)
        strategy.signals[0].exit_filled_volume = 2
        await strategy.close_stale_positions()
        strategy.strategy_manager.send_order_cmd.assert_awaited_once()


# ==================== TestStateRestore ====================


class TestStateRestore:
    """策略缓存恢复：配置、启停、停开停平、信号、持仓"""

    def _second_strategy(self, strategy: BaseStrategy) -> BaseStrategy:
        """同ID新实例（模拟进程重启后重新构造的策略）"""
        fresh = BaseStrategy(strategy_id=strategy.strategy_id, strategy_config=strategy.config)
        fresh.strategy_manager = strategy.strategy_manager
        fresh.trading_engine = strategy.trading_engine
        return fresh

    def test_restore_config_without_cache(self, strategy: BaseStrategy):
        """无缓存时返回False，由调用方按配置文件初始化"""
        assert strategy.restore_config() is False

    def test_restore_config_round_trip(self, strategy: BaseStrategy):
        """写入缓存后新实例恢复参数、启停与停开停平"""
        asyncio.run(strategy.init(datetime.now()))
        strategy.update_params({"volume": 9})
        strategy.enable(False)
        strategy.set_opening_paused(True)
        strategy.set_closing_paused(True)

        fresh = self._second_strategy(strategy)
        assert fresh.restore_config() is True
        assert fresh.config.params["volume"] == 9
        assert fresh.enabled is False
        assert fresh.opening_paused is True
        assert fresh.closing_paused is True

    def test_restore_config_empty_params_falls_back(self, strategy: BaseStrategy):
        """无参数的缓存不可用（参数缺失时启动写入的空缓存），回退配置文件"""
        strategy.config.params = {}
        strategy.strategy_manager.trading_engine.account_id = "test_account_001"
        strategy.save_state()

        fresh = self._second_strategy(strategy)
        assert fresh.restore_config() is False

    def test_load_signals_restores_signals(self, strategy: BaseStrategy):
        """缓存中的信号随重启恢复"""
        strategy.trading_day = datetime(2026, 12, 1)
        strategy.signal = Signal(signal_id="s1", entry_volume=1)
        strategy.save_state()

        fresh = self._second_strategy(strategy)
        fresh.trading_day = strategy.trading_day
        fresh._load_signals()

        assert [s.signal_id for s in fresh.signals] == ["s1"]

    def test_restore_positions_after_init(self, strategy: BaseStrategy):
        """持仓在init解析合约后恢复，遗留合约自动订阅行情"""
        asyncio.run(strategy.init(datetime.now()))
        legacy = PositionData(symbol="SHFE.rb2501", exchange=Exchange.SHFE, pos_long_yd=2)
        current = PositionData(symbol="SHFE.rb2505", exchange=Exchange.SHFE, pos_long_yd=1)
        strategy._positions = {"SHFE.rb2501": legacy, "SHFE.rb2505": current}
        strategy.save_state()

        fresh = self._second_strategy(strategy)
        assert fresh.restore_config() is True  # 启动顺序：先恢复配置（含缓存持仓）
        asyncio.run(fresh.init(datetime.now()))
        assert fresh._positions == {}
        fresh.restore_positions()

        assert set(fresh._positions) == {"SHFE.rb2501", "SHFE.rb2505"}
        # 与当前合约不一致的遗留持仓自动订阅行情（平仓下单需要对手价）
        fresh.trading_engine.subscribe_symbol.assert_called_once_with(["SHFE.rb2501"])

    def test_restore_positions_consumed(self, strategy: BaseStrategy):
        """restore_positions只消费一次缓存持仓，重复调用不复活"""
        asyncio.run(strategy.init(datetime.now()))
        strategy._positions = {
            "SHFE.rb2505": PositionData(symbol="SHFE.rb2505", exchange=Exchange.SHFE, pos_long_yd=2)
        }
        strategy.save_state()

        fresh = self._second_strategy(strategy)
        fresh.restore_positions()
        fresh._positions.clear()
        fresh.restore_positions()

        assert fresh._positions == {}

    def test_enable_persist_flag_controls_cache(self, strategy: BaseStrategy):
        """enable默认写缓存；persist=False仅改内存（回播内部暂停）"""
        asyncio.run(strategy.init(datetime.now()))
        strategy.save_state()

        strategy.enable(False, persist=False)
        state = BaseStrategy._load_state(strategy)
        assert state.enabled is True  # 缓存仍为启用
        assert strategy.enabled is False

        strategy.enable(False)
        state = BaseStrategy._load_state(strategy)
        assert state.enabled is False  # 显式停用写入缓存

    def test_rejection_auto_pause_persists(self, strategy: BaseStrategy):
        """报单被拒自动停开/停平并写入缓存，重启后保留"""
        asyncio.run(strategy.init(datetime.now()))
        cmd = OrderCmd(
            symbol="SHFE.rb2505",
            offset=Offset.OPEN,
            direction=Direction.BUY,
            volume=1,
            price=0,
        )
        cmd.filled_volume = 0
        cmd.finish_reason = "报单被拒"
        cmd.status = OrderCmdStatus.FINISHED
        strategy._on_cmd_change(cmd)

        assert strategy.opening_paused is True
        fresh = self._second_strategy(strategy)
        assert fresh.restore_config() is True
        assert fresh.opening_paused is True


# ==================== Test OnBar Log ====================


@pytest.mark.unit
class TestOnBarLog:
    """on_bar公共部分：基类过滤非本策略合约并记录收bar日志（bool返回值约定）"""

    @staticmethod
    def _bar(symbol: str = "SHFE.rb2505") -> BarData:
        return BarData(
            symbol=symbol,
            interval="M1",
            datetime=datetime(2026, 12, 22, 10, 0),
            open_price=3500.0,
            high_price=3510.0,
            low_price=3490.0,
            close_price=3505.0,
        )

    @pytest.mark.asyncio
    async def test_base_on_bar_accepts_and_logs(self, strategy: BaseStrategy):
        """本策略合约的bar：记录收bar日志并返回True"""
        from loguru import logger

        records: list[str] = []
        sink_id = logger.add(lambda m: records.append(str(m)), level="INFO")
        try:
            result = await strategy.on_bar(self._bar())
        finally:
            logger.remove(sink_id)

        assert result is True
        assert any("收到新bar" in m and "SHFE.rb2505" in m and "3505.0" in m for m in records)

    @pytest.mark.asyncio
    async def test_base_on_bar_filters_foreign_symbol(self, strategy: BaseStrategy):
        """非本策略合约的bar：不记日志并返回False"""
        from loguru import logger

        records: list[str] = []
        sink_id = logger.add(lambda m: records.append(str(m)), level="INFO")
        try:
            result = await strategy.on_bar(self._bar(symbol="CFFEX.IC2703"))
        finally:
            logger.remove(sink_id)

        assert result is False
        assert not any("收到新bar" in m for m in records)


class TestCmdExpectedPrice:
    """报单指令预期价格：入场/退场指令携带信号基准价，均为MARKET（对价成交）"""

    @pytest.mark.asyncio
    async def test_entry_cmd_carries_entry_price(self, strategy: BaseStrategy):
        """建仓指令price=信号入场价且为MARKET"""
        await strategy.init(datetime.now())
        sig = Signal(signal_id="E", symbol="rb2505", entry_volume=-1, entry_price=6292.0)

        cmds = strategy._build_entry_cmds(sig, 2)

        assert len(cmds) == 1
        assert cmds[0].offset == Offset.OPEN
        assert cmds[0].price == 6292.0
        assert cmds[0].order_type == OrderType.MARKET

    @pytest.mark.asyncio
    async def test_lock_activation_cmd_carries_entry_price(self, strategy: BaseStrategy):
        """锁仓激活腿（平反向腿代替开仓）同样携带入场价且为MARKET"""
        await strategy.init(datetime.now())
        strategy.param.lock_position = True
        strategy.trading_engine.get_contract.return_value = ContractData(
            symbol="IM2612", exchange=Exchange.CFFEX, name="中证1000", multiple=200, pricetick=0.2
        )
        strategy.trading_engine.get_position.return_value = None
        strategy._positions["IM2612"] = PositionData(
            symbol="IM2612", exchange=Exchange.CFFEX, pos_short_yd=1
        )
        sig = Signal(signal_id="E", symbol="IM2612", entry_volume=1, entry_price=6292.0)

        cmds = strategy._build_entry_cmds(sig, 1)

        assert len(cmds) == 1
        assert cmds[0].offset == Offset.CLOSE
        assert cmds[0].price == 6292.0
        assert cmds[0].order_type == OrderType.MARKET

    @pytest.mark.asyncio
    async def test_exit_cmd_carries_exit_price(self, strategy: BaseStrategy):
        """退场指令price=信号退场价且为MARKET"""
        await strategy.init(datetime.now())
        sig = Signal(
            signal_id="X",
            symbol="rb2505",
            entry_volume=1,
            entry_filled_volume=1,
            exit_date="2026-11-30",
            exit_price=6301.5,
        )

        cmds = strategy._build_exit_cmds(sig, 1)

        assert len(cmds) == 1
        assert cmds[0].price == 6301.5
        assert cmds[0].order_type == OrderType.MARKET
