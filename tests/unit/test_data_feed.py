"""ManagerDataFeed 单元测试"""

import time
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pandas as pd

from qtrader.manager.data_feed import (
    BASE_DATA_LENGTH,
    MIN_DATA_LENGTH,
    calc_bar_trading_day,
    load_trading_dates,
)


def _make_api(calendar: pd.DataFrame) -> MagicMock:
    api = MagicMock()
    api.get_trading_calendar.return_value = calendar
    return api


def _make_feed():
    from qtrader.manager.data_feed import ManagerDataFeed

    return ManagerDataFeed("user", "pass")


class TestLoadTradingDates:
    """load_trading_dates"""

    def test_parses_datetime64_date_column(self):
        """date列为datetime64（tqsdk实际返回类型）时应正确解析出日期"""
        api = _make_api(
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-10-14", "2026-10-15", "2026-10-16"]),
                    "trading": [True, False, True],
                }
            )
        )
        assert load_trading_dates(api) == [date(2026, 10, 14), date(2026, 10, 16)]

    def test_filters_non_trading_days(self):
        """只保留trading为真的日期"""
        api = _make_api(
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-10-17", "2026-10-18"]),
                    "trading": [False, False],
                }
            )
        )
        assert load_trading_dates(api) == []

    def test_result_sorted_ascending(self):
        """结果按日期升序"""
        api = _make_api(
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-10-16", "2026-10-13"]),
                    "trading": [True, True],
                }
            )
        )
        assert load_trading_dates(api) == [date(2026, 10, 13), date(2026, 10, 16)]

    def test_none_api_returns_empty(self):
        """api为None返回空列表"""
        assert load_trading_dates(None) == []

    def test_query_failure_returns_empty(self):
        """查询异常时回退空列表（调用方按自然日近似）"""
        api = MagicMock()
        api.get_trading_calendar.side_effect = RuntimeError("network down")
        assert load_trading_dates(api) == []


class TestCalcBarTradingDay:
    """calc_bar_trading_day"""

    def setup_method(self):
        self.trading_dates = [date(2026, 10, 15), date(2026, 10, 16), date(2026, 10, 19)]

    def test_day_session_bars_belong_to_same_day(self):
        """白盘bar（3~20点）归当天"""
        assert calc_bar_trading_day(datetime(2026, 10, 16, 9, 30), self.trading_dates) == date(
            2026, 10, 16
        )

    def test_night_bar_before_midnight_belongs_to_next_trading_day(self):
        """夜盘bar（>=20点）归下一交易日"""
        assert calc_bar_trading_day(datetime(2026, 10, 16, 21, 0), self.trading_dates) == date(
            2026, 10, 19
        )

    def test_night_bar_after_midnight_belongs_to_same_session_day(self):
        """凌晨夜盘bar（<3点）归前一晚锚点的下一交易日"""
        assert calc_bar_trading_day(datetime(2026, 10, 17, 2, 59), self.trading_dates) == date(
            2026, 10, 19
        )

    def test_empty_calendar_falls_back_to_anchor_day(self):
        """日历不可用时夜盘bar按锚点日近似"""
        assert calc_bar_trading_day(datetime(2026, 10, 16, 21, 0), []) == date(2026, 10, 16)


def test_load_trading_dates_called_with_expected_range():
    """查询范围应为 now-days_back 到 now+30天"""
    api = _make_api(
        pd.DataFrame({"date": pd.to_datetime([]), "trading": pd.Series([], dtype=bool)})
    )
    load_trading_dates(api, days_back=10)
    start, end = api.get_trading_calendar.call_args.args
    now = datetime.now()
    assert (now - timedelta(days=10)).date() == start.date()
    assert (now + timedelta(days=30)).date() == end.date()


