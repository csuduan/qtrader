"""
报单指令持久化DAO（仅落库有成交的指令，按cmd_id去重）
"""

import json
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from qtrader.models.po import OrderCmdPo
from qtrader.trader.order_cmd import OrderCmd
from qtrader.utils.async_database import fetch_one, get_async_session
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)


class OrderCmdDao:
    """报单指令数据访问对象"""

    @logger.catch(message="持久化报单指令失败")
    async def save(self, account_id: str, cmd: OrderCmd) -> None:
        """
        持久化报单指令（已存在则覆盖为最新状态）

        Args:
            account_id: 账户ID
            cmd: 报单指令状态机
        """
        async with get_async_session() as session:
            await self._save_with_session(session, account_id, cmd)

    async def _save_with_session(
        self, session: AsyncSession, account_id: str, cmd: OrderCmd
    ) -> None:
        """在指定会话中持久化报单指令"""
        po = await fetch_one(session, select(OrderCmdPo).filter_by(cmd_id=cmd.cmd_id))
        if po is None:
            po = OrderCmdPo(cmd_id=cmd.cmd_id, account_id=account_id)
            session.add(po)

        po.symbol = cmd.symbol
        po.direction = cmd.direction.value
        po.offset = cmd.offset.value
        po.volume = cmd.volume
        po.order_type = cmd.order_type.value
        po.price = Decimal(str(cmd.price)) if cmd.price is not None else None
        po.filled_volume = cmd.filled_volume
        po.filled_price = Decimal(str(cmd.filled_price)) if cmd.filled_price else None
        po.status = str(cmd.status)
        po.finish_reason = cmd.finish_reason
        po.source = cmd.source
        po.remark = cmd.remark
        po.signal_id = cmd.signal_id
        po.order_ids = json.dumps(cmd.all_order_ids)
        po.created_at = cmd.created_at
        po.started_at = cmd.started_at
        po.finished_at = cmd.finished_at
        logger.debug(f"报单指令已持久化: {cmd.cmd_id} 成交{cmd.filled_volume}@{cmd.filled_price}")
