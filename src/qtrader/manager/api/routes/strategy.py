"""
策略管理API路由
提供策略CRUD、启停、参数配置接口
所有操作通过TradingManager路由到Trader
"""

import asyncio
from typing import Any, NoReturn

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response

from qtrader.manager.api.dependencies import get_trading_manager
from qtrader.manager.api.responses import error_response, success_response
from qtrader.manager.api.schemas import (
    StrategyBatchOpReq,
    StrategyStatusRes,
    StrategyUpdateReq,
)
from qtrader.manager.manager import TradingManager
from qtrader.utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/strategies", tags=["策略管理"])


# ============ 辅助函数 ============


def _handle_trader_not_found(account_id: str) -> NoReturn:
    """处理Trader未找到的情况"""
    logger.warning(f"Trader [{account_id}] 未找到或未连接")
    raise HTTPException(status_code=404, detail=f"Trader [{account_id}] 未找到或未连接")


def _handle_strategy_error(operation: str, strategy_id: str, error: Exception) -> NoReturn:
    """处理策略操作错误"""
    logger.error("{}策略 [{}] 失败: {!r}", operation, strategy_id, error)
    raise HTTPException(status_code=500, detail=f"{operation}策略失败: {error}")


@router.get("")
async def list_strategies(
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    获取策略列表

    Args:
        account_id: 账户ID

    Returns:
        list[StrategyRes]: 策略状态列表
    """
    try:
        strategies = await trading_manager.list_strategies(account_id)
        return success_response(data=strategies)
    except Exception as e:
        logger.exception("获取策略列表失败")
        return error_response(message=f"获取策略列表失败: {e}")


@router.get("/{strategy_id}")
async def get_strategy(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    获取指定策略状态

    Args:
        strategy_id: 策略ID
        account_id: 账户ID

    Returns:
        StrategyRes: 策略状态
    """
    try:
        result = await trading_manager.get_strategy(account_id, strategy_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"策略不存在: {strategy_id}")
        return success_response(data=result)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("获取策略状态失败")
        return error_response(message=f"获取策略状态失败: {e}")


@router.get("/{strategy_id}/indicators")
async def get_strategy_indicators(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    获取策略当日盘中指标数据（用于指标走势图，解释信号产生原因）

    Args:
        strategy_id: 策略ID
        account_id: 账户ID

    Returns:
        指标数据（trading_day/mode/params/bars/hv/events），策略不支持或未初始化时为null
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.send_request(
            "get_strategy_indicators",
            {"strategy_id": strategy_id},
            timeout=10.0,
        )
        return success_response(data=result)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("获取策略指标数据失败")
        return error_response(message=f"获取策略指标数据失败: {e}")


@router.post("/{strategy_id}/start")
async def start_strategy(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    启动指定策略

    Args:
        strategy_id: 策略ID
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        success = await trading_manager.start_strategy(account_id, strategy_id)
        if success:
            return success_response(message=f"策略 {strategy_id} 启动成功")
        else:
            raise HTTPException(status_code=400, detail=f"启动策略失败: {strategy_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("启动策略失败")
        return error_response(message=f"启动策略失败: {e}")


@router.post("/{strategy_id}/stop")
async def stop_strategy(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    停止指定策略

    Args:
        strategy_id: 策略ID
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        success = await trading_manager.stop_strategy(account_id, strategy_id)
        if success:
            return success_response(message=f"策略 {strategy_id} 停止成功")
        else:
            raise HTTPException(status_code=400, detail=f"停止策略失败: {strategy_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("停止策略失败")
        return error_response(message=f"停止策略失败: {e}")


@router.post("/start-all")
async def start_all_strategies(
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    启动所有已启用的策略

    Args:
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        success = await trading_manager.start_all_strategies(account_id)
        if success:
            return success_response(message="已启动所有策略")
        else:
            return error_response(message="启动策略失败")
    except Exception as e:
        logger.exception("启动策略失败")
        return error_response(message=f"启动策略失败: {e}")


@router.post("/stop-all")
async def stop_all_strategies(
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    停止所有策略

    Args:
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        success = await trading_manager.stop_all_strategies(account_id)
        if success:
            return success_response(message="已停止所有策略")
        else:
            return error_response(message="停止策略失败")
    except Exception as e:
        logger.exception("停止策略失败")
        return error_response(message=f"停止策略失败: {e}")


@router.post("/batch")
async def batch_operate_strategies(
    request: StrategyBatchOpReq,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    批量操作策略

    Args:
        request: 批量操作请求
        account_id: 账户ID

    Returns:
        操作结果，包含成功和失败的策略列表
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        results: dict[str, list[str | dict[str, str]]] = {"success": [], "failed": []}

        for strategy_id in request.strategy_ids:
            try:
                if request.operation == "start":
                    success = await trading_manager.start_strategy(account_id, strategy_id)
                elif request.operation == "stop":
                    success = await trading_manager.stop_strategy(account_id, strategy_id)
                elif request.operation == "restart":
                    await trading_manager.stop_strategy(account_id, strategy_id)
                    await asyncio.sleep(0.5)
                    success = await trading_manager.start_strategy(account_id, strategy_id)
                else:
                    raise HTTPException(
                        status_code=400, detail=f"不支持的操作类型: {request.operation}"
                    )

                if success:
                    results["success"].append(strategy_id)
                else:
                    results["failed"].append({"id": strategy_id, "reason": "操作失败"})
            except Exception as e:
                results["failed"].append({"id": strategy_id, "reason": str(e)})

        return success_response(
            data=results,
            message=f"批量{request.operation}完成: 成功{len(results['success'])}个, 失败{len(results['failed'])}个",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("批量操作策略失败")
        return error_response(message=f"批量操作策略失败: {e}")


@router.patch("/{strategy_id}")
async def update_strategy(
    strategy_id: str,
    request: StrategyUpdateReq,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    更新策略参数或信号

    Args:
        strategy_id: 策略ID
        request: 更新请求
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        # 更新策略参数
        params = request.params
        if params:
            result = await trader.update_strategy_params(strategy_id, params)
            if not result.get("success"):
                return error_response(message=result.get("message", "更新参数失败"))

        # 如果需要重启策略
        if request.restart:
            await trading_manager.stop_strategy(account_id, strategy_id)
            await asyncio.sleep(0.5)
            await trading_manager.start_strategy(account_id, strategy_id)

        return success_response(message=f"策略 {strategy_id} 参数更新成功")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("更新策略参数失败")
        return error_response(message=f"更新策略参数失败: {e}")


@router.post("/{strategy_id}/update-signal")
async def update_strategy_signal(
    strategy_id: str,
    signal: dict[str, Any] | None = Body(None, description="信号数据，不传或传空表示清除信号"),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    更新策略信号

    Args:
        strategy_id: 策略ID
        signal: 信号数据，不传或 side=0 表示清除信号
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        # 如果 signal 为空或 side=0，清除信号
        if not signal or signal.get("side") == 0:
            result = await trader.clear_strategy_signal(strategy_id)
            if not result.get("success"):
                return error_response(message=result.get("message", "清除信号失败"))
            return success_response(message=f"策略 {strategy_id} 信号已清除")

        result = await trader.update_strategy_signal(strategy_id, signal)
        if not result.get("success"):
            return error_response(message=result.get("message", "更新信号失败"))

        return success_response(message=f"策略 {strategy_id} 信号更新成功")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("更新策略信号失败")
        return error_response(message=f"更新策略信号失败: {e}")


@router.post("/{strategy_id}/delete-signal")
async def delete_strategy_signal(
    strategy_id: str,
    signal_id: str = Body(..., embed=True, description="要删除的信号ID"),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    删除单条策略信号（仅限已了结且无在途指令的信号）

    Args:
        strategy_id: 策略ID
        signal_id: 信号ID
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.delete_strategy_signal(strategy_id, signal_id)
        if not result.get("success"):
            return error_response(message=result.get("message", "删除信号失败"))

        return success_response(message=f"策略 {strategy_id} 信号已删除")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("删除策略信号失败")
        return error_response(message=f"删除策略信号失败: {e}")


@router.post("/{strategy_id}/update-position")
async def update_strategy_position(
    strategy_id: str,
    position: dict[str, Any] = Body(..., description="持仓数据 {pos_long, pos_short, pos_price}"),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    更新策略持仓（独立接口）

    Args:
        strategy_id: 策略ID
        position: 持仓数据 {pos_long, pos_short, pos_price}
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.update_strategy_position(strategy_id, position)
        if not result.get("success"):
            return error_response(message=result.get("message", "更新持仓失败"))

        return success_response(message=f"策略 {strategy_id} 持仓更新成功")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("更新策略持仓失败")
        return error_response(message=f"更新策略持仓失败: {e}")


@router.get("/{strategy_id}/status")
async def get_strategy_status(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> StrategyStatusRes:
    """
    获取策略详细状态

    Args:
        strategy_id: 策略ID
        account_id: 账户ID

    Returns:
        StrategyStatusRes: 策略状态
    """
    try:
        result = await trading_manager.get_strategy(account_id, strategy_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"策略不存在: {strategy_id}")
        return StrategyStatusRes(**result)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("获取策略状态失败: {!r}", e)
        raise HTTPException(status_code=500, detail=f"获取策略状态失败: {e}") from e


@router.get("/{strategy_id}/params")
async def get_strategy_params(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    获取策略参数（用于前端显示）
    - params_file: 参数文件路径（默认显示）
    - params: 详细参数字典（悬浮显示）
    - summary: 关键参数摘要

    Args:
        strategy_id: 策略ID
        account_id: 账户ID

    Returns:
        StrategyParamsRes: 策略参数
    """
    try:
        from qtrader.manager.api.schemas import StrategyParamsRes

        result = await trading_manager.get_strategy(account_id, strategy_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"策略不存在: {strategy_id}")

        config = result.get("config", {})
        params = result.get("params", {})

        # 构建关键参数摘要
        summary = {}
        if "symbol" in params:
            summary["symbol"] = params["symbol"]
        if "volume_per_trade" in params:
            summary["volume"] = params["volume_per_trade"]
        if "take_profit_pct" in params:
            summary["tp"] = params["take_profit_pct"]
        if "stop_loss_pct" in params:
            summary["sl"] = params["stop_loss_pct"]

        params_res = StrategyParamsRes(
            strategy_id=strategy_id,
            params_file=config.get("params_file"),
            params=params,
            summary=summary,
        )
        return success_response(data=params_res.model_dump())
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("获取策略参数失败")
        return error_response(message=f"获取策略参数失败: {e}")


@router.post("/replay-all")
async def replay_all_strategies(
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    回播所有有效策略行情

    流程：
    1. 暂停所有策略交易，暂停接收实时tick、bar推送
    2. 执行每个策略初始化方法
    3. 从网关获取kline
    4. 从kline中选出当前交易日的bar(按时间排序)
    5. 循环调用on_bar()
    6. 恢复策略交易，接收实时tick、bar推送

    Args:
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        # 通过trading_manager获取trader
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        # 通过socket发送回播请求到Trader进程
        response = await trader.send_request(
            "replay_all_strategies",
            {},
            timeout=120.0,  # 回播可能需要较长时间
        )

        if response is None:
            return error_response(message="回播请求失败：无响应")

        if isinstance(response, dict) and response.get("success"):
            return success_response(
                message="回播完成",
                data={
                    "replayed_count": response.get("replayed_count", 0),
                    "skipped_count": response.get("skipped_count", 0),
                },
            )
        else:
            error_msg = (
                response.get("message", "回播失败") if isinstance(response, dict) else "回播失败"
            )
            return error_response(message=error_msg)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("回播策略失败")
        return error_response(message=f"回播策略失败: {e}")


@router.post("/{strategy_id}/trading-status")
async def set_strategy_trading_status(
    strategy_id: str,
    request: dict[str, Any] = Body(..., description="交易状态设置"),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    设置策略交易状态（统一接口）

    支持同时设置开仓和平仓状态：
    - opening_paused: 暂停/恢复开仓
    - closing_paused: 暂停/恢复平仓

    Args:
        strategy_id: 策略ID
        request: {"opening_paused": boolean, "closing_paused": boolean}
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.set_strategy_trading_status(strategy_id, request)
        if result.get("success"):
            # 构建详细的成功消息
            changes = []
            if "opening_paused" in request:
                status = "暂停" if request["opening_paused"] else "恢复"
                changes.append(f"开仓已{status}")
            if "closing_paused" in request:
                status = "暂停" if request["closing_paused"] else "恢复"
                changes.append(f"平仓已{status}")
            message = f"策略 {strategy_id} " + ", ".join(changes) + "成功"
            return success_response(message=message, data=result.get("data"))
        else:
            return error_response(message=result.get("message", "设置交易状态失败"))
    except Exception as e:
        logger.exception("设置策略交易状态失败")
        return error_response(message=f"设置交易状态失败: {e}")


@router.post("/{strategy_id}/enable")
async def enable_strategy(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """启用策略"""
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.enable_strategy(strategy_id)
        if result.get("success"):
            return success_response(message=f"策略 {strategy_id} 启用成功")
        else:
            return error_response(message=result.get("message", "启用策略失败"))
    except Exception as e:
        logger.exception("启用策略失败")
        return error_response(message=f"启用策略失败: {e}")


@router.post("/{strategy_id}/disable")
async def disable_strategy(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """禁用策略"""
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.disable_strategy(strategy_id)
        if result.get("success"):
            return success_response(message=f"策略 {strategy_id} 禁用成功")
        else:
            return error_response(message=result.get("message", "禁用策略失败"))
    except Exception as e:
        logger.exception("禁用策略失败")
        return error_response(message=f"禁用策略失败: {e}")


@router.post("/{strategy_id}/init")
async def init_strategy(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    初始化策略
    调用策略的 init() 方法
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.init_strategy(strategy_id)
        if result.get("success"):
            return success_response(message=f"策略 {strategy_id} 初始化成功")
        else:
            return error_response(message=result.get("message", "初始化策略失败"))
    except Exception as e:
        logger.exception("初始化策略失败")
        return error_response(message=f"初始化策略失败: {e}")


@router.get("/{strategy_id}/order-cmds")
async def get_strategy_order_cmds(
    strategy_id: str,
    account_id: str = Query(..., description="账户ID"),
    status: str | None = Query(None, description="状态过滤: active/finished"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """获取策略的报单指令历史"""
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.get_strategy_order_cmds(strategy_id, status)
        if result is not None:
            return success_response(data=result)
        else:
            return error_response(message="获取报单指令失败")
    except Exception as e:
        logger.exception("获取策略报单指令失败")
        return error_response(message=f"获取报单指令失败: {e}")


@router.post("/{strategy_id}/send-order-cmd")
async def send_strategy_order_cmd(
    strategy_id: str,
    request: dict[str, Any] = Body(..., description="订单指令数据"),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    发送策略报单指令

    通过策略的 send_order_cmd 方法发送订单指令

    Args:
        strategy_id: 策略ID
        request: {
            "symbol": "合约代码",
            "direction": "BUY/SELL",
            "offset": "OPEN/CLOSE/CLOSETODAY",
            "volume": 手数,
            "price": 目标价格 (0表示市价)
        }
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        from qtrader.models.object import Direction, Offset

        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        # 验证请求参数
        symbol = request.get("symbol")
        direction = request.get("direction")
        offset = request.get("offset")
        volume = request.get("volume")
        price = request.get("price", 0)

        if not symbol or not direction or not offset or volume is None:
            return error_response(message="缺少必要参数: symbol, direction, offset, volume")

        # 验证方向
        if direction not in ["BUY", "SELL"]:
            return error_response(message="direction 必须是 BUY 或 SELL")

        # 验证开平
        if offset not in ["OPEN", "CLOSE", "CLOSETODAY"]:
            return error_response(message="offset 必须是 OPEN, CLOSE 或 CLOSETODAY")

        # 验证手数
        try:
            volume = int(volume)
            if volume <= 0:
                return error_response(message="volume 必须大于0")
        except (ValueError, TypeError):
            return error_response(message="volume 必须是整数")

        # 验证价格
        try:
            price = float(price) if price is not None else 0
        except (ValueError, TypeError):
            return error_response(message="price 必须是数字")

        # 构造订单指令
        from qtrader.trader.order_cmd import OrderCmd

        order_cmd = OrderCmd(
            symbol=symbol,
            direction=Direction(direction),
            offset=Offset(offset),
            volume=volume,
            price=price,
            source=f"手动-{strategy_id}",
        )

        # 发送到Trader进程
        result = await trader.send_request(
            "send_strategy_order_cmd",
            {"strategy_id": strategy_id, "order_cmd": order_cmd.to_dict()},
            timeout=10.0,
        )

        if result and result.get("success"):
            return success_response(
                message=f"策略 {strategy_id} 报单指令已发送", data={"cmd_id": order_cmd.cmd_id}
            )
        else:
            return error_response(
                message=result.get("message", "发送报单指令失败") if result else "发送报单指令失败"
            )

    except Exception as e:
        logger.exception("发送策略报单指令失败")
        return error_response(message=f"发送报单指令失败: {e}")


@router.post("/{strategy_id}/update-position-detail")
async def update_strategy_position_detail(
    strategy_id: str,
    position: dict[str, Any] = Body(
        ...,
        description="持仓详情数据 {symbol, pos_long_td, pos_long_yd, pos_short_td, pos_short_yd, hold_price_long, hold_price_short, close_profit}",
    ),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    更新策略持仓详情（单个合约）

    Args:
        strategy_id: 策略ID
        position: 持仓详情数据
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        result = await trader.send_request(
            "update_strategy_position_detail",
            {"strategy_id": strategy_id, "position": position},
            timeout=10.0,
        )

        if result and result.get("success"):
            return success_response(message=f"策略 {strategy_id} 持仓更新成功")
        else:
            return error_response(
                message=result.get("message", "更新持仓失败") if result else "更新持仓失败"
            )

    except Exception as e:
        logger.exception("更新策略持仓详情失败")
        return error_response(message=f"更新持仓详情失败: {e}")


@router.post("/{strategy_id}/delete-position")
async def delete_strategy_position(
    strategy_id: str,
    data: dict[str, Any] = Body(..., description="{symbol: 合约代码}"),
    account_id: str = Query(..., description="账户ID"),
    trading_manager: TradingManager = Depends(get_trading_manager),
) -> Response:
    """
    删除策略持仓（清空单个合约持仓）

    Args:
        strategy_id: 策略ID
        data: {symbol: 合约代码}
        account_id: 账户ID

    Returns:
        操作结果
    """
    try:
        trader = trading_manager.get_trader(account_id)
        if not trader:
            _handle_trader_not_found(account_id)

        symbol = data.get("symbol")
        if not symbol:
            return error_response(message="合约代码不能为空")

        result = await trader.send_request(
            "delete_strategy_position",
            {"strategy_id": strategy_id, "symbol": symbol},
            timeout=10.0,
        )

        if result and result.get("success"):
            return success_response(message=f"策略 {strategy_id} {symbol} 持仓已删除")
        else:
            return error_response(
                message=result.get("message", "删除持仓失败") if result else "删除持仓失败"
            )

    except Exception as e:
        logger.exception("删除策略持仓失败")
        return error_response(message=f"删除持仓失败: {e}")
