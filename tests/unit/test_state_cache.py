"""
state_cache 策略缓存单元测试

覆盖读写往返、按账户子目录布局、异常回退（文件缺失/损坏/版本不符）、
原子写不残留临时文件。
"""

import pytest

from qtrader.trader.strategy import state_cache

ACCOUNT = "DQ"
STRATEGY = "rsi_001"


@pytest.fixture
def state() -> dict:
    return {
        "version": state_cache.STATE_VERSION,
        "account_id": ACCOUNT,
        "strategy_id": STRATEGY,
        "enabled": True,
        "params": {"symbol": "IM2603", "volume": 2},
        "signals": [
            {
                "signal_id": f"{STRATEGY}.2026-12-01.1",
                "symbol": "IM2603",
                "entry_date": "2026-12-01",
                "entry_volume": 1,
            }
        ],
    }


@pytest.mark.unit
class TestStateCache:
    """策略缓存读写"""

    def test_save_and_load_round_trip(self, state):
        path = state_cache.cache_path(ACCOUNT, STRATEGY)
        # 按账户子目录存放
        assert path == state_cache.cache_dir() / ACCOUNT / f"{STRATEGY}.json"

        state_cache.save_state(ACCOUNT, STRATEGY, state)
        assert path.exists()

        loaded = state_cache.load_state(ACCOUNT, STRATEGY)
        assert loaded == state

    def test_accounts_isolated(self, state):
        """同策略ID跨账户互不干扰"""
        state_cache.save_state(ACCOUNT, STRATEGY, state)
        assert state_cache.load_state("CZJ", STRATEGY) is None

    def test_load_missing_returns_none(self):
        assert state_cache.load_state(ACCOUNT, "no_such_strategy") is None

    def test_load_corrupt_returns_none(self):
        path = state_cache.cache_path(ACCOUNT, STRATEGY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")

        assert state_cache.load_state(ACCOUNT, STRATEGY) is None

    def test_load_version_mismatch_returns_none(self, state):
        state["version"] = state_cache.STATE_VERSION + 1
        state_cache.save_state(ACCOUNT, STRATEGY, state)

        assert state_cache.load_state(ACCOUNT, STRATEGY) is None

    def test_save_leaves_no_tmp_file(self, state):
        state_cache.save_state(ACCOUNT, STRATEGY, state)

        leftovers = list(state_cache.cache_dir().rglob("*.tmp"))
        assert leftovers == []

    def test_save_overwrites_previous(self, state):
        state_cache.save_state(ACCOUNT, STRATEGY, state)
        state["enabled"] = False
        state_cache.save_state(ACCOUNT, STRATEGY, state)

        assert state_cache.load_state(ACCOUNT, STRATEGY)["enabled"] is False