class TestRequestBars:
    """request_bars 下载请求队列"""

    def test_not_connected_ignores(self):
        feed = _make_feed()
        assert feed.request_bars([("IC2703", "M1")]) == []
        assert feed._request_queue.empty()

    def test_enqueues_missing_keys(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._running = True
        assert feed.request_bars([("IC2703", "M1"), ("rb2510", "M5")]) == [
            ("IC2703", "M1"),
            ("rb2510", "M5"),
        ]
        assert feed._request_queue.get_nowait() == ("IC2703", "M1")
        assert feed._request_queue.get_nowait() == ("rb2510", "M5")

    def test_skips_subscribed_and_loading(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._running = True
        feed._klines[("IC2703", "M1")] = MagicMock()
        feed._loading[("rb2510", "M5")] = time.time()
        assert feed.request_bars([("IC2703", "M1"), ("rb2510", "M5"), ("hc2510", "M1")]) == [
            ("hc2510", "M1")
        ]


class TestRecentCompletedDays:
    """recent_completed_days 已完成交易日"""

    def test_empty_before_calendar_ready(self):
        feed = _make_feed()
        assert feed.recent_completed_days(3) == []

    def test_returns_prior_trading_days_ascending(self):
        feed = _make_feed()
        feed._cached_trading_day = date(2026, 12, 17)
        feed._cached_trading_dates = [
            date(2026, 12, 14),
            date(2026, 12, 15),
            date(2026, 12, 16),
            date(2026, 12, 17),
            date(2026, 12, 18),
        ]
        assert feed.recent_completed_days(3) == [
            date(2026, 12, 14),
            date(2026, 12, 15),
            date(2026, 12, 16),
        ]

    def test_last_sync_time_property(self):
        feed = _make_feed()
        assert feed.last_sync_time == 0.0
        feed._last_sync_time = 123.0
        assert feed.last_sync_time == 123.0


class TestCheckLoading:
    """_check_loading 加载轮询"""

    async def test_ready_key_persisted_and_removed(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed.api.is_serial_ready.return_value = True
        feed._loading[("IC2703", "M1")] = time.time()
        feed._klines[("IC2703", "M1")] = MagicMock()
        feed._refresh_calendar = MagicMock(return_value=(date(2026, 12, 17), [date(2026, 12, 16)]))
        feed._persist_klines = AsyncMock(return_value=5)

        await feed._check_loading()

        feed._persist_klines.assert_awaited_once_with(
            [("IC2703", "M1")], date(2026, 12, 17), [date(2026, 12, 16)]
        )
        assert ("IC2703", "M1") not in feed._loading

    async def test_timeout_key_dropped(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed.api.is_serial_ready.return_value = False
        feed._loading[("IC2703", "M1")] = time.time() - 120  # 超过 LOAD_TIMEOUT
        feed._klines[("IC2703", "M1")] = MagicMock()
        feed._persist_klines = AsyncMock()

        await feed._check_loading()

        assert ("IC2703", "M1") not in feed._loading
        feed._persist_klines.assert_not_awaited()

    async def test_not_ready_key_kept(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed.api.is_serial_ready.return_value = False
        feed._loading[("IC2703", "M1")] = time.time()  # 刚开始，未超时
        feed._klines[("IC2703", "M1")] = MagicMock()

        await feed._check_loading()

        assert ("IC2703", "M1") in feed._loading


class TestSubscribeDataLength:
    """_subscribe 周期解析与下载长度"""

    async def test_m1_uses_base_length(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._resolve_tq_symbol = AsyncMock(return_value="CFFEX.IC2703")
        assert await feed._subscribe("IC2703", "M1") is True
        kwargs = feed.api.get_kline_serial.call_args.kwargs
        assert kwargs["data_length"] == BASE_DATA_LENGTH
        assert kwargs["duration_seconds"] == 60

    async def test_m5_scales_down(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._resolve_tq_symbol = AsyncMock(return_value="SHFE.rb2510")
        await feed._subscribe("rb2510", "M5")
        kwargs = feed.api.get_kline_serial.call_args.kwargs
        assert kwargs["data_length"] == BASE_DATA_LENGTH // 5
        assert kwargs["duration_seconds"] == 300

    async def test_d1_floors_at_min_length(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._resolve_tq_symbol = AsyncMock(return_value="CFFEX.IC2703")
        await feed._subscribe("IC2703", "D1")
        kwargs = feed.api.get_kline_serial.call_args.kwargs
        assert kwargs["data_length"] == MIN_DATA_LENGTH
        assert kwargs["duration_seconds"] == 86400

    async def test_invalid_interval_rejected(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._resolve_tq_symbol = AsyncMock(return_value="CFFEX.IC2703")
        assert await feed._subscribe("IC2703", "BAD") is False
        feed.api.get_kline_serial.assert_not_called()

    async def test_existing_key_short_circuit(self):
        feed = _make_feed()
        feed.api = MagicMock()
        feed._klines[("IC2703", "M1")] = MagicMock()
        assert await feed._subscribe("IC2703", "M1") is True
        feed.api.get_kline_serial.assert_not_called()


class TestPersistKlinesFilter:
    """_persist_klines 未加载行过滤"""

    async def test_skips_negative_id_and_nan_rows(self):
        feed = _make_feed()
        feed._dao = MagicMock()
        feed._dao.upsert_history_bars = AsyncMock(return_value=0)
        feed._dao.upsert_today_bars = AsyncMock()
        nan = float("nan")
        kline = pd.DataFrame(
            {
                "id": [-5, -4, 100, 101],
                "datetime": [1.7e18, 1.7e18, 1.766e18, 1.766e18 + 6e10],
                "open": [1.0, nan, 100.0, 101.0],
                "high": [1.0, nan, 101.0, 102.0],
                "low": [1.0, nan, 99.0, 100.0],
                "close": [1.0, nan, 100.0, 101.0],
                "volume": [10.0, nan, 10.0, 0.0],
                "close_oi": [1.0, 1.0, 1.0, 1.0],
            }
        )
        feed._klines[("IC2703", "M1")] = kline

        count = await feed._persist_klines(
            [("IC2703", "M1")],
            date(2026, 12, 17),
            [date(2026, 12, 16), date(2026, 12, 17)],
        )

        # 仅id>=0且volume>0的行落库（负id未加载行、NaN行、0量行均跳过）
        assert count == 1
        rows = feed._dao.upsert_history_bars.await_args.args[0]
        assert len(rows) == 1
        assert rows[0]["symbol"] == "IC2703"
