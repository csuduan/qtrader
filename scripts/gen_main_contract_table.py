"""
生成主力切换表（品种、交易日、主力合约）

按天勤历史日K成交量排名重建：主力=当日成交量最大的合约。
连续相同主力的交易日合并为一行（取区间首日），便于人工维护；
解析侧（utils/symbol_resolver）按"交易日<=目标日的最近一行"查表，与此格式对应。

用法：
    uv run python scripts/gen_main_contract_table.py
    uv run python scripts/gen_main_contract_table.py --varieties IC,IM --start 2026-01-01 --out config/main_contract.csv
"""

import argparse
import csv
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import yaml
from tqsdk import TqApi, TqAuth

from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

EXCHANGE = "CFFEX"


def candidate_symbols(variety: str, start: date, end: date) -> list[str]:
    """区间内可能上市过的合约：start年至end年的全部月份 + end年次年两个季月"""
    symbols = []
    for year in range(start.year, end.year + 1):
        yy = year % 100
        symbols += [f"{variety}{yy}{m:02d}" for m in range(1, 13)]
    ny = (end.year + 1) % 100
    symbols += [f"{variety}{ny}03", f"{variety}{ny}06"]
    return symbols


def load_daily_volumes(api: TqApi, symbol: str, start: date) -> pd.DataFrame:
    """拉取合约日K成交量，无数据（未上市/不存在）返回空表"""
    try:
        df = api.get_kline_serial(f"{EXCHANGE}.{symbol}", 86400, data_length=800)
    except Exception as e:
        logger.warning(f"{symbol} 日K拉取失败，跳过: {e!r}")
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    # 日K时间戳为交易日00:00(北京时间)的ns值，需按UTC解析再转北京时区取日期
    df["day"] = pd.to_datetime(df["datetime"], utc=True).dt.tz_convert("Asia/Shanghai").dt.date
    return df[df["day"] >= start][["day", "volume"]]


def rank_days(volumes: dict[str, pd.DataFrame]) -> list[tuple[date, str]]:
    """逐交易日按成交量取第一名，返回(交易日, 主力)"""
    by_day: dict[date, list[tuple[float, str]]] = {}
    for symbol, df in volumes.items():
        for row in df.itertuples():
            if row.volume > 0:
                by_day.setdefault(row.day, []).append((float(row.volume), symbol))
    return [(day, max(by_day[day])[1]) for day in sorted(by_day)]


def collapse(ranked: list[tuple[date, str]]) -> list[tuple[date, str]]:
    """连续相同主力合并为一行（取区间首日），短区间（<5天）告警提示人工确认是否成交量抖动"""
    rows: list[tuple[date, str]] = []
    for day, main in ranked:
        if rows and rows[-1][1] == main:
            continue
        rows.append((day, main))
    for i, (day, main) in enumerate(rows):
        span = (rows[i + 1][0] if i + 1 < len(rows) else date.max) - day
        if i > 0 and span.days < 5:
            logger.warning(f"区间过短({span.days}天): {day} 主力={main}，请人工确认是否成交量抖动")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="生成主力切换表（历史成交量排名第一）")
    parser.add_argument("--varieties", default="IC,IM", help="品种，逗号分隔")
    parser.add_argument("--start", default=f"{date.today().year}-01-01", help="起始日期")
    parser.add_argument("--out", default="config/main_contract.csv", help="输出CSV路径")
    args = parser.parse_args()

    start = datetime.strptime(args.start, "%Y-%m-%d").date()
    varieties = [v.strip().upper() for v in args.varieties.split(",") if v.strip()]

    config_path = Path(__file__).parent.parent / "config" / "config.yaml"
    with open(config_path, encoding="utf-8") as f:
        tq = yaml.safe_load(f)["data_service"]["tq_data"]

    api = TqApi(auth=TqAuth(tq["username"], tq["password"]))
    try:
        all_rows: list[tuple[str, date, str]] = []
        for variety in varieties:
            volumes = {}
            for symbol in candidate_symbols(variety, start, date.today()):
                df = load_daily_volumes(api, symbol, start)
                if not df.empty:
                    volumes[symbol] = df
            logger.info(f"{variety} 有效合约: {sorted(volumes)}")
            rows = collapse(rank_days(volumes))
            all_rows += [(variety, day, main) for day, main in rows]
            for day, main in rows:
                logger.info(f"{variety}  {day}  主力={main}")
    finally:
        api.close()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["品种", "交易日", "主力合约"])
        for variety, day, main in all_rows:
            writer.writerow([variety, day.isoformat(), main])
    logger.info(f"已生成 {out}，共 {len(all_rows)} 行")


if __name__ == "__main__":
    main()
