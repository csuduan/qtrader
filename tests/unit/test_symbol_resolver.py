"""主力连续代码解析单元测试"""

from datetime import date
from pathlib import Path

import pytest

from qtrader.utils.symbol_resolver import resolve_symbol, upcoming_contracts

TABLE_CSV = """variety,trading_day,main_contract
IC,2026-11-20,IC2612
IC,2026-12-01,IC2703
IM,20261120,IM2612
"""


@pytest.fixture
def table(tmp_path: Path) -> str:
    """切换表CSV文件"""
    path = tmp_path / "main_contract.csv"
    path.write_text(TABLE_CSV, encoding="utf-8")
    return str(path)


@pytest.mark.unit
class TestResolveSymbol:
    """连续代码解析"""

    def test_concrete_symbol_passthrough(self):
        """具体合约原样返回，不查表"""
        assert resolve_symbol("IC2612", date(2026, 12, 3), "/nonexistent.csv") == "IC2612"
        assert resolve_symbol("IM2609", date(2026, 12, 3)) == "IM2609"

    def test_non_999_suffix_passthrough(self, table: str):
        """非999后缀（如888）不视为连续代码，原样返回"""
        assert resolve_symbol("IC888", date(2026, 12, 3), table) == "IC888"

    def test_main_contract(self, table: str):
        """999解析为主力合约"""
        assert resolve_symbol("IC999", date(2026, 11, 23), table) == "IC2612"

    def test_latest_row_on_or_before_day(self, table: str):
        """取交易日<=目标日的最近一行：换月后解析到新合约"""
        assert resolve_symbol("IC999", date(2026, 11, 30), table) == "IC2612"
        assert resolve_symbol("IC999", date(2026, 12, 1), table) == "IC2703"
        assert resolve_symbol("IC999", date(2026, 12, 3), table) == "IC2703"

    def test_yyyymmdd_date_format(self, table: str):
        """交易日支持YYYYMMDD格式"""
        assert resolve_symbol("IM999", date(2026, 12, 3), table) == "IM2612"

    def test_utf8_bom_tolerated(self, tmp_path: Path):
        """带BOM的UTF-8文件可正常解析（首列表头不被BOM污染）"""
        path = tmp_path / "bom.csv"
        path.write_text(TABLE_CSV, encoding="utf-8-sig")
        assert resolve_symbol("IC999", date(2026, 12, 3), str(path)) == "IC2703"

    def test_unknown_variety_returns_original(self, table: str):
        """切换表无该品种：返回原代码"""
        assert resolve_symbol("AU999", date(2026, 12, 3), table) == "AU999"

    def test_day_before_first_row_returns_original(self, table: str):
        """目标日早于表内首行：无可用记录，返回原代码"""
        assert resolve_symbol("IC999", date(2026, 11, 1), table) == "IC999"

    def test_missing_table_returns_original(self, tmp_path: Path):
        """切换表文件不存在：返回原代码"""
        missing = str(tmp_path / "missing.csv")
        assert resolve_symbol("IC999", date(2026, 12, 3), missing) == "IC999"

    def test_table_path_from_config(self, table: str, monkeypatch: pytest.MonkeyPatch):
        """未显式传路径时从全局配置 paths.main_contract_table 读取"""
        from qtrader.utils import symbol_resolver

        class _FakeLoader:
            def main_contract_table_path(self) -> Path:
                return Path(table)

        monkeypatch.setattr(symbol_resolver, "get_config_loader", lambda: _FakeLoader())
        assert resolve_symbol("IC999", date(2026, 12, 3)) == "IC2703"

    def test_no_table_configured_returns_original(self, monkeypatch: pytest.MonkeyPatch):
        """未配置切换表：返回原代码"""
        from qtrader.utils import symbol_resolver

        class _FakeLoader:
            def main_contract_table_path(self) -> None:
                return None

        monkeypatch.setattr(symbol_resolver, "get_config_loader", lambda: _FakeLoader())
        assert resolve_symbol("IC999", date(2026, 12, 3)) == "IC999"


@pytest.mark.unit
class TestUpcomingContracts:
    """切换表前瞻合约查询"""

    def test_upcoming_after_base_day_sorted(self, table: str):
        """返回基准日之后的合约（按切换日升序去重）"""
        assert upcoming_contracts("IC999", date(2026, 11, 15), table) == ["IC2612", "IC2703"]
        assert upcoming_contracts("IC999", date(2026, 11, 25), table) == ["IC2703"]

    def test_concrete_symbol_resolves_variety(self, table: str):
        """具体合约代码取品种前导字母查表"""
        assert upcoming_contracts("IC2612", date(2026, 11, 15), table) == ["IC2612", "IC2703"]
        assert upcoming_contracts("IC2612", date(2026, 11, 25), table) == ["IC2703"]

    def test_no_upcoming_returns_empty(self, table: str):
        """无未来切换行返回空列表"""
        assert upcoming_contracts("IC999", date(2027, 1, 1), table) == []
        assert upcoming_contracts("AU999", date(2026, 11, 15), table) == []

    def test_missing_table_returns_empty(self, tmp_path: Path):
        """切换表文件不存在返回空列表"""
        assert upcoming_contracts("IC999", date(2026, 12, 3), str(tmp_path / "missing.csv")) == []

    def test_non_letter_symbol_returns_empty(self, table: str):
        """无品种前导字母的代码返回空列表"""
        assert upcoming_contracts("999", date(2026, 12, 3), table) == []
