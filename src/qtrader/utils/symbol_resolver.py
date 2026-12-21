"""
主力连续代码解析

策略参数中的合约可用连续代码占位：{品种}999 表示主力合约（如 IC999），
按主力切换表（CSV，ASCII编码，列：variety、trading_day、main_contract）解析为
对应交易日的实际合约；具体合约代码原样返回。

供 Trader 策略初始化与 Manager 行情订阅等轻量场景共用（不依赖交易引擎）。
"""

import csv
import re
from datetime import date, datetime

from cachetools import TTLCache

from qtrader.utils.config_loader import get_config_loader
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 连续代码：品种字母 + 999(主力)
_MAGIC_SYMBOL = re.compile(r"^([A-Za-z]+)999$")

# 品种前导字母（兼容具体合约与连续代码）
_VARIETY_PREFIX = re.compile(r"^([A-Za-z]+)")

# 切换表缓存：TTLCache，60秒过期（表更新后一分钟内生效），最多缓存10个文件
_table_cache: TTLCache[str, list[dict[str, str]]] = TTLCache(maxsize=10, ttl=60)


def is_continuous_code(symbol: str) -> bool:
    """判断是否主力连续代码（品种字母+999，如IC999）"""
    return bool(_MAGIC_SYMBOL.match(symbol))


def _load_switch_table(table_path: str) -> list[dict[str, str]]:
    """加载主力切换表CSV（带TTL缓存），文件缺失/异常返回空表"""
    if table_path in _table_cache:
        return _table_cache[table_path]
    rows: list[dict[str, str]] = []
    try:
        # utf-8-sig 兼容带BOM的文件，避免首列表头被BOM污染而静默失配
        with open(table_path, encoding="utf-8-sig") as f:
            rows.extend(
                {(k or "").strip(): (v or "").strip() for k, v in row.items()}
                for row in csv.DictReader(f)
            )
        logger.info(f"加载主力切换表: {table_path}, 共 {len(rows)} 行")
    except FileNotFoundError:
        logger.warning(f"主力切换表不存在: {table_path}")
    except Exception:
        logger.exception("加载主力切换表失败")
    _table_cache[table_path] = rows
    return rows


def _parse_day(text: str) -> date | None:
    """解析切换表交易日（支持YYYY-MM-DD与YYYYMMDD）"""
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def resolve_symbol(symbol: str, trading_day: date, table_path: str | None = None) -> str:
    """
    解析主力连续代码为实际合约，具体合约原样返回

    查表口径：同品种中取交易日 <= trading_day 的最近一行（表缺当日行时沿用上一行）。

    Args:
        symbol: 合约代码（如IC2612）或连续代码（IC999主力）
        trading_day: 交易日
        table_path: 主力切换表CSV路径，None时从全局配置 paths.main_contract_table 读取

    Returns:
        实际合约代码；非连续代码、未配置切换表或查表失败时返回原代码
    """
    m = _MAGIC_SYMBOL.match(symbol)
    if not m:
        return symbol
    variety = m.group(1).upper()

    if table_path is None:
        path = get_config_loader().main_contract_table_path()
        if path is None:
            logger.error(f"连续代码 {symbol} 解析失败: 未配置 paths.main_contract_table")
            return symbol
        table_path = str(path)

    rows = _load_switch_table(table_path)
    best: tuple[date, dict[str, str]] | None = None
    for row in rows:
        if row.get("variety", "").upper() != variety:
            continue
        day = _parse_day(row.get("trading_day", ""))
        if day is None or day > trading_day:
            continue
        if best is None or day > best[0]:
            best = (day, row)

    resolved = best[1].get("main_contract", "") if best else ""
    if not resolved:
        logger.error(
            f"连续代码 {symbol} 解析失败: 切换表中无品种 {variety} 在 {trading_day} 前的主力合约记录"
        )
        return symbol
    if resolved != symbol:
        logger.info(f"连续代码解析: {symbol} -> {resolved}（表交易日{best[0] if best else '-'}）")
    return resolved


def upcoming_contracts(symbol: str, trading_day: date, table_path: str | None = None) -> list[str]:
    """
    查询品种在基准日之后的待切换主力合约（按切换日升序）

    用于历史K线缺口预同步：主力切换日前提前补齐新合约的历史K线。

    Args:
        symbol: 合约代码（如IC2612）或连续代码（IC999主力），取品种前导字母
        trading_day: 基准交易日（返回该日之后的切换行）
        table_path: 主力切换表CSV路径，None时从全局配置 paths.main_contract_table 读取

    Returns:
        升序去重的合约代码列表；无品种前导字母，或未配置/查表失败时返回空
    """
    m = _VARIETY_PREFIX.match(symbol)
    if not m:
        return []
    variety = m.group(1).upper()

    if table_path is None:
        path = get_config_loader().main_contract_table_path()
        if path is None:
            return []
        table_path = str(path)

    contracts: list[str] = []
    seen: set[str] = set()
    for row in _load_switch_table(table_path):
        if row.get("variety", "").upper() != variety:
            continue
        day = _parse_day(row.get("trading_day", ""))
        contract = row.get("main_contract", "")
        if day is None or day <= trading_day or not contract or contract in seen:
            continue
        seen.add(contract)
        contracts.append(contract)
    return contracts
