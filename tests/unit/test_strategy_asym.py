"""
ASYM 股指择时策略单元测试

覆盖信号计算（ASYM公式、品种阈值、等于阈值不触发、早盘低于110根不出信号、
110根以上按已有数据判定）
与14:45换仓制验收场景：同向零交易、反向换仓、无信号退出、
周末/节假日顺延、换月强制迁移、缺失旧合约退出价。
"""

import asyncio
import math
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from qtrader.models.object import BarData, Direction, Exchange, Offset
from qtrader.trader.order_cmd import OrderCmd, OrderCmdStatus
from qtrader.trader.strategy.base_strategy import BaseStrategy
from qtrader.trader.strategy.strategy_asym import (
    MIN_MORNING_BARS,
    MORNING_BARS,
    AsymStrategy,
    asym_side,
)

DAY1 = datetime(2026, 11, 23)  # 周一
DAY2 = datetime(2026, 11, 24)  # 周二
DAY3 = datetime(2026, 11, 25)  # 周三
FRIDAY = datetime(2026, 11, 20)  # 周五
MONDAY = datetime(2026, 11, 23)  # 周一


def make_bar(
    dt: datetime,
    open_: float,
    high: float | None = None,
    low: float | None = None,
    close: float | None = None,
    symbol: str = "IC2612",
) -> BarData:
    return BarData(
        symbol=symbol,
        interval="M1",
        datetime=dt,
        open_price=open_,
        high_price=high if high is not None else open_,
        low_price=low if low is not None else open_,
        close_price=close if close is not None else open_,
        volume=1.0,
    )


@pytest.fixture
def strategy(monkeypatch: pytest.MonkeyPatch) -> AsymStrategy:
    """IC策略实例：策略缓存读写替换为空操作，下单走mock"""

    def _noop(self: AsymStrategy) -> None:
        pass

    monkeypatch.setattr(AsymStrategy, "_load_signals", _noop)
    monkeypatch.setattr(AsymStrategy, "save_state", _noop)

    config = MagicMock()
    config.bar = "M1"
    config.params = {"symbol": "IC2612", "volume": 1}
    s = AsymStrategy("asym_ic", config)

    engine = MagicMock()
    engine.account_id = "TEST"
    engine.quotes = {}
    engine.std_symbol = MagicMock(side_effect=lambda s: s)
    # 账户级持仓默认无（当日今仓为0，退出直接平仓平昨）
    engine.get_position = MagicMock(return_value=None)
    contract = MagicMock()
    contract.exchange = Exchange.CFFEX
    contract.multiple = 200
    engine.get_contract = MagicMock(return_value=contract)

    sm = MagicMock()
    sm.send_order_cmd = AsyncMock()
    sm.cancel_order_cmd = AsyncMock()
    sm.trading_engine = engine
    s.strategy_manager = sm
    s.trading_engine = engine
    return s


def feed(
    strategy: AsymStrategy,
    dt: datetime,
    open_: float,
    high: float | None = None,
    low: float | None = None,
    close: float | None = None,
    symbol: str = "IC2612",
) -> None:
    asyncio.run(strategy.on_bar(make_bar(dt, open_, high, low, close, symbol)))


def start_day(strategy: AsymStrategy, day: datetime) -> None:
    asyncio.run(strategy.init(day))


def feed_morning(
    strategy: AsymStrategy, day: datetime, o: float, h: float, low: float, symbol: str = "IC2612"
) -> None:
    """喂早盘120根M1：首根开盘o，中间一根冲高h、一根探底low"""
    start = day.replace(hour=9, minute=30)
    for i in range(MORNING_BARS):
        dt = start + timedelta(minutes=i)
        high = h if i == 60 else o
        bar_low = low if i == 61 else o
        feed(strategy, dt, o, high=high, low=bar_low, symbol=symbol)


def feed_long_morning(strategy: AsymStrategy, day: datetime, symbol: str = "IC2612") -> None:
    """IC做多信号早盘：ASYM≈+0.005 > +0.004"""
    o = 6000.0
    feed_morning(strategy, day, o, o * math.exp(0.005), o, symbol)


def feed_short_morning(strategy: AsymStrategy, day: datetime, symbol: str = "IC2612") -> None:
    """IC做空信号早盘：ASYM≈-0.007 < -0.006"""
    o = 6000.0
    feed_morning(strategy, day, o, o, o * math.exp(-0.007), symbol)


def feed_flat_morning(strategy: AsymStrategy, day: datetime, symbol: str = "IC2612") -> None:
    """无信号早盘：ASYM=0"""
    feed_morning(strategy, day, 6000.0, 6000.0, 6000.0, symbol)


def feed_roll_bar(
    strategy: AsymStrategy, day: datetime, symbol: str = "IC2612", price: float = 6000.0
) -> None:
    """14:44 bar（收盘即14:45时点）触发换仓"""
    feed(strategy, day.replace(hour=14, minute=44), price, symbol=symbol)


