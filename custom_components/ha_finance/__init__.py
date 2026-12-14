"""Shared Home Assistant finance panel and authenticated websocket API."""
import asyncio
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from aiohttp import ClientError

import voluptuous as vol
from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .model import apply, due_events, migrate_budget_months, migrate_deposit_principals
from .payroll import calculate, migrate_worker_days, budget_schedule, export_calendar, parse_remote_calendar

DOMAIN = "ha_finance"


async def async_setup_entry(hass, entry):
    store = Store(hass, 1, DOMAIN)
    data = await store.async_load() or {"deposits": []}
    workers_changed = migrate_worker_days(data)
    budgets_changed = migrate_budget_months(data, dt_util.now().strftime("%Y-%m"))
    deposits_changed = migrate_deposit_principals(data)
    if workers_changed or budgets_changed or deposits_changed:
        await store.async_save(data)
    lock = asyncio.Lock()
    listeners = set()

    def publish():
        for callback in list(listeners):
            callback(deepcopy(data))

    async def remind(now=None):
        async with lock:
            events = due_events(data, dt_util.now().date().isoformat())
            if events:
                await store.async_save(data)
                for event in events:
                    hass.bus.async_fire("ha_finance_expense_due", event)
                publish()

    hass.data[DOMAIN] = {"data": data, "store": store, "lock": lock,
                         "listeners": listeners, "publish": publish, "remind": remind}
    if not hass.data.get("ha_finance_registered"):
        await hass.http.async_register_static_paths([
            StaticPathConfig("/ha_finance_static", str(Path(__file__).parent / "frontend"), False)
        ])
        websocket_api.async_register_command(hass, ws_get)
        websocket_api.async_register_command(hass, ws_payroll)
        websocket_api.async_register_command(hass, ws_budget_schedule)
        websocket_api.async_register_command(hass, ws_calendar)
        websocket_api.async_register_command(hass, ws_calendar_fetch)
        websocket_api.async_register_command(hass, ws_mutate)
        websocket_api.async_register_command(hass, ws_subscribe)
        hass.data["ha_finance_registered"] = True
    frontend.async_register_built_in_panel(
        hass, component_name="custom", sidebar_title="Финансы", sidebar_icon="mdi:wallet",
        frontend_url_path="ha-finance", require_admin=False,
        config={"_panel_custom": {"name": "ha-finance-panel", "module_url": "/ha_finance_static/finance.js?v=0.7.11"}},
    )
    entry.async_on_unload(async_track_time_interval(hass, remind, timedelta(minutes=1)))
    await remind()
    return True


async def async_unload_entry(hass, entry):
    frontend.async_remove_panel(hass, "ha-finance")
    hass.data.pop(DOMAIN, None)
    return True


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/get"})
@websocket_api.async_response
async def ws_get(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    connection.send_result(msg["id"], hass.data[DOMAIN]["data"])


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/subscribe"})
@websocket_api.async_response
async def ws_subscribe(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    state = hass.data[DOMAIN]
    def callback(data):
        connection.send_event(msg["id"], data)
    state["listeners"].add(callback)
    connection.subscriptions[msg["id"]] = lambda: state["listeners"].discard(callback)
    connection.send_result(msg["id"])
    callback(state["data"])


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/mutate", vol.Required("action"): str,
                                  vol.Required("payload"): dict})
@websocket_api.async_response
async def ws_mutate(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    state = hass.data[DOMAIN]
    async with state["lock"]:
        updated = deepcopy(state["data"])
        try:
            apply(updated, msg["action"], msg["payload"])
        except (KeyError, ValueError, TypeError) as err:
            connection.send_error(msg["id"], "invalid_input", str(err))
            return
        await state["store"].async_save(updated)
        state["data"].clear()
        state["data"].update(updated)
        state["publish"]()
        connection.send_result(msg["id"], updated)
    await state["remind"]()


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/payroll", vol.Required("worker_id"): str,
                                  vol.Required("year"): int, vol.Required("month"): int})
@websocket_api.async_response
async def ws_payroll(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    worker = next((w for w in hass.data[DOMAIN]["data"].get("workers", []) if w["id"] == msg["worker_id"]), None)
    if worker is None:
        connection.send_error(msg["id"], "not_found", "Работник не найден")
        return
    try:
        result = calculate(worker, msg["year"], msg["month"], hass.data[DOMAIN]["data"].get("calendar_overrides"))
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_input", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/budget_schedule", vol.Required("year"): int, vol.Required("month"): int})
@websocket_api.async_response
async def ws_budget_schedule(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    try:
        result = budget_schedule(hass.data[DOMAIN]["data"].get("workers", []), msg["year"], msg["month"], hass.data[DOMAIN]["data"].get("calendar_overrides"))
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_input", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/calendar", vol.Required("year"): int})
@websocket_api.async_response
async def ws_calendar(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    try:
        result = export_calendar(msg["year"], hass.data[DOMAIN]["data"].get("calendar_overrides"))
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_input", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "ha_finance/calendar_fetch", vol.Required("year"): int})
@websocket_api.async_response
async def ws_calendar_fetch(hass, connection, msg):
    if DOMAIN not in hass.data:
        connection.send_error(msg["id"], "not_loaded", "Интеграция не загружена")
        return
    year = msg["year"]
    if type(year) is not int or not 2024 <= year <= 2100:
        connection.send_error(msg["id"], "invalid_input", "Год должен быть от 2024 до 2100")
        return
    try:
        async with asyncio.timeout(20):
            async with async_get_clientsession(hass).get("https://isdayoff.ru/api/getdata", params={"year":year,"cc":"ru"}, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError(f"Сервис календаря недоступен или год не опубликован (HTTP {response.status})")
                chunks=[]
                size=0
                while chunk := await response.content.read(1024):
                    size+=len(chunk)
                    if size>4096:
                        raise ValueError("Сервис вернул неожиданный ответ")
                    chunks.append(chunk)
                body=b"".join(chunks)
        result = parse_remote_calendar(year, body.decode("ascii"))
    except (ValueError, UnicodeError) as err:
        connection.send_error(msg["id"], "calendar_unavailable", str(err))
        return
    except (ClientError, TimeoutError):
        connection.send_error(msg["id"], "calendar_unavailable", "Не удалось связаться с isdayoff.ru. Проверьте доступ в интернет или загрузите JSON вручную.")
        return
    connection.send_result(msg["id"], result)
