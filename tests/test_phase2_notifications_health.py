"""Unit tests for Phase 2 NotificationDispatcher & HealthWatchdog."""
import asyncio
import datetime as _dt
import importlib.util
import pathlib
import sys
import types
import unittest

_ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "smarthome_companion_hacs"


def _ensure_ha_stubs():
    ha_mod = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
    ha_core.HomeAssistant = object
    ha_core.callback = lambda fn: fn

    ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
    ha_event = sys.modules.setdefault("homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event"))
    ha_event.async_track_time_interval = lambda *a, **kw: (lambda: None)
    ha_event.async_track_state_change_event = lambda *a, **kw: (lambda: None)

    ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
    ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
    ha_dt.now = lambda: _dt.datetime(2027, 1, 2, 12, 0)

    ha_const = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
    ha_const.STATE_ON = "on"
    ha_const.STATE_OFF = "off"

    pkg = sys.modules.setdefault("smarthome_companion_hacs", types.ModuleType("smarthome_companion_hacs"))
    pkg.__path__ = [str(_ROOT)]
    _ = (ha_mod, ha_helpers, ha_util)


def _load(name: str, filename: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _ROOT / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_ensure_ha_stubs()
_load("smarthome_companion_hacs.const", "const.py")
_load("smarthome_companion_hacs.util", "util.py")
_load("smarthome_companion_hacs.entity_resolver", "entity_resolver.py")
nd_mod = _load("smarthome_companion_hacs.notification_dispatcher", "notification_dispatcher.py")
hw_mod = _load("smarthome_companion_hacs.health_watchdog", "health_watchdog.py")


class _FakeState:
    def __init__(self, state, attributes=None):
        self.state = str(state)
        self.attributes = attributes or {}


class _FakeStates:
    def __init__(self, states):
        self._states = states

    def get(self, eid):
        return self._states.get(eid)


class _FakeServices:
    def __init__(self, available=("mobile_app_phone",)):
        self.available = set(available)
        self.calls = []

    def has_service(self, domain, service):
        return domain == "notify" and service in self.available

    async def async_call(self, domain, service, data=None, blocking=False):
        self.calls.append((domain, service, data))


class _FakeBus:
    def __init__(self):
        self.events = []

    def async_fire(self, event_type, data=None):
        self.events.append((event_type, data))


class _FakeHass:
    def __init__(self, states=None, notify_targets=("mobile_app_phone",)):
        self.states = _FakeStates(states or {})
        self.services = _FakeServices(notify_targets)
        self.bus = _FakeBus()

    @property
    def loop(self):
        return asyncio.get_running_loop()

    def async_create_task(self, coro):
        return asyncio.create_task(coro)


class _FakeStore:
    def __init__(self, devices=None, hybrids=None, notif_cfg=None, health_cfg=None):
        self._devices = devices or {}
        self._hybrids = hybrids or {}
        self._notif_cfg = notif_cfg or {"enabled": True, "targets": ["notify.mobile_app_phone"]}
        self._health_cfg = health_cfg or {
            "enabled": True,
            "battery_threshold_pct": 20,
            "offline_minutes": 60,
            "monitor_smoke": True,
            "monitor_moisture": True,
            "check_interval_min": 15,
        }

    def get_devices(self):
        return self._devices

    def get_hybrids(self):
        return self._hybrids

    def get_groups(self):
        return {}

    def get_notification_config(self):
        return self._notif_cfg

    def get_health_watchdog_config(self):
        return self._health_cfg

    def get_hidden_hybrid_ids(self):
        dev_ids = set()
        ent_ids = set()
        for h_cfg in self._hybrids.values():
            for t in (h_cfg.get("transports") or {}).values():
                if t.get("device_id"):
                    dev_ids.add(t["device_id"])
            for key in ("channels", "sensors"):
                for item in h_cfg.get(key) or []:
                    for src in (item.get("sources") or {}).values():
                        if src.get("entity_id"):
                            ent_ids.add(src["entity_id"])
        return dev_ids, ent_ids


class TestNotificationDispatcher(unittest.IsolatedAsyncioTestCase):
    def test_quiet_hours_overnight_wraparound(self):
        start = _dt.time(22, 0)
        end = _dt.time(7, 0)
        self.assertTrue(nd_mod.is_in_quiet_hours(_dt.time(23, 30), start, end))
        self.assertTrue(nd_mod.is_in_quiet_hours(_dt.time(2, 15), start, end))
        self.assertFalse(nd_mod.is_in_quiet_hours(_dt.time(7, 0), start, end))
        self.assertFalse(nd_mod.is_in_quiet_hours(_dt.time(14, 0), start, end))

    async def test_cooldown_and_critical_bypass_quiet_hours(self):
        ha_dt = sys.modules["homeassistant.util.dt"]
        ha_dt.now = lambda: _dt.datetime(2027, 1, 2, 23, 30)  # Inside quiet hours

        hass = _FakeHass()
        store = _FakeStore(
            notif_cfg={
                "enabled": True,
                "targets": ["notify.mobile_app_phone"],
                "quiet_hours_enabled": True,
                "quiet_start": "22:00",
                "quiet_end": "07:00",
                "default_cooldown_s": 900,
            }
        )
        disp = nd_mod.NotificationDispatcher(hass, store)

        # Info & warning suppressed during quiet hours
        self.assertFalse(await disp.async_send("k_info", "Info", "Msg", severity="info"))
        self.assertFalse(await disp.async_send("k_warn", "Warn", "Msg", severity="warning"))
        # Critical bypasses quiet hours
        self.assertTrue(await disp.async_send("k_crit", "Rauch", "Alarm!", severity="critical"))
        # Cooldown blocks immediate duplicate critical alert
        self.assertFalse(await disp.async_send("k_crit", "Rauch", "Alarm!", severity="critical"))
        self.assertEqual(len(hass.services.calls), 1)
        self.assertEqual(len(disp.get_recent_notifications()), 1)


class TestHealthWatchdog(unittest.IsolatedAsyncioTestCase):
    async def test_battery_hysteresis_offline_and_hidden_hybrid_exclusion(self):
        ha_dt = sys.modules["homeassistant.util.dt"]
        current_time = [_dt.datetime(2027, 1, 2, 12, 0)]
        ha_dt.now = lambda: current_time[0]

        states = {
            "sensor.smoke_bat": _FakeState("15", {"device_class": "battery", "friendly_name": "Rauchmelder Bat"}),
            "sensor.hidden_zb_bat": _FakeState("5", {"device_class": "battery", "friendly_name": "Hidden ZB"}),
            "light.kitchen": _FakeState("unavailable", {"friendly_name": "Küche Licht"}),
            "light.hidden_zb": _FakeState("unavailable", {"friendly_name": "Hidden ZB Licht"}),
            "light.hall_master": _FakeState("on", {"friendly_name": "Flur Master"}),
            "sensor.hall_bat": _FakeState("80", {"device_class": "battery", "friendly_name": "Flur Bat"}),
            "binary_sensor.smoke_alarm": _FakeState("off", {"device_class": "smoke", "friendly_name": "Flur Rauchmelder"}),
        }
        store = _FakeStore(
            devices={
                "d_smoke": {
                    "category": "rauchmelder",
                    "entities": {
                        "primary": "binary_sensor.smoke_alarm",
                        "battery": "sensor.smoke_bat",
                    },
                },
                "d_kitchen": {
                    "category": "leuchte",
                    "entities": {"primary": "light.kitchen"},
                },
                "d_hidden": {
                    "category": "leuchte",
                    "entities": {
                        "primary": "light.hidden_zb",
                        "battery": "sensor.hidden_zb_bat",
                    },
                },
            },
            hybrids={
                "h_hall": {
                    "transports": {"zigbee": {"device_id": "d_hidden"}},
                    "channels": [
                        {
                            "master_entity_id": "light.hall_master",
                            "sources": {"zigbee": {"entity_id": "light.hidden_zb"}},
                        }
                    ],
                    "sensors": [
                        {
                            "master_entity_id": "sensor.hall_bat",
                            "sources": {"zigbee": {"entity_id": "sensor.hidden_zb_bat"}},
                        }
                    ],
                }
            },
        )
        hass = _FakeHass(states=states)
        disp = nd_mod.NotificationDispatcher(hass, store)
        wd = hw_mod.HealthWatchdog(hass, store, disp)

        # First check: detects low battery on smoke_bat (NOT hidden_zb_bat); starts offline timer on light.kitchen
        st1 = await wd.async_run_check()
        self.assertEqual(st1["counts"]["low_battery"], 1)
        self.assertEqual(st1["active_issues"]["low_battery"][0]["entity_id"], "sensor.smoke_bat")
        self.assertEqual(st1["counts"]["offline"], 0)

        # Advance 65 minutes -> light.kitchen is now prolonged offline (NOT light.hidden_zb)
        current_time[0] = _dt.datetime(2027, 1, 2, 13, 5)
        states["sensor.smoke_bat"] = _FakeState("26", {"device_class": "battery", "friendly_name": "Rauchmelder Bat"})
        st2 = await wd.async_run_check()
        self.assertEqual(st2["counts"]["low_battery"], 0)  # Recovered above threshold + 5% hysteresis
        self.assertEqual(st2["counts"]["offline"], 1)
        self.assertEqual(st2["active_issues"]["offline"][0]["entity_id"], "light.kitchen")

        # Smoke alarm triggers -> critical safety alarm recorded immediately
        states["binary_sensor.smoke_alarm"] = _FakeState("on", {"device_class": "smoke", "friendly_name": "Flur Rauchmelder"})
        st3 = await wd.async_run_check()
        self.assertEqual(st3["counts"]["safety_alarm"], 1)


if __name__ == "__main__":
    unittest.main()
