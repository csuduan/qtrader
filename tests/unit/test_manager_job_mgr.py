"""
ManagerJobManager 单元测试

覆盖 Trader 健康检查、网关连接检查、日志清理、告警创建、批量重启守卫、
K线订阅解析与历史缺口同步决策。
全部基于 mock TradingManager，不触碰真实进程与数据库。
"""

import time
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from qtrader.manager.job_mgr import ManagerJobManager, parse_bar_subscriptions


def make_proxy(running: bool = True, connected: bool = True, manual_stop: bool = False):
    proxy = SimpleNamespace(
        is_running=lambda: running,
        manual_stop=manual_stop,
        gateway=SimpleNamespace(connected=connected),
    )
    return proxy


DAYS = [date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)]


def make_feed(connected: bool = True, days: list[date] | None = DAYS):
    """mock ManagerDataFeed"""
    return SimpleNamespace(
        connected=connected,
        recent_completed_days=lambda n=3: list(days) if days else [],
        request_bars=MagicMock(return_value=[]),
        last_sync_time=0.0,
    )


@pytest.fixture
def tm() -> SimpleNamespace:
    """mock TradingManager"""
    t = SimpleNamespace(
        traders={},
        account_configs_map={},
        alarm_service=None,
        app_config=None,
    )
    return t


@pytest.fixture
def job(tm) -> ManagerJobManager:
    return ManagerJobManager(tm)


@pytest.mark.unit
class TestTraderHealthCheck:
    """Trader 进程健康检查"""

    def test_no_alarm_service_skips(self, tm, job):
        tm.alarm_service = None
        job.trader_health_check()  # 不应抛错

    def test_dead_trader_triggers_alarm(self, tm, job):
        alarm = type("A", (), {"notify_alarm": staticmethod(lambda **kw: None)})()
        alarm.notify_alarm = lambda **kw: None
        import unittest.mock as m

        alarm = m.MagicMock()
        tm.alarm_service = alarm
        tm.traders = {"DQ": make_proxy(running=False)}
        tm.account_configs_map = {"DQ": SimpleNamespace(enabled=True)}

        job.trader_health_check()

        alarm.notify_alarm.assert_called_once()
        kwargs = alarm.notify_alarm.call_args.kwargs
        assert kwargs["account_id"] == "DQ"
        assert kwargs["source"] == "HEALTH_CHECK"

    def test_manual_stop_no_alarm(self, tm, job):
        from unittest.mock import MagicMock

        alarm = MagicMock()
        tm.alarm_service = alarm
        tm.traders = {"DQ": make_proxy(running=False, manual_stop=True)}
        tm.account_configs_map = {"DQ": SimpleNamespace(enabled=True)}

        job.trader_health_check()

        alarm.notify_alarm.assert_not_called()

    def test_running_trader_no_alarm(self, tm, job):
        from unittest.mock import MagicMock

        alarm = MagicMock()
        tm.alarm_service = alarm
        tm.traders = {"DQ": make_proxy(running=True)}
        tm.account_configs_map = {"DQ": SimpleNamespace(enabled=True)}

        job.trader_health_check()

        alarm.notify_alarm.assert_not_called()

    def test_disabled_account_skipped(self, tm, job):
        from unittest.mock import MagicMock

        alarm = MagicMock()
        tm.alarm_service = alarm
        tm.traders = {"DQ": make_proxy(running=False)}
        tm.account_configs_map = {"DQ": SimpleNamespace(enabled=False)}

        job.trader_health_check()

        alarm.notify_alarm.assert_not_called()


@pytest.mark.unit
class TestGatewayConnectionCheck:
    """网关连接状态检查"""

    def test_disconnected_listed(self, tm, job):
        tm.traders = {
            "DQ": make_proxy(connected=False),
            "GW": make_proxy(connected=True),
        }
        tm.account_configs_map = {
            "DQ": SimpleNamespace(enabled=True),
            "GW": SimpleNamespace(enabled=True),
        }

        assert job._check_gateway_connection() == ["DQ"]

    def test_disabled_account_not_checked(self, tm, job):
        tm.traders = {"DQ": make_proxy(connected=False)}
        tm.account_configs_map = {"DQ": SimpleNamespace(enabled=False)}

        assert job._check_gateway_connection() == []


