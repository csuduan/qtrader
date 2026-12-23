"""
OrderCmdDao 单元测试

测试报单指令持久化 DAO 的核心功能，包括：
- 新增落库与字段往返（含预期价格/成交均价/订单ID列表）
- 同cmd_id覆盖（重复落库更新为最新状态）
- 异常吞并（save 不向上抛出）
"""

from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from qtrader.models.object import Direction, Offset, OrderType
from qtrader.models.po import AccountPo, OrderCmdPo
from qtrader.trader.dao.order_cmd_dao import OrderCmdDao
from qtrader.trader.order_cmd import OrderCmd
from qtrader.utils.async_database import (
    close_async_database,
    get_async_session,
    init_async_database,
)

CREATE_TIME = datetime(2026, 12, 23, 14, 44, 0)
FINISH_TIME = datetime(2026, 12, 23, 14, 44, 3)


@pytest.fixture
async def db(tmp_path):
    """初始化测试数据库"""
    await init_async_database(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    # 指令表存在指向账户表的外键，预先写入账户记录
    async with get_async_session() as session:
        session.add(AccountPo(account_id="TEST"))
    yield
    await close_async_database()


def _make_cmd(**overrides) -> OrderCmd:
    """构造已完成且有成交的指令"""
    cmd = OrderCmd(
        symbol="CFFEX.IC2703",
        direction=Direction.SELL,
        offset=Offset.OPEN,
        volume=1,
        price=6292.0,
        order_type=OrderType.MARKET,
        source="策略-StrAsym-IC01",
        remark="信号：开空头",
        signal_id="StrAsym-IC01.2026-12-23.1",
    )
    cmd.status = "FINISHED"
    cmd.finish_reason = "ALL_COMPLETED"
    cmd.filled_volume = 1
    cmd.filled_price = 6292.2
    cmd.all_order_ids = ["DQ.1", "DQ.2"]
    cmd.created_at = CREATE_TIME
    cmd.started_at = CREATE_TIME
    cmd.finished_at = FINISH_TIME
    for key, value in overrides.items():
        setattr(cmd, key, value)
    return cmd


async def _query_cmd(cmd_id: str) -> OrderCmdPo | None:
    async with get_async_session() as session:
        return (
            await session.execute(select(OrderCmdPo).filter_by(cmd_id=cmd_id))
        ).scalar_one_or_none()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_persists_all_fields(db):
    """落库字段往返"""
    cmd = _make_cmd()
    await OrderCmdDao().save("TEST", cmd)

    po = await _query_cmd(cmd.cmd_id)
    assert po is not None
    assert po.account_id == "TEST"
    assert po.symbol == "CFFEX.IC2703"
    assert po.direction == "SELL"
    assert po.offset == "OPEN"
    assert po.volume == 1
    assert po.order_type == "MARKET"
    assert po.price == Decimal("6292.0")
    assert po.filled_volume == 1
    assert po.filled_price == Decimal("6292.2")
    assert po.status == "FINISHED"
    assert po.finish_reason == "ALL_COMPLETED"
    assert po.source == "策略-StrAsym-IC01"
    assert po.remark == "信号：开空头"
    assert po.signal_id == "StrAsym-IC01.2026-12-23.1"
    assert po.order_ids == '["DQ.1", "DQ.2"]'
    assert po.created_at == CREATE_TIME
    assert po.finished_at == FINISH_TIME


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_overwrites_existing_cmd(db):
    """同cmd_id重复落库：覆盖为最新状态（不新增行）"""
    dao = OrderCmdDao()
    cmd = _make_cmd()
    await dao.save("TEST", cmd)

    cmd.filled_price = 6293.0
    await dao.save("TEST", cmd)

    rows = await _query_cmd(cmd.cmd_id)
    assert rows is not None and rows.filled_price == Decimal("6293.0")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_none_price_stored_as_null(db):
    """预期价格为空时落库为NULL"""
    cmd = _make_cmd(price=None)
    await OrderCmdDao().save("TEST", cmd)

    po = await _query_cmd(cmd.cmd_id)
    assert po is not None and po.price is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_swallows_exceptions(db, monkeypatch):
    """异常吞并：save不向上抛出"""

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def broken_session():
        raise RuntimeError("db down")
        yield None  # pragma: no cover

    monkeypatch.setattr(
        "qtrader.trader.dao.order_cmd_dao.get_async_session", lambda: broken_session()
    )
    await OrderCmdDao().save("TEST", _make_cmd())
