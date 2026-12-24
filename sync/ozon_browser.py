"""Use the Mac's Ozon browser session to service Finboard analytics requests."""

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import Page, sync_playwright

OZON = "https://seller.ozon.ru/app/analytics/graphs"
FINBOARD = "https://finboad.relaxdev.ru/api/ozon-analytics"
CONNECTION = Path.home() / "Library/Application Support/Finboard/ozon-connection.json"
STORES = {"181414": "Ozon · KMSsport", "230622": "Ozon · Перфетто"}
GRAPH = """async ({seller, start, end}) => {
    const response = await fetch('/api/site/seller-analytics/charts/v3', {
        method: 'POST',
        signal: AbortSignal.timeout(20000),
        headers: {
            'x-o3-app-name': 'seller-ui',
            'x-o3-company-id': seller,
            'x-o3-language': 'ru',
            'x-o3-page-type': 'analytics_graph',
            'content-type': 'application/json',
        },
        body: JSON.stringify({
            current_period: {date_from: start, date_to: end},
            granularity: 'days', metrics: ['sold_revenue_graph'],
            filters: {desc_type_ids: [], category_3_ids: [], category_2_ids: []},
            no_totals: false, toggle: [],
        }),
    });
    return {status: response.status, graph: response.ok ? await response.json() : null};
}"""


def daily_amounts(graph: dict, first: date, last: date) -> dict[date, Decimal]:
    [total] = graph["items"]
    amounts = {}
    for point in total["points"]:
        day = date.fromisoformat(point["date"])
        money = point["metrics"]["soldRevenueV2"]
        amount = Decimal(money["units"]) + Decimal(money["nanos"]) / 1_000_000_000
        if money["currencyCode"] != "RUB" or day in amounts or not 0 <= amount < 10**16:
            raise ValueError("График Ozon содержит неверную дату или сумму")
        amounts[day] = amount
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    if set(amounts) != set(days):
        raise ValueError("В графике Ozon нет полного набора дней за запрошенный период")
    return {day: amounts[day] for day in days}


class WorkerError(RuntimeError):
    pass


def _fetch(page: Page, seller: str, first: date, last: date) -> dict[date, Decimal]:
    response = page.evaluate(GRAPH, {"seller": seller, "start": first.isoformat(), "end": last.isoformat()})
    if response["status"] in (401, 403):
        raise WorkerError("ozon_login")
    if response["status"] != 200:
        raise WorkerError("ozon_data")
    return daily_amounts(response["graph"], first, last)


def _read_graphs(profile: Path, first: date, last: date, progress: Callable[[], None] | None = None) -> dict:
    with sync_playwright() as playwright:
        try:
            ctx = playwright.chromium.launch_persistent_context(profile, channel="chrome", headless=True,
                                                                timeout=15000)
        except Exception as error:
            raise WorkerError("browser") from error
        try:
            page = ctx.new_page()
            page.goto(OZON, wait_until="domcontentloaded", timeout=20000)
            try:
                page.get_by_role("button", name="Продажи моих товаров", exact=True).wait_for(timeout=15000)
            except Exception as error:
                raise WorkerError("ozon_login") from error
            data = {seller: {} for seller in STORES}
            while first <= last:
                end = min(first + timedelta(days=30), last)
                for seller in STORES:
                    data[seller].update(_fetch(page, seller, first, end))
                if progress:
                    progress()
                first = end + timedelta(days=1)
            return data
        finally:
            ctx.close()


def _post(client, url: str, token: str, payload: dict) -> dict:
    response = client.post(url, json=payload, headers={"Authorization": f"Bearer {token}"},
                           timeout=15, allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError(f"Finboard вернул HTTP {response.status_code}")
    return response.json()


def _run(client, args) -> None:
    token = json.loads(args.connection.read_text())["token"]
    job = _post(client, args.url, token, {"action": "poll"})
    if not job:
        return
    result = {"action": "result", "job": job["job"]}

    def progress():
        _post(client, args.url, token, {"action": "progress", "job": job["job"]})

    try:
        data = _read_graphs(args.profile, date.fromisoformat(job["start"]), date.fromisoformat(job["end"]), progress)
        result["amounts"] = {seller: {day.isoformat(): f"{amount:.2f}" for day, amount in days.items()}
                             for seller, days in data.items()}
    except WorkerError as error:
        result["error"] = str(error)
    except Exception:
        result["error"] = "ozon_data"
    _post(client, args.url, token, result)
    print(f"Аналитика Ozon · {job['start']}–{job['end']} · {result.get('error', 'готово')}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="Папка авторизованного профиля Chrome")
    parser.add_argument("--connection", type=Path, default=CONNECTION, help="Ключ загрузчика, выданный в Finboard")
    parser.add_argument("--url", default=FINBOARD, help="Адрес API обновления Finboard")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="Проверить сессию Ozon без записи в Finboard")
    mode.add_argument("--once", action="store_true", help="Проверить и обработать один запрос")
    args = parser.parse_args()
    if not args.profile.is_dir():
        parser.error("Укажите существующий профиль Chrome")
    target = urlsplit(args.url)
    if args.url != FINBOARD and (target.scheme, target.hostname) != ("http", "127.0.0.1"):
        parser.error("Ключ можно отправить только в рабочий Finboard или в локальную тестовую копию")

    if args.preview:
        last = datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
        first = last - timedelta(days=27)
        for seller, amounts in _read_graphs(args.profile, first, last).items():
            print(f"{STORES[seller]} · {first:%d.%m.%Y}–{last:%d.%m.%Y} · {sum(amounts.values()):.2f} ₽")
        return

    last_error = None
    with requests.Session() as client:
        while True:
            try:
                _run(client, args)
                last_error = None
            except Exception as error:
                if args.once:
                    raise
                message = str(error)
                if message != last_error:
                    print(message, file=sys.stderr, flush=True)
                last_error = message
            if args.once:
                return
            time.sleep(10 if last_error is None else 30)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"Не удалось обновить аналитику Ozon. {error}")
