"""A-share lot sizing and the next eligible Shanghai trading session."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN

from roll.market.calendar import LAST_NOTICE_DAY, is_session


def round_lot(quantity: Decimal, lot: int = 100) -> int:
    if lot <= 0 or quantity < 0:
        raise ValueError("无效的整手单位或数量")
    return int((quantity / lot).to_integral_value(rounding=ROUND_DOWN)) * lot


def next_trading_day(day: date, extension=None) -> date:
    candidate = day + timedelta(days=1)
    if extension is not None:
        next_verified = min((value for value in extension if value > day.isoformat()), default=None)
        while candidate <= LAST_NOTICE_DAY:
            if is_session(candidate, extension):
                return candidate
            candidate += timedelta(days=1)
        if next_verified is None:
            raise ValueError(f"缺少 {candidate.year} 年已核实的下一交易日")
        return date.fromisoformat(next_verified)
    while not is_session(candidate):
        candidate += timedelta(days=1)
    return candidate