@pytest.mark.unit
class TestCleanupLogs:
    """日志文件清理（按文件名中的日期判断）"""

    def test_deletes_old_logs_keeps_recent(self, job, tmp_path, monkeypatch):
        from datetime import datetime, timedelta

        monkeypatch.chdir(tmp_path)
        log_dir = tmp_path / "data" / "logs"
        log_dir.mkdir(parents=True)
        old_date = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        recent_date = datetime.now().strftime("%Y-%m-%d")
        old_file = log_dir / f"trader-DQ_app_{old_date}.log"
        old_file.write_text("x")
        recent_file = log_dir / f"manager_app_{recent_date}.log"
        recent_file.write_text("x")
        no_date_file = log_dir / "no_date.log"
        no_date_file.write_text("x")

        job.cleanup_logs()

        assert not old_file.exists()
        assert recent_file.exists()
        assert no_date_file.exists()  # 无日期文件只告警不删

    def test_missing_dir_noop(self, job, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        job.cleanup_logs()  # 目录不存在，不应抛错


@pytest.mark.unit
class TestCreateAlarm:
    """告警创建（委托给 AlarmService.notify_alarm）"""

    def test_delegates_to_notify_alarm(self, tm, job):
        from unittest.mock import MagicMock

        alarm = MagicMock()
        tm.alarm_service = alarm

        job._create_alarm("DQ", "SRC", "标题", "详情")

        alarm.notify_alarm.assert_called_once_with(
            account_id="DQ", source="SRC", title="标题", detail="详情"
        )

    def test_no_alarm_service_skips(self, tm, job):
        tm.alarm_service = None
        job._create_alarm("DQ", "SRC", "标题", "详情")  # 不应抛错


@pytest.mark.unit
class TestRestartAllTraders:
    """批量重启"""

    async def test_no_traders_noop(self, tm, job):
        """无 Trader 时直接完成，不抛错"""
        await job.restart_all_traders()

    async def test_disabled_account_skips_restart(self, tm, job):
        """禁用账户不触发重启"""
        disabled = SimpleNamespace(enabled=False)
        proxy = SimpleNamespace()
        tm.traders = {"OFF": proxy}
        tm.account_configs_map = {"OFF": disabled}

        restart = AsyncMock(return_value=True)
        tm.restart_trader = restart

        await job.restart_all_traders()

        restart.assert_not_awaited()

    async def test_enabled_account_restarts(self, tm, job):
        """启用账户触发重启并计数"""
        enabled = SimpleNamespace(enabled=True)
        tm.traders = {"DQ": SimpleNamespace()}
        tm.account_configs_map = {"DQ": enabled}

        restart = AsyncMock(return_value=True)
        tm.restart_trader = restart

        await job.restart_all_traders()

        restart.assert_awaited_once_with("DQ")


@pytest.mark.unit
class TestParseBarSubscriptions:
    """K线订阅解析与去重"""

    def test_dedupes_across_accounts(self):
        subs = parse_bar_subscriptions(
            {
                "A": ["IC2703-M1", "rb2510-M5"],
                "B": ["IC2703-M1", "IC2703-M5"],
            }
        )
        assert subs == [("IC2703", "M1"), ("rb2510", "M5"), ("IC2703", "M5")]

    def test_ignores_invalid_entries(self):
        subs = parse_bar_subscriptions({"A": ["", "nodash", "-M1", "IC2703-", None, "IC2703-M1"]})
        assert subs == [("IC2703", "M1")]

    def test_none_and_empty_values_ignored(self):
        assert parse_bar_subscriptions({"A": None, "B": []}) == []
        assert parse_bar_subscriptions({}) == []


@pytest.mark.unit
class TestSyncBarHistory:
    """K线历史缺口同步任务"""

    def _install_dao(self, monkeypatch, covered: set):
        """替换 BarDao 为固定覆盖结果的假DAO"""
        dao = SimpleNamespace(
            query_covered_keys=AsyncMock(return_value=covered),
        )
        monkeypatch.setattr("qtrader.trader.dao.bar_dao.BarDao", lambda: dao)
        return dao

    async def test_feed_not_connected_skips(self, tm, job):
        tm.data_feed = make_feed(connected=False)
        await job.sync_bar_history()  # 不应抛错
        tm.data_feed.request_bars.assert_not_called()

    async def test_calendar_not_ready_skips(self, tm, job):
        tm.data_feed = make_feed(days=[])
        tm.traders = {"DQ": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"]))}
        await job.sync_bar_history()
        tm.data_feed.request_bars.assert_not_called()

    async def test_no_trader_subs_skips(self, tm, job):
        tm.data_feed = make_feed()
        tm.traders = {"DQ": SimpleNamespace(send_request=AsyncMock(return_value=None))}
        await job.sync_bar_history()
        tm.data_feed.request_bars.assert_not_called()

    async def test_gapped_keys_requested(self, tm, job, monkeypatch):
        """有缺口的key进入下载队列"""
        self._install_dao(monkeypatch, covered=set())  # 全部有缺口
        tm.data_feed = make_feed()
        tm.traders = {
            "A": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"])),
            "B": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"])),
        }
        tm.data_feed.request_bars = MagicMock(return_value=[("IC2703", "M1")])

        await job.sync_bar_history()

        tm.data_feed.request_bars.assert_called_once_with([("IC2703", "M1")])

    async def test_covered_keys_not_requested(self, tm, job, monkeypatch):
        """覆盖完整的key不请求下载"""
        self._install_dao(monkeypatch, covered={("IC2703", "M1")})
        tm.data_feed = make_feed()
        tm.traders = {"DQ": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"]))}

        await job.sync_bar_history()

        tm.data_feed.request_bars.assert_not_called()

    async def test_expands_upcoming_contracts(self, tm, job, monkeypatch):
        """切换表前瞻合约同样参与缺口检查"""

        def fake_upcoming(symbol, trading_day, table_path=None):
            return ["IC2706"] if symbol == "IC2703" else []

        monkeypatch.setattr("qtrader.utils.symbol_resolver.upcoming_contracts", fake_upcoming)
        dao = self._install_dao(monkeypatch, covered=set())
        tm.data_feed = make_feed()
        tm.traders = {"DQ": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"]))}

        await job.sync_bar_history()

        # 前瞻合约以同周期参与检查与下载
        checked_keys = dao.query_covered_keys.await_args.args[0]
        assert checked_keys == {("IC2703", "M1"), ("IC2706", "M1")}
        tm.data_feed.request_bars.assert_called_once_with([("IC2703", "M1"), ("IC2706", "M1")])

    async def test_retries_exhausted_after_max_attempts(self, tm, job, monkeypatch):
        """同一缺口连续请求至多3次，第4次起告警一次且不再请求"""
        self._install_dao(monkeypatch, covered=set())
        tm.data_feed = make_feed()
        tm.traders = {"DQ": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"]))}

        for _ in range(4):
            await job.sync_bar_history()

        assert tm.data_feed.request_bars.call_count == 3  # 前3次请求，第4次放弃

    async def test_days_rollover_resets_attempts(self, tm, job, monkeypatch):
        """交易日批次变化后重试计数重置"""
        self._install_dao(monkeypatch, covered=set())
        feed = make_feed(days=DAYS)
        tm.data_feed = feed
        tm.traders = {"DQ": SimpleNamespace(send_request=AsyncMock(return_value=["IC2703-M1"]))}

        for _ in range(3):
            await job.sync_bar_history()
        assert feed.request_bars.call_count == 3

        # 交易日滚动
        feed.recent_completed_days = lambda n=3: [
            date(2026, 12, 15),
            date(2026, 12, 16),
            date(2026, 12, 17),
        ]
        await job.sync_bar_history()
        assert feed.request_bars.call_count == 4  # 新批次重新计数，仍会请求

    async def test_stale_feed_alarms_rate_limited(self, tm, job):
        """feed假死触发限频告警（每时至多一次）"""
        alarm = MagicMock()
        tm.alarm_service = alarm
        tm.data_feed = SimpleNamespace(
            connected=True,
            recent_completed_days=lambda n=3: [],
            last_sync_time=time.time() - 1800,  # 30分钟无同步
        )

        await job.sync_bar_history()
        await job.sync_bar_history()

        assert alarm.notify_alarm.call_count == 1
        kwargs = alarm.notify_alarm.call_args.kwargs
        assert kwargs["account_id"] == "MANAGER"
        assert kwargs["source"] == "DATA_FEED"

    async def test_fresh_feed_no_alarm(self, tm, job):
        """刚同步过的feed不告警"""
        alarm = MagicMock()
        tm.alarm_service = alarm
        tm.data_feed = SimpleNamespace(
            connected=True,
            recent_completed_days=lambda n=3: [],
            last_sync_time=time.time() - 60,
        )

        await job.sync_bar_history()

        alarm.notify_alarm.assert_not_called()
