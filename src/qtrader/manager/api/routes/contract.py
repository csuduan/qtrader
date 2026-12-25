"""
合约信息相关API路由
"""

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import select

from qtrader.app_context import get_app_context
from qtrader.manager.api.responses import error_response, success_response
from qtrader.models.po import ContractPo
from qtrader.utils.async_database import get_async_database
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/contract", tags=["合约"])


@router.get("/list")
async def get_contracts(
    request: Request,
    exchange_id: str | None = Query(None, description="交易所筛选"),
    product_type: str | None = Query(None, description="产品类型筛选"),
    symbol_keyword: str | None = Query(None, description="合约代码关键词"),
    is_main: bool | None = Query(None, description="是否主力合约筛选"),
    account_id: str | None = Query(None, description="账户ID，不传则查询所有账户"),
) -> Response:
    """
    获取合约列表

    支持按交易所、产品类型、合约代码关键词、是否主力筛选
    从合约数据库(ContractPo)中查询合约信息
    """
    try:
        db = get_async_database()
        if not db:
            return error_response(code=500, message="数据库未初始化")

        async with db.get_session() as session:
            stmt = select(ContractPo)

            # 应用筛选条件
            if exchange_id:
                stmt = stmt.filter(ContractPo.exchange_id == exchange_id)

            if product_type:
                stmt = stmt.filter(ContractPo.product_type == product_type)

            if symbol_keyword:
                # 大小写不敏感：品种代码大小写因交易所而异（如INE.bc vs CZCE.AP）
                stmt = stmt.filter(ContractPo.symbol.ilike(f"%{symbol_keyword}%"))

            if is_main is not None:
                stmt = stmt.filter(ContractPo.is_main == is_main)

            # 只查询活跃合约
            stmt = stmt.filter(ContractPo.is_active.is_(True))

            # 按交易所和合约代码排序
            stmt = stmt.order_by(ContractPo.exchange_id, ContractPo.symbol)

            contracts = (await session.execute(stmt)).scalars().all()

            # 转换字段名称以兼容前端
            result = [
                {
                    "symbol": c.symbol,
                    "exchange_id": c.exchange_id,
                    "name": c.instrument_name or "",
                    "product_type": c.product_type,
                    "volume_multiple": c.volume_multiple,
                    "price_tick": float(c.price_tick) if c.price_tick else 0.01,
                    "exchange_margin": float(c.exchange_margin) if c.exchange_margin else None,
                    "margin_rate": float(c.margin_rate) if c.margin_rate else None,
                    "trading_time_day": c.trading_time_day,
                    "trading_time_night": c.trading_time_night,
                    "min_volume": c.min_volume,
                    "min_open_volume": c.min_open_volume,
                    "option_strike": float(c.option_strike) if c.option_strike else None,
                    "option_underlying": c.option_underlying,
                    "option_type": c.option_type,
                    "is_main": c.is_main,
                    "update_date": c.update_date,
                    "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                }
                for c in contracts
            ]

        return success_response(data=result, message="获取成功")
    except Exception as e:
        logger.exception("获取合约列表失败")
        return error_response(code=500, message=f"获取合约列表失败: {e}")


@router.get("/exchanges")
async def get_exchanges(request: Request) -> Response:
    """
    获取可用的交易所列表

    返回数据库中存在的交易所及其合约数量
    """
    try:
        db = get_async_database()
        if not db:
            return error_response(code=500, message="数据库未初始化")

        async with db.get_session() as session:
            # 从数据库统计每个交易所的活跃合约数量
            contracts = (
                await session.execute(
                    select(ContractPo.exchange_id).filter(ContractPo.is_active.is_(True))
                )
            ).all()

            exchange_counts: dict[str, int] = {}
            for (ex_id,) in contracts:
                if ex_id:
                    exchange_counts[ex_id] = exchange_counts.get(ex_id, 0) + 1

        # 转换为列表格式
        data: list[dict[str, str | int]] = [
            {"exchange_id": ex_id, "contract_count": count}
            for ex_id, count in exchange_counts.items()
        ]
        data.sort(key=lambda x: x["exchange_id"])

        return success_response(data=data, message="获取成功")
    except Exception as e:
        logger.exception("获取交易所列表失败")
        return error_response(code=500, message=f"获取交易所列表失败: {e}")


@router.post("/refresh")
async def refresh_contracts(
    request: Request,
    account_id: str | None = Query(None, description="账户ID，不传则刷新所有账户"),
) -> Response:
    """
    强制刷新合约信息

    通知Trader进程从网关接口重新查询合约信息并更新数据库
    """
    try:
        ctx = get_app_context()
        trading_manager = ctx.get_trading_manager()

        if not trading_manager:
            return error_response(code=500, message="交易管理器未初始化")

        result = await trading_manager.refresh_contracts(account_id)

        # 检查是否有任何成功的刷新
        any_success = any(r.get("success", False) for r in result.get("results", {}).values())

        if any_success:
            return success_response(data=result, message="合约信息刷新成功")
        else:
            return error_response(code=500, message="合约信息刷新失败")
    except Exception as e:
        logger.exception("刷新合约信息失败")
        return error_response(code=500, message=f"刷新合约信息失败: {e}")
