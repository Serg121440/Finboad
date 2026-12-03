"""Price scenarios in seller prices, per net buyout."""

from dataclasses import dataclass
from decimal import Decimal
from math import ceil


@dataclass(frozen=True)
class PriceScenario:
    """Rates are fractions of the seller price. Costs are positive amounts."""

    commission_rate: Decimal
    tax_rate: Decimal
    drr: Decimal
    unit_cost: Decimal
    logistics_per_buyout: Decimal
    other_per_buyout: Decimal
    historical_buyout: Decimal
    buyout: Decimal
    acquiring_rate: Decimal = Decimal(0)

    @property
    def logistics(self) -> Decimal:
        # Preserve the observed logistics per net buyout at the historical rate.
        # For a new rate, keep the implied logistics cost per order constant.
        return self.logistics_per_buyout * (self.historical_buyout / self.buyout)

    def minimum_price(self, margin: Decimal = Decimal(0)) -> int | None:
        """Whole rubles, rounded up to meet the target at the displayed price."""
        fixed = self.unit_cost + self.logistics + self.other_per_buyout
        retained = 1 - self.commission_rate - self.acquiring_rate - self.tax_rate - self.drr - margin
        if retained < 0 or (retained == 0 and fixed > 0):
            return None
        if fixed == 0:
            return 1
        return max(1, ceil(fixed / retained))

    def breakdown(self, price: Decimal) -> dict[str, Decimal]:
        """Positive revenue, negative charges and costs at a given price."""
        return {
            "Цена продавца": price,
            "Комиссия площадки": -price * self.commission_rate,
            "Эквайринг": -price * self.acquiring_rate,
            "Логистика": -self.logistics,
            "Прочие расходы МП": -self.other_per_buyout,
            "Себестоимость": -self.unit_cost,
            "Реклама": -price * self.drr,
            "Налоги и НДС": -price * self.tax_rate,
        }

    def drr_limit(self, price: Decimal, margin: Decimal) -> Decimal:
        """Maximum ad share at this price. A negative result means the target needs a higher price or lower costs."""
        lines = self.breakdown(price)
        return (sum(lines.values()) - lines["Реклама"]) / price - margin
