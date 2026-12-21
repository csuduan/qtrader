"""
策略状态缓存

每个策略一个 JSON 文件（{paths.strategy}/{account_id}/{strategy_id}.json），存放策略配置、
有效信号、策略持仓和启停/停开停平等状态，供进程重启后恢复。写入为同步原子替换，
进程被杀不会留下写一半的文件；删除文件即回到按配置文件初始化的初始状态。
"""

from pathlib import Path
from typing import Any

import orjson

from qtrader.utils.config_loader import get_config_loader
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

STATE_VERSION = 1


def cache_dir() -> Path:
    """缓存根目录（全局配置 paths.strategy，走运行时快照避免每次保存重读配置）"""
    return Path(get_config_loader().get_app_config().paths.strategy)


def cache_path(account_id: str, strategy_id: str) -> Path:
    """
    策略缓存文件路径（按账户分子目录：策略ID跨账户可能重名）

    Args:
        account_id: 账户ID
        strategy_id: 策略ID

    Returns:
        缓存文件路径
    """
    return cache_dir() / account_id / f"{strategy_id}.json"


def load_state(account_id: str, strategy_id: str) -> dict[str, Any] | None:
    """
    读取策略缓存

    Args:
        account_id: 账户ID
        strategy_id: 策略ID

    Returns:
        缓存内容字典；文件不存在、解析失败或版本不符时返回None（调用方回退到配置文件）
    """
    path = cache_path(account_id, strategy_id)
    if not path.exists():
        return None
    try:
        state: dict[str, Any] = orjson.loads(path.read_bytes())
        if state.get("version") != STATE_VERSION:
            logger.warning("策略缓存版本不符，忽略: {} version={}", path, state.get("version"))
            return None
        return state
    except Exception:
        logger.exception("读取策略缓存失败，忽略: {}", path)
        return None


def save_state(account_id: str, strategy_id: str, state: dict[str, Any]) -> None:
    """
    写入策略缓存（临时文件 + os.replace 原子替换）

    Args:
        account_id: 账户ID
        strategy_id: 策略ID
        state: 缓存内容字典（需可序列化为JSON）
    """
    path = cache_path(account_id, strategy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    get_config_loader().atomic_write_text(path, orjson.dumps(state).decode("utf-8"))
