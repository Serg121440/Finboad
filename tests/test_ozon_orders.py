from datetime import date
from decimal import Decimal

import pytest

from pnl.ozon import posting_buyer_totals, read_order_analytics


def test_analytics_import_reads_only_the_buyer_price_metric():
    first, second = date(2026, 12, 1), date(2026, 12, 2)
    csv = (
        '"дата";2026-12-01;2026-12-02\n'
        '"Заказано на сумму (по предельной цене), ₽";12863723;49\n'
        '"Заказано на сумму (по цене реализации), ₽";"6 427 057,15";0\n'
    )
    assert read_order_analytics(csv.encode("utf-8-sig")) == {first: Decimal("6427057.15"), second: Decimal(0)}
    with pytest.raises(ValueError):
        read_order_analytics("\n".join(csv.splitlines()[:2]).encode())


def test_postings_use_buyer_price_and_do_not_return_partial_days():
    first, second, third = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    header = "Номер отправления;SKU;Количество;Код валюты покупателя;Оплачено покупателем;Сумма для расчета тарифа\n"
    fbo = header + "first;123;2;RUB;100,25;900\nsecond;999;1;BYN;3;600\n"
    fbs = header + "third;810;1;RUB;89,99;150\n"
    orders = [
        {"date": first, "posting": "first", "sku": "123", "qty": 2},
        {"date": second, "posting": "second", "sku": "999", "qty": 1},
        {"date": first, "posting": "third", "sku": "810", "qty": 1},
    ]
    assert posting_buyer_totals([fbo, fbs], orders, first, third) == {
        first: Decimal("290.49"), third: Decimal(0),
    }
