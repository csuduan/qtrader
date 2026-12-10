"""
策略参数加载
供 Trader 策略初始化与 Manager 数据订阅等轻量场景共用（不依赖交易引擎）
"""

import csv
import os
from datetime import datetime
from typing import Any

from cachetools import TTLCache

from qtrader.utils.config_loader import StrategyConfig, get_config_loader
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

# 全局CSV缓存：TTLCache，默认1分钟过期，最多存储100个文件
_csv_cache: TTLCache[str, dict[str, dict[str, str]]] = TTLCache(maxsize=100, ttl=60)


def load_csv_file(csv_path: str) -> dict[str, dict[str, str]]:
    """加载CSV文件到缓存（使用TTLCache自动过期）"""
    if csv_path in _csv_cache:
        cached: dict[str, dict[str, str]] = _csv_cache[csv_path]
        return cached

    result = {}
    try:
        with open(csv_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                strategy_id = row.get("strategy_id", "")
                if strategy_id:
                    result[strategy_id] = row
        _csv_cache[csv_path] = result
        logger.info(f"加载CSV参数文件: {csv_path}, 共 {len(result)} 个策略")
        return result
    except FileNotFoundError:
        logger.warning(f"参数文件不存在: {csv_path}")
        return {}
    except Exception:
        logger.exception("加载CSV参数失败")
        return {}


def load_strategy_params(
    config: StrategyConfig, strategy_id: str, params_dir: str | None = None
) -> dict[str, Any]:
    """
    加载策略参数（yaml params 快照为底，CSV 参数覆盖）

    Args:
        config: 策略配置对象
        strategy_id: 策略ID
        params_dir: 参数文件目录（显式传入时跳过全局配置查询，供配置加载器使用）

    Returns:
        dict: 合并后的策略参数
    """
    # yaml params 快照为底（解析账户配置时捕获的原始值）；快照缺失时保留当前params
    base = dict(config.yaml_params) if config.yaml_params else dict(config.params)

    params_file = config.params_file
    if params_file:
        # 处理变量替换（如 {date} 替换为当前日期YYYYMMDD）
        today_str = datetime.now().strftime("%Y%m%d")
        params_file = params_file.replace("{date}", today_str)

        # 构建完整路径
        if params_dir is None:
            app_config = get_config_loader()._load_app_config()
            params_dir = app_config.paths.params
        csv_path = os.path.join(params_dir, params_file)

        # CSV参数覆盖
        csv_params = load_csv_file(csv_path).get(strategy_id, {})
        base.update({key: value for key, value in csv_params.items() if value})

    config.params = base
    return base
