from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from dashboard.views import uploads


@pytest.mark.parametrize("marketplace, parser", [("ozon", uploads.ozon_pnl), ("wb", uploads.wb_pnl)])
def test_unreadable_report_shows_a_friendly_error_before_writing(monkeypatch, marketplace, parser):
    file = SimpleNamespace(name="Отчёт №123.xlsx")
    ui = Mock()
    ui.file_uploader.side_effect = lambda *args, key, **kwargs: {
        "oz_up": file, "wb_up": [file],
    }.get(key)
    ui.expander.side_effect = lambda *args, **kwargs: nullcontext()
    ui.selectbox.side_effect = lambda _, options: options[0]
    ui.button.return_value = True
    store = Mock()
    monkeypatch.setattr(uploads, "st", ui)
    monkeypatch.setattr(uploads, "store", store)
    monkeypatch.setattr(uploads, "access", lambda: SimpleNamespace(can_upload=True, can_manage_settings=False))
    monkeypatch.setattr(uploads, "cabinets_df", lambda: pd.DataFrame([{
        "id": 1, "marketplace": marketplace, "name": "Кабинет",
    }]))
    monkeypatch.setattr(parser, "read_report", Mock(side_effect=ValueError("internal parser error")))
    monkeypatch.setattr(uploads, "data_changed", Mock())

    uploads.render()

    (message,), _ = ui.error.call_args
    assert "повреждён" in message
    assert "internal parser error" not in message
    assert not store.mock_calls


def test_invalid_ozon_analytics_csv_never_updates_order_totals(monkeypatch):
    ui = Mock()
    ui.expander.return_value = nullcontext()
    ui.file_uploader.return_value.getvalue.return_value = b"invalid analytics CSV"
    store = Mock()
    monkeypatch.setattr(uploads, "st", ui)
    monkeypatch.setattr(uploads, "store", store)

    uploads._ozon_order_analytics(1)

    assert "Продажи моих товаров" in ui.error.call_args.args[0]
    assert not store.mock_calls
