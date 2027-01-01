"""Tests against a simulated Klafs server."""
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from aiohttp import CookieJar, web
from aiohttp.test_utils import TestServer
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

SID = "364cc9db-86f1-49d1-86cd-f6ef9b20a490"
LOGIN = '<form method="post">{}<input name="Password" type="password"></form>'
SCRIPT = '<script>if (d.LoginRequired) location = "/Account/Login";</script><input type="password" id="pin" name="pin">'


class Klafs:
    def __init__(self):
        self.password = "good"
        self.token = 0
        self.valid = set()
        self.logins = 0
        self.starts = []
        self.stops = 0
        self.on = False
        self.refuse = None
        self.down = False
        self.expiry = "page"
        self.broken_sessions = False
        self.sanarium = False
        self.humidity = 0

    def app(self):
        a = web.Application()
        a.router.add_post("/Account/Login", self.login)
        a.router.add_get("/Account/Login", self.login_page)
        a.router.add_get("/SaunaApp", self.page)
        a.router.add_get("/SaunaApp/GetData", self.data)
        for n in ("StartCabin", "StopCabin", "SetMode", "ChangeTemperature"):
            a.router.add_post(f"/SaunaApp/{n}", self.command)
        return a

    def authed(self, r):
        return r.cookies.get(".ASPXAUTH") in self.valid

    def expired(self):
        if self.expiry == "json":
            return web.json_response({"LoginRequired": True, "Success": False})
        raise web.HTTPFound("/Account/Login?ReturnUrl=%2FSaunaApp")

    async def login_page(self, r):
        return web.Response(text=LOGIN.format(""), content_type="text/html")

    async def login(self, r):
        self.logins += 1
        if (await r.post())["Password"] != self.password:
            return web.Response(
                text=LOGIN.format('<div class="validation-summary-errors"><ul><li>Ung&#252;ltige Anmeldung</li></ul></div>'),
                content_type="text/html",
            )
        self.token += 1
        if not self.broken_sessions:
            self.valid.add(str(self.token))
        resp = web.Response(text=SCRIPT, content_type="text/html")
        resp.set_cookie(".ASPXAUTH", str(self.token))
        return resp

    async def page(self, r):
        if not self.authed(r):
            return self.expired()
        return web.Response(text=SCRIPT + f'<option value="{SID}">Villa</option>', content_type="text/html")

    async def data(self, r):
        if self.down:
            return web.Response(status=502)
        if not self.authed(r):
            return self.expired()
        return web.json_response({
            "saunaId": SID, "isConnected": True, "isPoweredOn": self.on, "isReadyForUse": False,
            "currentTemperature": 45 if self.on else 141, "currentHumidity": self.humidity, "statusCode": 0,
            "selectedSaunaTemperature": 87, "selectedSanariumTemperature": 60, "selectedHumLevel": 5,
            "sanariumSelected": self.sanarium})

    async def command(self, r):
        if not self.authed(r):
            return self.expired()
        b = await r.json()
        name = r.path.rsplit("/", 1)[1]
        if self.refuse:
            return web.json_response({"Success": False, "ErrorMessageHeader": "Fehler", "ErrorMessage": self.refuse})
        if name == "StartCabin":
            self.starts.append(b)
            self.on = True
        if name == "StopCabin":
            self.stops += 1
            self.on = False
        return web.json_response({"Success": True, "ErrorMessage": ""})


@pytest.fixture
async def klafs(socket_enabled):
    k = Klafs()
    server = TestServer(k.app())
    await server.start_server()
    def session(hass):
        # Cookies from a bare IP address are only kept by an "unsafe" jar
        return async_create_clientsession(hass, cookie_jar=CookieJar(unsafe=True))

    with patch("custom_components.klafs.async_create_clientsession", session), patch(
        "custom_components.klafs.config_flow.async_create_clientsession", session
    ), patch("custom_components.klafs.api.API_BASE_URL", f"http://127.0.0.1:{server.port}"), patch(
        "custom_components.klafs._register_custom_icons"
    ), patch("custom_components.klafs.KlafsDataUpdateCoordinator._delayed_refresh"):
        yield k
    await server.close()


async def setup(hass, pin=None, password="good"):
    e = MockConfigEntry(domain="klafs", data={CONF_USERNAME: "u", CONF_PASSWORD: password,
                        "saunas": {SID: {"name": "Villa", "pin": pin}}})
    e.add_to_hass(hass)
    await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    return e


P = "switch.klafs_villa_power"
C = "climate.klafs_villa_sauna"


async def poll(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)


async def call(hass, domain, service, ent, **data):
    await hass.services.async_call(domain, service, {"entity_id": ent, **data}, blocking=True)


async def test_on_off(hass, klafs):
    await setup(hass, "4711")
    assert hass.states.get(P).state == "off"
    assert hass.states.get("sensor.klafs_villa_temperature").state == "unknown"
    await call(hass, "switch", "turn_on", P)
    assert klafs.starts == [{"id": SID, "pin": "4711", "time_selected": False, "sel_hour": 0, "sel_min": 0}]
    assert hass.states.get(P).state == "on" and hass.states.get(C).state == "heat"
    assert hass.states.get("sensor.klafs_villa_temperature").state == "45"
    await call(hass, "switch", "turn_off", P)
    assert klafs.stops == 1 and hass.states.get(P).state == "off"
    await call(hass, "climate", "turn_on", C)
    await call(hass, "climate", "turn_off", C)
    assert len(klafs.starts) == 2 and klafs.stops == 2


