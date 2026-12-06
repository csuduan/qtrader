"""
策略盘中指标采集器

在策略 on_bar 过程中写入当日关键指标数据（M1 bar、指标序列值、判定快照、
信号开平仓事件），init 时重置，仅保留当前交易日数据。
Manager 通过 IPC 查询后供前端画指标走势图，用于解释信号产生原因。
"""

from datetime import datetime
from typing import Any

from qtrader.models.object import BarData


class IndicatorManager:
    """策略盘中指标采集器（内存态，不持久化）"""

    def __init__(self) -> None:
        self.active: bool = False
        self.trading_day: str = ""
        self.symbol: str = ""
        self.mode: int = 0
        self.params: dict[str, Any] = {}
        self.bars: list[dict[str, Any]] = []
        self.hv: dict[str, Any] = {}
        self.summary: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []

    def reset(
        self,
        trading_day: datetime,
        symbol: str,
        mode: int,
        params: dict[str, Any],
        *,
        keep_history: bool = False,
    ) -> None:
        """重置采集器（策略init/回播时调用，随后由on_bar重建当日数据）

        Args:
            keep_history: 分段回放的后续段保留前段的bars/events（跨日回放拼接完整行情），
                判定快照（hv/summary）为当日口径，仍重置
        """
        self.active = True
        self.trading_day = trading_day.strftime("%Y-%m-%d")
        self.symbol = symbol
        self.mode = mode
        self.params = params
        if not keep_history:
            self.bars = []
            self.events = []
        self.hv = {}
        self.summary = {}

    def clear(self) -> None:
        """清空数据并停用（换月等场景，待重新init后恢复采集）"""
        self.active = False
        self.bars = []
        self.hv = {}
        self.summary = {}
        self.events = []

    def record_bar(self, bar: BarData, *, digits: int = 2, **series: float | None) -> None:
        """
        记录一根当日M1 bar及该时点各指标序列值

        Args:
            bar: 当日M1 bar
            digits: 序列值保留小数位（RSI用2位，ASYM等小量值用6位）
            series: 指标序列键值对（如 rsi_short/rsi_long/asym），None表示该时点无值
        """
        if not self.active:
            return
        point = {
            "time": bar.datetime.strftime("%H:%M"),
            "date": bar.datetime.strftime("%m-%d"),
            "open": bar.open_price,
            "high": bar.high_price,
            "low": bar.low_price,
            "close": bar.close_price,
        }
        for key, value in series.items():
            point[key] = round(value, digits) if value is not None else None
        # 回播与实时行情可能重叠，同一分钟覆盖而非重复追加
        if self.bars and self.bars[-1]["time"] == point["time"]:
            self.bars[-1] = point
        else:
            self.bars.append(point)

    def update_hv(self, **fields: Any) -> None:
        """更新高波模式判定快照（昨收/今开/09:45判定结果等）"""
        if not self.active:
            return
        self.hv.update(fields)

    def update_summary(self, **fields: Any) -> None:
        """更新通用判定快照（ASYM等策略的信号判定依据）"""
        if not self.active:
            return
        self.summary.update(fields)

    def record_event(
        self, t: str, event_type: str, side: int, price: float, reason: str = "", date: str = ""
    ) -> None:
        """记录信号事件（ENTRY开信号/EXIT信号结束），date供多日数据导出时拼接日期前缀"""
        if not self.active:
            return
        self.events.append(
            {
                "time": t,
                "date": date,
                "type": event_type,
                "side": side,
                "price": price,
                "reason": reason,
            }
        )

    def to_dict(self) -> dict[str, Any] | None:
        """导出指标数据（未初始化返回None）；跨多日时time带日期前缀以区分同一天的时刻"""
        if not self.active:
            return None
        bars: list[dict[str, Any]] = self.bars
        events: list[dict[str, Any]] = self.events
        if len({p["date"] for p in self.bars}) > 1:
            bars = [{**p, "time": f"{p['date']} {p['time']}"} for p in self.bars]
            events = [
                {**e, "time": f"{e['date']} {e['time']}"} if e.get("date") else e
                for e in self.events
            ]
        return {
            "trading_day": self.trading_day,
            "symbol": self.symbol,
            "mode": self.mode,
            "params": self.params,
            "bars": bars,
            "hv": self.hv or None,
            "summary": self.summary or None,
            "events": events,
        }
