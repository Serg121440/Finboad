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
    assert [r.get("buyer_amount") for r in orders] == [Decimal("200.50"), None, Decimal("89.99")]


def test_price_requires_full_line_match_even_when_the_rest_of_the_day_has_prices():
    day = date(2026, 12, 3)
    report = ("Номер отправления;SKU;Количество;Код валюты покупателя;Оплачено покупателем\n"
              "p;1;2;RUB;15,20\np;2;1;RUB;101\nq;3;1;RUB;45\nq;3;1;BYN;33\n")
    rows = [dict(date=day, posting=p, sku=s, qty=q) for p, s, q in [("p", "1", 2), ("p", "2", 3), ("q", "3", 1)]]
    assert posting_buyer_totals([report], rows, day, day) == {}
    assert [r.get("buyer_amount") for r in rows] == [Decimal("30.40"), None, None]


def test_analytics_units_require_valid_days_and_preserve_explicit_zero(monkeypatch):
    from sources.ozon_api import SellerClient

    seller = SellerClient("test", "test")
    day = date(2026, 12, 3)
    row = {"dimensions": [{"id": day.isoformat()}], "metrics": [0]}
    rows = [row]

    def response(path, payload, retries):
        assert path == "/v1/analytics/data"
        assert payload["dimension"] == ["day"] and payload["metrics"] == ["ordered_units"]
        return {"result": {"data": rows}}

    monkeypatch.setattr(seller, "post", response)
    assert seller.ordered_units(day, day) == {day: 0}
    for bad in [-1, 1.5, True]:
        row["metrics"] = [bad]
        with pytest.raises(ValueError):
            seller.ordered_units(day, day)
    row["metrics"] = [5]
    rows.append(row)
    with pytest.raises(ValueError):
        seller.ordered_units(day, day)
