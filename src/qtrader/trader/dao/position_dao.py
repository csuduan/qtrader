"""
账户级持仓数据访问对象
使用 PositionPo
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from qtrader.models.po import PositionPo
from qtrader.utils.async_database import fetch_one
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)


class PositionDao:
    """账户级持仓数据访问对象"""

    async def save_dict(
        self, session: AsyncSession, account_id: str, symbol: str, data: dict[str, Any]
    ) -> None:
        """在指定会话中通过字典持久化账户级持仓（用于批量写入）"""
        position_po = await fetch_one(
            session,
            select(PositionPo).filter_by(account_id=account_id, symbol=symbol, strategy_id=None),
        )
        if not position_po:
            position_po = PositionPo(
                account_id=account_id,
                symbol=symbol,
                exchange=data.get("exchange", ""),
            )

        position_po.pos_long_td = data.get("pos_long_td") or 0
        position_po.pos_long_yd = data.get("pos_long_yd") or 0
        position_po.pos_short_td = data.get("pos_short_td") or 0
        position_po.pos_short_yd = data.get("pos_short_yd") or 0
        position_po.hold_price_long = Decimal(str(data.get("hold_price_long") or 0))
        position_po.hold_price_short = Decimal(str(data.get("hold_price_short") or 0))
        position_po.hold_profit_long = Decimal(str(data.get("hold_profit_long") or 0))
        position_po.hold_profit_short = Decimal(str(data.get("hold_profit_short") or 0))
        margin_long = Decimal(str(data.get("margin_long") or 0))
        margin_short = Decimal(str(data.get("margin_short") or 0))
        position_po.margin = margin_long + margin_short
        position_po.updated_at = datetime.now()

        session.add(position_po)