@pytest.mark.parametrize("kind", ["page", "json"])
async def test_relogin(hass, klafs, kind):
    klafs.expiry = kind
    await setup(hass, "4711")
    assert klafs.logins == 1
    klafs.valid.clear()
    await poll(hass)
    assert klafs.logins == 2 and hass.states.get(P).state == "off"
    klafs.valid.clear()
    await call(hass, "switch", "turn_on", P)
    assert klafs.logins == 3 and len(klafs.starts) == 1
    klafs.valid.clear()
    await call(hass, "switch", "turn_off", P)
    assert klafs.stops == 1


async def test_changed_password_tries_once(hass, klafs):
    await setup(hass, "4711")
    klafs.password = "new"
    klafs.valid.clear()
    for _ in range(4):
        await poll(hass)
    with pytest.raises(HomeAssistantError):
        await hass.data["klafs"][hass.config_entries.async_entries("klafs")[0].entry_id].async_power_on(SID)
    assert klafs.logins == 2  # first login + one rejected
    assert hass.states.get(P).state == "unavailable"
    flows = hass.config_entries.flow.async_progress()
    assert [f["step_id"] for f in flows] == ["reauth_confirm"]
    r = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {CONF_PASSWORD: "new"})
    assert r["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert hass.states.get(P).state == "off"


async def test_useless_sessions_do_not_hammer(hass, klafs):
    await setup(hass)
    klafs.valid.clear()
    klafs.broken_sessions = True
    for _ in range(5):
        await poll(hass)
    assert klafs.logins == 2
    with patch("custom_components.klafs.api.LOGIN_COOLDOWN", 0):
        for _ in range(5):
            await poll(hass)
    assert klafs.logins == 3  # the first one worked, then two useless ones, then stop


async def test_outage_is_never_off(hass, klafs):
    await setup(hass, "4711")
    await call(hass, "switch", "turn_on", P)
    klafs.down = True
    await poll(hass)
    assert hass.states.get(P).state == "unavailable" and hass.states.get(C).state == "unavailable"
    klafs.down = False
    await poll(hass)
    assert hass.states.get(P).state == "on"


async def test_refusal_and_secrets(hass, klafs, caplog):
    await setup(hass, "4711")
    klafs.refuse = "Sicherheitskontrolle bitte durchf&#252;hren"
    with pytest.raises(HomeAssistantError, match="durchführen"):
        await call(hass, "switch", "turn_on", P)
    assert "4711" not in caplog.text and "good" not in caplog.text


async def test_pin_options(hass, klafs):
    e = await setup(hass)
    with pytest.raises(ServiceValidationError, match="No PIN"):
        await call(hass, "switch", "turn_on", P)
    await call(hass, "klafs", "power_on_with_pin", C, pin="9999")
    assert klafs.starts[-1]["pin"] == "9999"
    f = await hass.config_entries.options.async_init(e.entry_id)
    f = await hass.config_entries.options.async_configure(f["flow_id"], {"pin": "12"})
    assert f["errors"] == {"pin": "invalid_pin"}
    await hass.config_entries.options.async_configure(f["flow_id"], {"pin": "0815"})
    await hass.async_block_till_done()
    await call(hass, "switch", "turn_on", P)
    assert klafs.starts[-1]["pin"] == "0815"


async def test_old_log_removed(hass, klafs, tmp_path):
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "klafs_debug.log").write_text("pin")
    await setup(hass)
    assert not (tmp_path / "klafs_debug.log").exists()


async def test_config_flow(hass, klafs):
    f = await hass.config_entries.flow.async_init("klafs", context={"source": "user"})
    bad = await hass.config_entries.flow.async_configure(f["flow_id"], {"username": "u", "password": "x"})
    assert bad["errors"] == {"base": "invalid_auth"}
    klafs.broken_sessions = True
    bad = await hass.config_entries.flow.async_configure(f["flow_id"], {"username": "u", "password": "good"})
    assert bad["errors"] == {"base": "cannot_connect"} and bad["description_placeholders"]["reason"]
    klafs.broken_sessions = False
    f = await hass.config_entries.flow.async_configure(f["flow_id"], {"username": "u", "password": "good"})
    f = await hass.config_entries.flow.async_configure(f["flow_id"], {"saunas": [SID]})
    f = await hass.config_entries.flow.async_configure(f["flow_id"], {})
    assert f["type"] == "create_entry"
    await hass.async_block_till_done()


async def test_setup_when_pages_mention_the_login(hass, klafs):
    """Failed in 1.4.0 with "cannot be reached"."""
    f = await hass.config_entries.flow.async_init("klafs", context={"source": "user"})
    f = await hass.config_entries.flow.async_configure(f["flow_id"], {"username": "u", "password": "good"})
    assert f["step_id"] == "select_saunas" and klafs.logins == 1


async def test_sanarium_humidity(hass, klafs):
    klafs.sanarium = True
    await setup(hass)
    a = hass.states.get(C).attributes
    assert a.get("current_humidity") is None
    assert a["humidity"] == 48 and a["humidity_level"] == 5 and "target_humidity" not in a
    klafs.on, klafs.humidity = True, 43
    await poll(hass)
    assert hass.states.get(C).attributes["current_humidity"] == 43
    assert hass.states.get("sensor.klafs_villa_humidity").state == "43"