def sent_cmds(strategy: AsymStrategy) -> list[OrderCmd]:
    """已发出的报单指令"""
    return [c.args[1] for c in strategy.strategy_manager.send_order_cmd.call_args_list]


def clear_cmds(strategy: AsymStrategy) -> None:
    strategy.strategy_manager.send_order_cmd.reset_mock()


def fill(strategy: AsymStrategy, cmd: OrderCmd, price: float) -> None:
    """模拟指令全部成交并触发完成回调"""
    cmd.filled_volume = cmd.volume
    cmd.filled_price = price
    cmd.status = OrderCmdStatus.FINISHED
    strategy._on_cmd_change(cmd)


def pos_net(strategy: AsymStrategy, symbol: str) -> int:
    p = strategy.get_position(symbol)
    return (p.pos_long - p.pos_short) if p else 0


@pytest.mark.unit
class TestAsymSignal:
    """信号计算"""

    def test_strict_threshold_boundary(self):
        """等于阈值不新增批次（严格大于/小于）"""
        assert asym_side(0.004, 0.004, 0.006) == 0
        assert asym_side(0.0041, 0.004, 0.006) == 1
        assert asym_side(-0.006, 0.004, 0.006) == 0
        assert asym_side(-0.0061, 0.004, 0.006) == -1

    def test_variety_default_thresholds(self, strategy: AsymStrategy):
        start_day(strategy, DAY1)
        assert (strategy._long_thr, strategy._short_thr) == (0.004, 0.006)

        strategy.update_params({"symbol": "IM2612"})
        start_day(strategy, DAY1)
        assert (strategy._long_thr, strategy._short_thr) == (0.006, 0.008)

    def test_param_overrides_thresholds(self, monkeypatch: pytest.MonkeyPatch):
        def _noop(self: AsymStrategy) -> None:
            pass

        monkeypatch.setattr(AsymStrategy, "_load_signals", _noop)
        monkeypatch.setattr(AsymStrategy, "save_state", _noop)
        config = MagicMock()
        config.bar = "M1"
        config.params = {"symbol": "IC2612", "asym_long_thr": 0.001, "asym_short_thr": 0.002}
        s = AsymStrategy("asym_ic2", config)
        start_day(s, DAY1)
        assert (s._long_thr, s._short_thr) == (0.001, 0.002)

    def test_asym_formula(self, strategy: AsymStrategy):
        """ASYM = ln(H/O) + ln(L/O)，O为首根开盘"""
        start_day(strategy, DAY1)
        o = 6000.0
        h, low = 6030.0, 5970.0
        feed_morning(strategy, DAY1, o, h, low)
        expected = math.log(h / o) + math.log(low / o)
        assert strategy._today_asym == pytest.approx(expected)
        # IC阈值+0.004/-0.006，该值在区间内无信号
        assert strategy._today_signal == 0

    def test_init_resolves_main_contract_symbol(
        self, strategy: AsymStrategy, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        """参数symbol为主力连续代码（IC999）时，init按切换表解析为实际合约并回写参数"""
        table = tmp_path / "main_contract.csv"
        table.write_text(
            "variety,trading_day,main_contract\nIC,2026-11-20,IC2612\n",
            encoding="utf-8",
        )

        class _FakeLoader:
            def main_contract_table_path(self):
                return table

        monkeypatch.setattr(
            "qtrader.utils.symbol_resolver.get_config_loader", lambda: _FakeLoader()
        )
        strategy.config.params["symbol"] = "IC999"
        start_day(strategy, DAY1)
        assert strategy.symbol == "IC2612"
        # 参数改写为实际合约（连续代码仅保留在配置文件yaml_params快照，重载时重新查表）
        assert strategy.param.symbol == "IC2612"
        assert strategy.config.params["symbol"] == "IC2612"

    def test_init_rejects_unresolvable_symbol(
        self, strategy: AsymStrategy, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        """切换表不可用（如旧版中文表头）时连续代码解析失败，init拒绝"""
        table = tmp_path / "main_contract.csv"
        table.write_text("品种,交易日,主力合约\nIC,2026-11-20,IC2612\n", encoding="utf-8")

        class _FakeLoader:
            def main_contract_table_path(self):
                return table

        monkeypatch.setattr(
            "qtrader.utils.symbol_resolver.get_config_loader", lambda: _FakeLoader()
        )
        strategy.config.params["symbol"] = "IC999"
        start_day(strategy, DAY1)
        assert strategy.enabled is False
        assert strategy.symbol == "IC2612"  # 保持构造时的原合约，未被未解析的连续代码覆盖

    def test_long_and_short_signal(self, strategy: AsymStrategy):
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        assert strategy._today_signal == 1

        start_day(strategy, DAY1)
        feed_short_morning(strategy, DAY1)
        assert strategy._today_signal == -1

    def test_insufficient_morning_blocks(self, strategy: AsymStrategy):
        """早盘低于110根不新增批次"""
        start_day(strategy, DAY1)
        start = DAY1.replace(hour=9, minute=30)
        for i in range(MIN_MORNING_BARS - 10):
            feed(strategy, start + timedelta(minutes=i), 6000.0, high=6030.0)
        feed_roll_bar(strategy, DAY1)
        assert strategy._today_signal == 0
        assert sent_cmds(strategy) == []

    def test_partial_morning_passes(self, strategy: AsymStrategy):
        """早盘110~119根校验通过，按已有数据判定"""
        start_day(strategy, DAY1)
        start = DAY1.replace(hour=9, minute=30)
        for i in range(MIN_MORNING_BARS + 5):
            feed(strategy, start + timedelta(minutes=i), 6000.0, high=6030.0)
        feed_roll_bar(strategy, DAY1)
        # O=6000 H=6030 L=6000 → ASYM=ln(6030/6000)≈+0.004988 > +0.004 → 做多
        assert strategy._today_signal == 1
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1
        assert (cmds[0].symbol, cmds[0].direction, cmds[0].offset, cmds[0].volume) == (
            "IC2612",
            Direction.BUY,
            Offset.OPEN,
            1,
        )


@pytest.mark.unit
class TestAcceptanceScenarios:
    """14:45换仓制验收场景"""

    def test_scenario1_same_direction_no_trade(self, strategy: AsymStrategy):
        """场景1 同向纸面换仓：旧批次按换仓基准价纸面退出、新批次同价入场，台账对倒零交易"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1
        assert (cmds[0].symbol, cmds[0].direction, cmds[0].offset, cmds[0].volume) == (
            "IC2612",
            Direction.BUY,
            Offset.OPEN,
            1,
        )
        fill(strategy, cmds[0], 6000.0)
        assert pos_net(strategy, "IC2612") == 1

        # 次日同向信号：14:45纸面换仓——旧批次退出+新批次入场，零交易
        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_long_morning(strategy, DAY2)
        roll_price = 6100.0
        feed_roll_bar(strategy, DAY2, price=roll_price)
        assert sent_cmds(strategy) == []
        assert pos_net(strategy, "IC2612") == 1
        signals = strategy.get_signals()
        assert len(signals) == 2
        old, new = signals
        # 旧批次：纸面退出，盈亏=旧入价与新入价（换仓基准价）之差
        assert old["exit_date"] == "2026-11-24"
        assert "同向换仓" in old["exit_reason"]
        assert old["exit_filled_volume"] == 1
        assert old["exit_fill_price"] == roll_price
        # 新批次：同价入场即建仓完成
        assert new["entry_date"] == "2026-11-24"
        assert new["entry_filled_volume"] == 1
        assert new["entry_fill_price"] == roll_price
        assert new["exit_date"] == ""

        # 第三日同向：再次纸面换仓，仍零交易
        start_day(strategy, DAY3)
        clear_cmds(strategy)
        feed_long_morning(strategy, DAY3)
        feed_roll_bar(strategy, DAY3, price=6200.0)
        assert sent_cmds(strategy) == []
        signals = strategy.get_signals()
        assert len(signals) == 3
        assert signals[1]["exit_date"] == "2026-11-25"
        assert "同向换仓" in signals[1]["exit_reason"]
        assert signals[2]["entry_date"] == "2026-11-25"
        assert signals[2]["entry_filled_volume"] == 1

    def test_scenario2_reverse_roll(self, strategy: AsymStrategy):
        """场景2 反向换仓：入场先开新空，退出直接平旧多（平昨），净仓翻转（空1）"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_short_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 2
        # 先入场：开空新批次
        assert (cmds[0].direction, cmds[0].offset, cmds[0].symbol) == (
            Direction.SELL,
            Offset.OPEN,
            "IC2612",
        )
        # 后退出：旧多批直接平仓（昨仓平昨，不触平今）
        assert (cmds[1].direction, cmds[1].offset, cmds[1].symbol) == (
            Direction.SELL,
            Offset.CLOSE,
            "IC2612",
        )
        fill(strategy, cmds[0], 6000.0)
        fill(strategy, cmds[1], 5990.0)
        assert pos_net(strategy, "IC2612") == -1
        p = strategy.get_position("IC2612")
        assert (p.pos_long, p.pos_short) == (0, 1)  # 纯空头，无锁对子

        signals = strategy.get_signals()
        assert signals[0]["exit_date"] == "2026-11-24"
        assert "方向反转" in signals[0]["exit_reason"]
        assert signals[1]["exit_date"] == ""  # 新空批持有中

    def test_scenario3_no_signal_exit(self, strategy: AsymStrategy):
        """场景3 无信号退出：当日不建仓，存量批次直接平仓（平昨）空仓"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_flat_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1
        assert (cmds[0].direction, cmds[0].offset) == (Direction.SELL, Offset.CLOSE)
        sig = strategy.get_signals()[0]
        assert sig["exit_date"] == "2026-11-24"
        assert "无信号" in sig["exit_reason"]
        fill(strategy, cmds[0], 6010.0)
        p = strategy.get_position("IC2612")
        assert (p.pos_long, p.pos_short) == (0, 0)  # 真平仓空仓，无锁对子残留

    def test_scenario4_weekend_postpone(self, strategy: AsymStrategy):
        """场景4 周末顺延：周五建仓当日不换仓，周一无信号换仓退出"""
        start_day(strategy, FRIDAY)
        feed_long_morning(strategy, FRIDAY)
        feed_roll_bar(strategy, FRIDAY)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)
        # 周五当天换仓bar不退出当日批次（结转批次仅含建仓日早于今日的）
        assert len(sent_cmds(strategy)) == 1

        # 下一交易日（周一）无信号：换仓退出（直接平仓平昨）
        start_day(strategy, MONDAY)
        clear_cmds(strategy)
        feed_flat_morning(strategy, MONDAY)
        feed_roll_bar(strategy, MONDAY)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1 and cmds[0].offset == Offset.CLOSE
        batch = strategy.get_signals()[0]
        assert batch["exit_date"] == "2026-11-23"

    def test_scenario5_rollover_forced_migration(self, strategy: AsymStrategy):
        """场景5 换月强制迁移：同向信号也平旧合约批次，新合约开同向批次"""
        strategy.config.params["symbol"] = "IC2611"
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1, symbol="IC2611")
        feed_roll_bar(strategy, DAY1, symbol="IC2611")
        fill(strategy, sent_cmds(strategy)[0], 6000.0)
        assert pos_net(strategy, "IC2611") == 1

        # 次日换月：主力切换IC2612，同向做多信号——老合约批次强制迁移
        strategy.update_params({"symbol": "IC2612"})
        strategy.trading_engine.quotes["IC2611"] = MagicMock(last_price=5900.0)
        start_day(strategy, DAY2)
        clear_cmds(strategy)

        feed_long_morning(strategy, DAY2, symbol="IC2612")
        feed_roll_bar(strategy, DAY2, symbol="IC2612")
        cmds = sent_cmds(strategy)
        assert len(cmds) == 2
        # 先入场：新主力合约开多（老合约批次不视为同向存活）
        assert (cmds[0].symbol, cmds[0].direction, cmds[0].offset) == (
            "IC2612",
            Direction.BUY,
            Offset.OPEN,
        )
        # 后退出：老合约批次迁移退出（直接平昨仓）
        assert (cmds[1].symbol, cmds[1].direction, cmds[1].offset) == (
            "IC2611",
            Direction.SELL,
            Offset.CLOSE,
        )
        fill(strategy, cmds[0], 5950.0)
        fill(strategy, cmds[1], 5910.0)
        assert pos_net(strategy, "IC2611") == 0  # 老合约真平仓
        assert pos_net(strategy, "IC2612") == 1

        signals = strategy.get_signals()
        assert signals[0]["symbol"] == "IC2611" and signals[0]["exit_date"] == "2026-11-24"
        assert "换月迁移" in signals[0]["exit_reason"]
        assert signals[0]["exit_price"] == 5900.0  # 旧合约退出价取最新行情
        assert signals[1]["symbol"] == "IC2612" and signals[1]["exit_date"] == ""

    def test_scenario6_missing_old_contract_quote(self, strategy: AsymStrategy):
        """场景6 缺失旧合约退出行情：报错并记录日期与合约，平仓指令仍发出"""
        from loguru import logger

        strategy.config.params["symbol"] = "IC2611"
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1, symbol="IC2611")
        feed_roll_bar(strategy, DAY1, symbol="IC2611")
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        strategy.update_params({"symbol": "IC2612"})
        start_day(strategy, DAY2)
        clear_cmds(strategy)

        # loguru自带sink不被capsys捕获，挂载内存sink收集ERROR日志
        errors: list[str] = []
        sink_id = logger.add(lambda m: errors.append(str(m)), level="ERROR")
        try:
            feed_flat_morning(strategy, DAY2, symbol="IC2612")
            feed_roll_bar(strategy, DAY2, symbol="IC2612")
        finally:
            logger.remove(sink_id)

        # 报错含日期与合约
        assert any(
            "旧合约退出行情缺失" in e and "2026-11-24" in e and "IC2611" in e for e in errors
        )
        # 平仓指令仍发出，退出价缺失记0待人工核对
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1 and cmds[0].symbol == "IC2611"
        assert strategy.get_signals()[0]["exit_price"] == 0.0


@pytest.mark.unit
class TestReplayAndIdempotency:
    """回播守卫与幂等"""

    def test_replay_does_not_send_orders(self, strategy: AsymStrategy):
        """回播（enabled=False）只重建信号状态，不发单不建批次"""
        start_day(strategy, DAY1)
        strategy.enable(False)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        assert sent_cmds(strategy) == []
        assert strategy.get_signals() == []
        assert strategy._today_signal == 1  # 信号状态已重建

    def test_late_entry_after_replay(self, strategy: AsymStrategy):
        """回播结束后首根>=14:44的实时bar迟到换仓"""
        start_day(strategy, DAY1)
        strategy.enable(False)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        strategy.enable()
        # 回放结束后第一根实时bar（14:50）触发迟到换仓
        feed(strategy, DAY1.replace(hour=14, minute=50), 6010.0)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1 and cmds[0].offset == Offset.OPEN

    def test_duplicate_roll_bar_no_double_batch(self, strategy: AsymStrategy):
        """14:44 bar重复到达（回播与实时重叠）不重复建仓"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        assert len(sent_cmds(strategy)) == 1
        assert len(strategy.get_signals()) == 1

    def test_replaying_flag_suppresses_orders_but_rebuilds(self, strategy: AsymStrategy):
        """回放抑制：_replaying期间换仓推演进台账，报单在send_order_cmds层被抑制"""
        start_day(strategy, DAY1)
        strategy._replaying = True
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        assert sent_cmds(strategy) == []
        signals = strategy.get_signals()
        assert len(signals) == 1
        assert signals[0]["entry_filled_volume"] == 0  # 报单被抑制，未成交

    def test_on_tick_converges_after_replay(self, strategy: AsymStrategy):
        """回放补信号后，恢复交易收到tick即触发补差（与RSI一致）；异合约tick忽略"""
        from qtrader.models.object import Exchange, TickData

        def tick(symbol: str) -> TickData:
            return TickData(
                symbol=symbol,
                exchange=Exchange.CFFEX,
                datetime=DAY1.replace(hour=14, minute=45),
                last_price=6000.0,
            )

        start_day(strategy, DAY1)
        strategy._replaying = True
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        assert sent_cmds(strategy) == []

        # 异合约tick忽略
        asyncio.run(strategy.on_tick(tick("IM2612")))
        assert sent_cmds(strategy) == []

        # 恢复交易后首个本合约tick即补发入场指令
        strategy._replaying = False
        asyncio.run(strategy.on_tick(tick("IC2612")))
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1 and cmds[0].offset == Offset.OPEN

    def test_clear_signals_for_replay_clears_all(self, strategy: AsymStrategy):
        """回播前清除：全部信号（含结转批次）删除，在途指令撤单"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        # 次日反向：旧批次退出一半在途 + 新批次建仓在途
        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_short_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        assert len(strategy.get_signals()) == 2

        asyncio.run(strategy.clear_signals_for_replay())
        assert strategy.get_signals() == []
        # 两笔在途指令（旧批次退出+新批次建仓）均被撤单
        assert strategy.strategy_manager.cancel_order_cmd.await_count == 2

    def test_replay_trading_days_includes_prev_day(self, strategy: AsymStrategy):
        """分段回放区间：[上一交易日, 当日]，批次隔夜可完整重建"""
        strategy.strategy_manager.get_hist_start = AsyncMock(return_value=DAY1)
        days = asyncio.run(strategy.replay_trading_days(DAY2))
        assert days == [DAY1, DAY2]


@pytest.mark.unit
class TestSignalCmdRetry:
    """信号与cmd一对多：执行失败后再触发新cmd"""

    def test_entry_retry_after_unfilled_cmd(self, strategy: AsymStrategy):
        """建仓cmd零成交完结后，后续bar自动重发剩余手数（同一signal_id）"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1

        # cmd超时完结但零成交（如盘中小节被拒/未成交）
        cmds[0].status = OrderCmdStatus.FINISHED
        strategy._on_cmd_change(cmds[0])

        # 下一根bar重发剩余手数，关联同一信号
        feed(strategy, DAY1.replace(hour=14, minute=45), 6001.0)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 2
        assert (cmds[1].offset, cmds[1].volume) == (Offset.OPEN, 1)
        assert cmds[1].signal_id == cmds[0].signal_id != ""

        # 重发的cmd成交后不再重发
        fill(strategy, cmds[1], 6001.0)
        feed(strategy, DAY1.replace(hour=14, minute=46), 6002.0)
        assert len(sent_cmds(strategy)) == 2
        sig = strategy.get_signals()[0]
        assert sig["entry_filled_volume"] == 1
        assert sig["entry_fill_price"] == 6001.0

    def test_exit_retry_until_filled(self, strategy: AsymStrategy):
        """退出cmd未成交时后续bar重发，成交确认后停止"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_flat_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1 and cmds[0].offset == Offset.CLOSE

        # 退出cmd零成交完结 → 下一根bar重发
        cmds[0].status = OrderCmdStatus.FINISHED
        strategy._on_cmd_change(cmds[0])
        feed(strategy, DAY2.replace(hour=14, minute=45), 6010.0)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 2 and cmds[1].offset == Offset.CLOSE
        assert cmds[1].signal_id == cmds[0].signal_id

        # 成交后退出确认，不再重发退出指令
        fill(strategy, cmds[1], 6010.0)
        sig = strategy.get_signals()[0]
        assert sig["exit_filled_volume"] == 1
        assert sig["exit_fill_price"] == 6010.0

        # 平仓成交后净仓归零，后续bar不再发单
        feed(strategy, DAY2.replace(hour=14, minute=46), 6011.0)
        assert len(sent_cmds(strategy)) == 2

    def test_entry_no_retry_while_cmd_pending(self, strategy: AsymStrategy):
        """建仓cmd进行中（未完结）时后续bar不重复发单"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        feed(strategy, DAY1.replace(hour=14, minute=45), 6001.0)
        feed(strategy, DAY1.replace(hour=14, minute=46), 6002.0)
        assert len(sent_cmds(strategy)) == 1


@pytest.mark.unit
class TestAsymIndicatorCollect:
    """指标采集（指标走势图）"""

    def test_bars_recorded_with_running_asym(self, strategy: AsymStrategy):
        """早盘窗口内记录瞬时ASYM，判定后定格"""
        start_day(strategy, DAY1)
        o = 6000.0
        h = o * math.exp(0.005)
        feed_morning(strategy, DAY1, o, h, o)
        d = strategy.get_indicators()
        assert d is not None and d["mode"] == 2
        assert d["params"]["asym_long_thr"] == 0.004
        assert d["params"]["roll_time"] == "14:44"
        # 首根bar H=L=O，瞬时ASYM为0
        assert d["bars"][0]["time"] == "09:30"
        assert d["bars"][0]["asym"] == 0.0
        # 第61根冲高后瞬时ASYM=0.005
        assert d["bars"][60]["asym"] == 0.005
        # 11:29判定后定格值延续
        assert d["bars"][-1]["time"] == "11:29"
        assert d["bars"][-1]["asym"] == 0.005

    def test_summary_and_entry_event(self, strategy: AsymStrategy):
        """判定快照（O/H/L/ASYM/理由）与建仓事件入图"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        summary = strategy.get_indicators()["summary"]
        assert summary["decided"] is True
        assert summary["signal"] == 1
        assert summary["asym"] == 0.005
        assert "做多" in summary["reason"]
        assert summary["o"] == 6000.0
        assert summary["h"] == pytest.approx(6000.0 * math.exp(0.005))

        feed_roll_bar(strategy, DAY1)
        events = strategy.get_indicators()["events"]
        assert len(events) == 1
        assert (events[0]["type"], events[0]["side"], events[0]["time"]) == (
            "ENTRY",
            1,
            "14:44",
        )
        assert events[0]["price"] == 6000.0
        assert "做多" in events[0]["reason"]

        # 框架信号台账同步（详情页展示）
        signal = strategy.get_today_signals()[0]
        assert (signal["side"], signal["entry_price"], signal["entry_volume"]) == (1, 6000.0, 1)

    def test_exit_event_next_day(self, strategy: AsymStrategy):
        """次日换仓退出事件含批次建仓日"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)  # 建仓成交后才有可退出的持仓

        start_day(strategy, DAY2)  # init重置采集器，退出事件记入次日图表
        feed_flat_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        events = strategy.get_indicators()["events"]
        assert len(events) == 1
        assert (events[0]["type"], events[0]["side"], events[0]["time"]) == (
            "EXIT",
            1,
            "14:44",
        )
        assert "2026-11-23" in events[0]["reason"]

    def test_insufficient_morning_summary(self, strategy: AsymStrategy):
        """早盘低于110根记录数据不足原因；110根以上按已有数据正常判定"""
        start_day(strategy, DAY1)
        start = DAY1.replace(hour=9, minute=30)
        for i in range(MIN_MORNING_BARS - 10):
            feed(strategy, start + timedelta(minutes=i), 6000.0, high=6030.0)
        feed_roll_bar(strategy, DAY1)
        summary = strategy.get_indicators()["summary"]
        assert summary["decided"] is True
        assert summary["signal"] == 0
        assert "数据不足" in summary["reason"]

        # 110~119根：校验通过，正常判定
        start_day(strategy, DAY2)
        start = DAY2.replace(hour=9, minute=30)
        for i in range(MIN_MORNING_BARS + 5):
            feed(strategy, start + timedelta(minutes=i), 6000.0, high=6030.0)
        feed_roll_bar(strategy, DAY2)
        summary = strategy.get_indicators()["summary"]
        assert summary["decided"] is True
        assert summary["signal"] == 1
        assert "做多" in summary["reason"]

    def test_replay_segments_keep_indicator_history(self, strategy: AsymStrategy):
        """分段回放：首段重置采集器，后续段保留前段bars/events，两日行情连续展示"""
        # 回放前采集器中是实时当日（DAY2）数据
        start_day(strategy, DAY2)
        feed_long_morning(strategy, DAY2)
        assert len(strategy.indicator_mgr.bars) > 0

        # 回放首段（昨日）：重置，实时数据清除
        strategy._replaying = True
        start_day(strategy, DAY1)
        assert strategy.indicator_mgr.bars == []
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        day1_bars = len(strategy.indicator_mgr.bars)
        assert day1_bars > 0

        # 回放次段（当日）：保留昨日数据，继续追加
        start_day(strategy, DAY2)
        feed_long_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        d = strategy.get_indicators()
        assert d["trading_day"] == "2026-11-24"  # 快照口径为当日
        assert len(d["bars"]) == day1_bars + MORNING_BARS + 1
        # 跨多日导出：time带日期前缀以区分同一天的时刻
        assert d["bars"][0]["time"] == "11-23 09:30"  # 昨日早盘起
        assert d["bars"][day1_bars - 1]["time"] == "11-23 14:44"
        assert d["bars"][day1_bars]["time"] == "11-24 09:30"
        # 事件跨段保留：昨日建仓 + 今日建仓 + 今日纸面结转退出
        assert [(e["type"], e["time"]) for e in d["events"]] == [
            ("ENTRY", "11-23 14:44"),
            ("ENTRY", "11-24 14:44"),
            ("EXIT", "11-24 14:44"),
        ]

        # 实时init（非回放）照常重置
        strategy._replaying = False
        start_day(strategy, DAY3)
        assert strategy.indicator_mgr.bars == []


@pytest.mark.unit
class TestDirectClose:
    """退出动态开平（lock_position强制开启+账户今仓检查）：今仓0直接平平昨，今仓>0锁仓免平今"""

    def test_lock_position_forced_on(self, strategy: AsymStrategy):
        """即使配置lock_position=false也被init强制开启（动态平今规避）"""
        strategy.config.params["lock_position"] = False
        start_day(strategy, DAY1)
        assert strategy.param.lock_position is True

    def test_exit_locks_when_account_has_td_position(self, strategy: AsymStrategy):
        """账户当日已有同向今仓（如RSI开过仓）：退出改锁仓规避平今"""
        from qtrader.models.object import PositionData

        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        # 次日换仓时账户存在当日多仓1手（其他策略开仓）→ 平多会撞平今
        strategy.trading_engine.get_position = MagicMock(
            return_value=PositionData(
                symbol="IC2612", exchange=Exchange.CFFEX, pos_long=2, pos_long_td=1
            )
        )
        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_flat_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1
        # 退出改反向开仓锁仓，不平仓
        assert (cmds[0].direction, cmds[0].offset) == (Direction.SELL, Offset.OPEN)

    def test_collision_pair_consumed_next_flip(self, strategy: AsymStrategy):
        """撞车日锁仓产生的锁对子，下次换仓由入场激活消耗，持仓不膨胀"""
        from qtrader.models.object import PositionData

        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        # DAY2 翻空且账户有当日多仓（RSI开仓）：入场开仓 + 退出锁仓 → 多1空2
        strategy.trading_engine.get_position = MagicMock(
            return_value=PositionData(
                symbol="IC2612", exchange=Exchange.CFFEX, pos_long_yd=1, pos_long_td=1
            )
        )
        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_short_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        cmds = sent_cmds(strategy)
        assert [(c.offset, c.direction) for c in cmds] == [
            (Offset.OPEN, Direction.SELL),  # 激活被今仓闸门跳过，直接开空
            (Offset.OPEN, Direction.SELL),  # 退出锁仓（平今规避）
        ]
        for cmd in cmds:
            fill(strategy, cmd, 6010.0)
        p = strategy.get_position("IC2612")
        assert (p.pos_long, p.pos_short) == (1, 2)  # 锁对子 + 空批

        # DAY3 翻多且今仓清零：入场平空腿激活消耗锁对子 + 退出平昨空 → 纯多1
        strategy.trading_engine.get_position = MagicMock(return_value=None)
        start_day(strategy, DAY3)
        clear_cmds(strategy)
        feed_long_morning(strategy, DAY3)
        feed_roll_bar(strategy, DAY3)
        cmds = sent_cmds(strategy)
        assert [(c.offset, c.direction) for c in cmds] == [
            (Offset.CLOSE, Direction.BUY),  # 入场激活：平锁对子空腿
            (Offset.CLOSE, Direction.BUY),  # 退出：平昨空批
        ]
        for cmd in cmds:
            fill(strategy, cmd, 6020.0)
        p = strategy.get_position("IC2612")
        assert (p.pos_long, p.pos_short) == (1, 0)  # 纯多，无锁对子残留

    def test_flip_again_restores_long(self, strategy: AsymStrategy):
        """连续两次反向换仓：多→空→多，每次换仓后均为纯方向持仓"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        # DAY2 翻空：开空 + 平昨多 → 纯空1
        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_short_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        for cmd in sent_cmds(strategy):
            fill(strategy, cmd, 6010.0)
        p = strategy.get_position("IC2612")
        assert p is not None and (p.pos_long, p.pos_short) == (0, 1)

        # DAY3 翻多：开多 + 平昨空 → 纯多1（无锁对子累积）
        start_day(strategy, DAY3)
        clear_cmds(strategy)
        feed_long_morning(strategy, DAY3)
        feed_roll_bar(strategy, DAY3)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 2
        assert (cmds[0].offset, cmds[0].direction) == (Offset.OPEN, Direction.BUY)
        assert (cmds[1].offset, cmds[1].direction) == (Offset.CLOSE, Direction.BUY)
        for cmd in cmds:
            fill(strategy, cmd, 6030.0)
        p = strategy.get_position("IC2612")
        assert p is not None and (p.pos_long, p.pos_short) == (1, 0)

    def test_no_signal_day_flat_no_residual(self, strategy: AsymStrategy):
        """无信号日：平仓成交后完全空仓，后续bar不再发单"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)

        start_day(strategy, DAY2)
        clear_cmds(strategy)
        feed_flat_morning(strategy, DAY2)
        feed_roll_bar(strategy, DAY2)
        cmds = sent_cmds(strategy)
        assert len(cmds) == 1 and cmds[0].offset == Offset.CLOSE
        fill(strategy, cmds[0], 6030.0)
        p = strategy.get_position("IC2612")
        assert p is not None and (p.pos_long, p.pos_short) == (0, 0)
        feed(strategy, DAY2.replace(hour=14, minute=45), 6031.0)
        feed(strategy, DAY2.replace(hour=14, minute=46), 6032.0)
        assert len(sent_cmds(strategy)) == 1


@pytest.mark.unit
class TestSignalCacheRoundTrip:
    """策略缓存往返：批次信号与持仓写入缓存后重新加载一致"""

    def test_batch_survives_restart(self, strategy: AsymStrategy):
        """绕开fixture的空操作，走真实的save_state/_load_signals"""
        start_day(strategy, DAY1)
        feed_long_morning(strategy, DAY1)
        feed_roll_bar(strategy, DAY1)
        fill(strategy, sent_cmds(strategy)[0], 6000.0)
        sig = strategy.signals[0]
        position = strategy.get_position("IC2612").model_dump()

        BaseStrategy.save_state(strategy)
        strategy.signals.clear()
        strategy._positions.clear()
        BaseStrategy._load_signals(strategy)
        strategy.restore_config()
        strategy.restore_positions()

        assert [s.model_dump() for s in strategy.signals] == [sig.model_dump()]
        assert strategy.get_position("IC2612").model_dump() == position


@pytest.mark.unit
class TestOnBarFilterAndGuard:
    """on_bar合约/交易日过滤与异常兜底（收bar日志经super().on_bar(bar)复用基类实现）"""

    @staticmethod
    def _feed_collecting(strategy: AsymStrategy, dt: datetime, symbol: str) -> list[str]:
        """喂一根bar并返回期间收集到的INFO日志"""
        from loguru import logger

        records: list[str] = []
        sink_id = logger.add(lambda m: records.append(str(m)), level="INFO")
        try:
            feed(strategy, dt, 100.0, symbol=symbol)
        finally:
            logger.remove(sink_id)
        return records

    def test_accepted_bar_logged(self, strategy):
        """本策略合约且当日的bar记录收bar日志"""
        start_day(strategy, DAY1)
        records = self._feed_collecting(strategy, DAY1.replace(hour=10, minute=0), "IC2612")
        assert any("收到新bar" in m and "IC2612" in m for m in records)

    def test_foreign_symbol_bar_not_logged(self, strategy):
        """非本策略合约的bar被过滤：不记日志也不处理"""
        start_day(strategy, DAY1)
        records = self._feed_collecting(strategy, DAY1.replace(hour=10, minute=0), "IC2703")
        assert not any("收到新bar" in m for m in records)

    def test_other_day_bar_not_logged(self, strategy):
        """非当前交易日的bar被过滤：不记日志也不处理"""
        start_day(strategy, DAY1)
        records = self._feed_collecting(strategy, DAY2.replace(hour=10, minute=0), "IC2612")
        assert not any("收到新bar" in m for m in records)

    def test_on_bar_exception_swallowed(self, strategy):
        """on_bar处理异常被兜底记录，不向调用方传播"""
        start_day(strategy, DAY1)
        strategy.indicator_mgr.record_bar = MagicMock(side_effect=RuntimeError("指标采集炸了"))
        feed(strategy, DAY1.replace(hour=10, minute=0), 100.0)  # 不应抛出
