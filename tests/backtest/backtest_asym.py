"""
ASYM 策略独立回测（只读，不落库）

从 bars_history 拉取 IC2612/IM2612 的 M1 数据，严格按 strategy_asym.py 口径复算：
- 早盘窗口: bar 开始时刻 09:30~11:29（共120根），O=09:30bar开盘价，H/L=窗口最高/最低
- ASYM = ln(H/O) + ln(L/O)
- IC: >+0.004 多头, <-0.006 空头；IM: >+0.006 多头, <-0.008 空头
- 14:45 换仓价 = 14:44 bar 收盘价
- 批次台账：同向纸面对倒（平仓+建仓同价），反向/无信号真实退出，无存量则只建仓

用法（在仓库根目录执行，读取 config/config.yaml 的数据库配置）：
    uv run python tests/backtest/backtest_asym.py
"""

import asyncio
import math
from datetime import date, datetime, time

from sqlalchemy import select

from qtrader.models.po import BarHistoryPo
from qtrader.utils.async_database import (
    close_async_database,
    get_async_session,
    init_async_database,
)
from qtrader.utils.config_loader import get_config_loader
from qtrader.utils.db_url import build_async_db_url
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

START = date(2026, 11, 20)
END = date(2026, 12, 8)  # exclusive

# 品种: (合约, 做多阈值, 做空阈值幅度)
VARIETIES: dict[str, tuple[str, float, float]] = {
    "IC": ("IC2612", 0.004, 0.006),
    "IM": ("IM2612", 0.006, 0.008),
}

MORNING_START = time(9, 30)
MORNING_END = time(11, 29)
ROLL = time(14, 44)


async def load_bars(symbol: str) -> list[BarHistoryPo]:
    async with get_async_session() as s:
        rows = (
            (
                await s.execute(
                    select(BarHistoryPo)
                    .where(
                        BarHistoryPo.interval == "M1",
                        BarHistoryPo.symbol == symbol,
                        BarHistoryPo.bar_time >= datetime.combine(START, time(0, 0)),
                        BarHistoryPo.bar_time < datetime.combine(END, time(0, 0)),
                    )
                    .order_by(BarHistoryPo.bar_time)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


def asym_side(asym: float, long_thr: float, short_thr: float) -> int:
    if asym > long_thr:
        return 1
    if asym < -short_thr:
        return -1
    return 0


async def main() -> None:
    db_config = get_config_loader()._load_app_config().data_base
    if db_config is None:
        raise RuntimeError("config.yaml 未配置数据库(data_base)")
    await init_async_database(build_async_db_url(db_config), account_id="asym-backtest")
    try:
        for variety, (symbol, long_thr, short_thr) in VARIETIES.items():
            bars = await load_bars(symbol)
            # 按自然日分组（白盘 bar_time 日期即交易日）
            by_day: dict[date, list[BarHistoryPo]] = {}
            for b in bars:
                by_day.setdefault(b.bar_time.date(), []).append(b)

            carried_side = 0  # 存量批次方向
            logger.info(f"\n=== {variety} ({symbol}) 阈值 +{long_thr}/-{short_thr} ===")
            logger.info(
                f"{'数据日':<12}{'根数':>4}{'O':>10}{'H':>10}{'L':>10}"
                f"{'ASYM':>11}{'新信号':>8}{'14:45平仓':>18}{'14:45建仓':>18}{'净权重':>8}"
            )
            for day in sorted(by_day):
                day_bars = by_day[day]
                morning = [b for b in day_bars if MORNING_START <= b.bar_time.time() <= MORNING_END]
                roll_bar = next((b for b in day_bars if b.bar_time.time() == ROLL), None)
                if not morning or roll_bar is None or len(morning) < 120:
                    logger.info(f"{day.isoformat():<12}{len(morning):>4}  数据不足或无换仓bar")
                    continue
                o = morning[0].open_price
                h = max(b.high_price for b in morning)
                lo = min(b.low_price for b in morning)
                asym = math.log(h / o) + math.log(lo / o)
                sig = asym_side(asym, long_thr, short_thr)
                price = roll_bar.close_price

                # 台账推演
                if carried_side == 0:
                    exit_txt = "-"
                else:
                    exit_txt = f"{'卖' if carried_side > 0 else '买'} 0.5 @ {price}"
                if sig != 0:
                    entry_txt = f"{'买' if sig > 0 else '卖'} 0.5 @ {price}"
                else:
                    entry_txt = "-"
                net = sig * 0.5
                carried_side = sig

                sig_txt = {1: "多头", -1: "空头", 0: "无新仓"}[sig]
                logger.info(
                    f"{day.isoformat():<12}{len(morning):>4}{float(o):>10.2f}{float(h):>10.2f}"
                    f"{float(lo):>10.2f}{asym:>+11.6f}{sig_txt:>8}"
                    f"{exit_txt:>18}{entry_txt:>18}{net:>+8.1f}"
                )
    finally:
        await close_async_database()


if __name__ == "__main__":
    asyncio.run(main())
