"""Commission tariffs for pricing scenarios. Effective charges come from the ledger."""

from collections import defaultdict
from math import isfinite

OZON_SCHEMES = {"FBO": "sales_percent_fbo", "FBS": "sales_percent_fbs",
                "realFBS": "sales_percent_rfbs", "FBP": "sales_percent_fbp"}
WB_SCHEMES = {"FBW": "paidStorageKgvp", "FBS": "kgvpMarketplace", "DBS/DBW": "kgvpSupplier",
              "EDBS": "kgvpSupplierExpress", "C&C": "kgvpPickup", "Бронирование": "kgvpBooking"}


def subject_key(name: object) -> str:
    return " ".join(name.casefold().split()) if isinstance(name, str) else ""


def _rates(target: str, values: dict, fields: dict[str, str]) -> list[dict]:
    rows = []
    for scheme, field in fields.items():
        value = values.get(field)
        if value is None or isinstance(value, bool):
            continue
        try:
            rate = float(str(value).replace(",", "."))
        except ValueError:
            continue
        if isfinite(rate) and 0 <= rate <= 100:
            rows.append({"target": target, "scheme": scheme, "percent": rate})
    return rows


def ozon_rates(items: list[dict]) -> list[dict]:
    return [rate for item in items if item.get("offer_id")
            for rate in _rates(str(item["offer_id"]), item.get("commissions") or {}, OZON_SCHEMES)]


def wb_rates(report: list[dict]) -> list[dict]:
    # Existing WB catalog entries use the subject name from the realization report.
    # Name alone cannot identify a subject if the tariff API has multiple IDs for it.
    subjects = defaultdict(dict)
    for item in report:
        key = subject_key(item.get("subjectName"))
        subject_id = item.get("subjectID")
        if key and subject_id:
            subjects[key][subject_id] = item
    return [rate for key, items in subjects.items() if len(items) == 1
            for rate in _rates(key, next(iter(items.values())), WB_SCHEMES)]
