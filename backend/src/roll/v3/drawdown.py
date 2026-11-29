"""Account-wide stop-loss scenarios for a frozen decision."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from roll.v3.execution import affordable_quantity, estimate_fees


ZERO = Decimal(0)


def stop_price(terms, option):
    risk = option.get("risk") or {}
    if option.get("subjective_version"):
        return Decimal(str(risk["stop_price"]))
    for value in (terms.get("stop_price"), risk.get("stop_price") if isinstance(risk, dict) else None):
        try:
            price = Decimal(str(value))
        except InvalidOperation:
            continue
        if price.is_finite() and price > 0:
            return price
    return None


@dataclass
class DrawdownCapacity:
    basis: dict
    enabled: bool
    limit: Decimal | None
    holding_losses: dict
    pending_loss: Decimal
    remaining: Decimal | None
    gaps: list

    @classmethod
    def from_inputs(cls, data, budget, shares, stops, rules):
        basis = dict(rules.drawdown_basis or {})
        peak = basis.get("peak")
        used = basis.get("used")
        amount = budget.max_drawdown_amount if budget else None
        fraction = budget.max_drawdown_fraction if budget else None
        enabled = amount is not None or fraction is not None
        limits = [v for v in (amount, Decimal(str(peak)) * fraction
                               if peak is not None and fraction is not None else None) if v is not None]
        limit = min(limits, default=None)
        gaps = []
        if used is None or peak is None:
            gaps.append("缺少可核验的账户估值，无法计量回撤")
        holding_losses = {}
        for symbol, quantity in shares.items():
            if quantity:
                distance = cls._distance(data, stops, symbol)
                holding_losses[symbol] = distance * quantity if distance is not None else None
                if distance is None:
                    gaps.append(f"{symbol} 持仓缺少估值或硬止损依据")
        pending_loss = ZERO
        for order in rules.reservations:
            if order.side != "BUY" or not (order.remaining or order.quantity):
                continue
            stop = order.stop_price or stops.get(order.symbol)
            if stop is None or not order.quantity:
                gaps.append(f"{order.symbol} 未结买入缺少股数或硬止损依据")
            else:
                # The outstanding cash amount includes the fees payable on the unfilled shares.
                pending_loss += max(ZERO, order.remaining - stop * order.quantity)
        remaining = None if gaps or limit is None else max(ZERO, limit - Decimal(str(used))
                    - sum(holding_losses.values(), ZERO) - pending_loss)
        return cls(basis, enabled, limit, holding_losses, pending_loss, remaining, gaps)

    @staticmethod
    def _distance(data, stops, symbol):
        security = data.securities.get(symbol)
        if security and security.close is not None and stops.get(symbol) is not None:
            close = Decimal(str(security.close))
            if close.is_finite() and close > 0:
                return max(ZERO, close - stops[symbol])
        return None

    def size(self, symbol, session, close, stop, quantity, execution):
        if not self.enabled:
            return quantity, []
        gaps = self.gaps.copy()
        if stop is None:
            gaps.append(f"{symbol} 缺少候选硬止损依据")
        if gaps:
            return 0, gaps
        if not self.remaining:
            return 0, ["账户回撤额度已用尽"]
        size = affordable_quantity(symbol, session, close, quantity, self.remaining, execution,
                                   unit_cost=max(ZERO, close - stop))
        return size, ["账户回撤余量低于最小买入单位及费用"] if not size else []

    def view(self, close, stop, quantity, fee, reasons):
        loss = max(ZERO, close - stop) * quantity if quantity and close and stop else ZERO if not quantity else None
        remaining_after = self.remaining - loss - fee if self.remaining is not None and loss is not None else None
        return {**self.basis, "limit": self.limit, "remaining": self.remaining, "remaining_after": remaining_after,
                "holding_losses": self.holding_losses, "pending_loss": self.pending_loss,
                "candidate_loss": loss, "estimated_fees": fee, "blocking_reasons": reasons}
