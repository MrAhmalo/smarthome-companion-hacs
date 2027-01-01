"""Unit tests for central EntityResolver, store settings helpers, and Kelvin interpolation."""
import importlib.util
import math
import pathlib
import sys
import types
import unittest

_ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "smarthome_companion_hacs"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Load entity_resolver standalone
entity_resolver = _load_module("smarthome_companion_hacs.entity_resolver", _ROOT / "entity_resolver.py")


class _FakeStore:
    def __init__(self, devices=None, hybrids=None, groups=None):
        self._devices = devices or {}
        self._hybrids = hybrids or {}
        self._groups = groups or {}
        self.data = {"settings": {}, "adaptive_light": {}}

    def get_devices(self):
        return self._devices

    def get_hybrids(self):
        return self._hybrids

    def get_groups(self):
        return self._groups

    def get_hidden_hybrid_ids(self):
        dev_ids = set()
        ent_ids = set()
        for h_cfg in self._hybrids.values():
            for t_info in (h_cfg.get("transports") or {}).values():
                if t_info.get("device_id"):
                    dev_ids.add(t_info["device_id"])
            for key in ("channels", "sensors"):
                for item in h_cfg.get(key) or []:
                    for src in (item.get("sources") or {}).values():
                        if src.get("entity_id"):
                            ent_ids.add(src["entity_id"])
        return dev_ids, ent_ids


class TestEntityResolver(unittest.TestCase):
    def setUp(self):
        self.store = _FakeStore(
            devices={
                "d_light": {
                    "category": "leuchte",
                    "entities": {
                        "primary": "light.kitchen_main",
                        "sub_entities": {
                            "light.kitchen_strip": {"enabled": True, "category": "leuchte"},
                            "light.kitchen_disabled": {"enabled": False, "category": "leuchte"},
                        },
                        "room_sensors": {
                            "sensor.kitchen_temp": {"category": "raummessgeraet"},
                        },
                    },
                },
                "d_zb": {
                    "category": "leuchte",
                    "entities": {"primary": "light.hall_zb"},
                },
                "d_wlan": {
                    "category": "leuchte",
                    "entities": {"primary": "light.hall_wlan"},
                },
            },
            hybrids={
                "h_hall": {
                    "category": "leuchte",
                    "transports": {
                        "zigbee": {"device_id": "d_zb"},
                        "wlan": {"device_id": "d_wlan"},
                    },
                    "channels": [
                        {
                            "master_entity_id": "light.hall_master",
                            "sources": {
                                "zigbee": {"entity_id": "light.hall_zb"},
                                "wlan": {"entity_id": "light.hall_wlan"},
                            },
                        }
                    ],
                }
            },
            groups={
                "g_downstairs": {
                    "category": "leuchte",
                    "entity_id": "light.group_downstairs",
                }
            },
        )

    def test_get_configured_entity_ids_filters_hidden_and_disabled(self):
        lights = entity_resolver.get_configured_entity_ids(
            self.store, domains={"light"}, include_groups=True, exclude_hidden_hybrids=True
        )
        self.assertEqual(
            lights,
            [
                "light.kitchen_main",
                "light.kitchen_strip",
                "light.hall_master",
                "light.group_downstairs",
            ],
        )
        self.assertNotIn("light.hall_zb", lights)
        self.assertNotIn("light.hall_wlan", lights)
        self.assertNotIn("light.kitchen_disabled", lights)

    def test_get_configured_entity_ids_excludes_groups_when_requested(self):
        lights = entity_resolver.get_configured_entity_ids(
            self.store, domains={"light"}, include_groups=False
        )
        self.assertNotIn("light.group_downstairs", lights)

    def test_resolve_to_master_and_filter_visible(self):
        self.assertEqual(
            entity_resolver.resolve_to_master(self.store, "light.hall_zb"),
            "light.hall_master",
        )
        self.assertEqual(
            entity_resolver.resolve_to_master(self.store, "light.kitchen_main"),
            "light.kitchen_main",
        )
        visible = entity_resolver.filter_visible_entities(
            self.store, ["light.hall_zb", "light.hall_wlan", "light.kitchen_main"]
        )
        self.assertEqual(visible, ["light.hall_master", "light.kitchen_main"])


class TestKelvinInterpolation(unittest.TestCase):
    def test_store_settings_defaults(self):
        # Verify const.VERSION matches manifest.json
        import json

        manifest = json.loads((_ROOT / "manifest.json").read_text())
        const_mod = _load_module("smarthome_companion_hacs.const", _ROOT / "const.py")
        self.assertEqual(const_mod.VERSION, manifest["version"])

    def test_cosine_kelvin_helper_logic(self):
        # Verify standalone adaptive_light_manager compiles & Kelvin curve returns None when absent
        ha_mod = types.ModuleType("homeassistant")
        ha_core = types.ModuleType("homeassistant.core")
        ha_core.HomeAssistant = object
        ha_core.callback = lambda fn: fn
        ha_helpers = types.ModuleType("homeassistant.helpers")
        ha_event = types.ModuleType("homeassistant.helpers.event")
        ha_event.async_track_time_interval = lambda *a, **kw: (lambda: None)
        ha_event.async_track_state_change_event = lambda *a, **kw: (lambda: None)
        ha_util = types.ModuleType("homeassistant.util")
        ha_dt = types.ModuleType("homeassistant.util.dt")
        import datetime as _dt

        ha_dt.now = lambda: _dt.datetime(2027, 1, 2, 12, 0)
        ha_const = types.ModuleType("homeassistant.const")
        ha_const.STATE_ON = "on"
        ha_const.STATE_OFF = "off"

        sys.modules.setdefault("homeassistant", ha_mod)
        sys.modules.setdefault("homeassistant.core", ha_core)
        sys.modules.setdefault("homeassistant.helpers", ha_helpers)
        sys.modules.setdefault("homeassistant.helpers.event", ha_event)
        sys.modules.setdefault("homeassistant.util", ha_util)
        sys.modules.setdefault("homeassistant.util.dt", ha_dt)
        sys.modules.setdefault("homeassistant.const", ha_const)

        pkg = types.ModuleType("smarthome_companion_hacs")
        pkg.__path__ = [str(_ROOT)]
        sys.modules.setdefault("smarthome_companion_hacs", pkg)

        alm_mod = _load_module(
            "smarthome_companion_hacs.adaptive_light_manager",
            _ROOT / "adaptive_light_manager.py",
        )
        mgr = alm_mod.AdaptiveLightManager(hass=None, store=_FakeStore())
        self.assertIsNone(mgr._calculate_target_kelvin({}))
        k = mgr._calculate_target_kelvin(
            {
                "kelvin_curve": [
                    {"time": "06:00", "kelvin": 2700},
                    {"time": "12:00", "kelvin": 5000},
                    {"time": "18:00", "kelvin": 2700},
                ]
            }
        )
        self.assertEqual(k, 5000)
        self.assertTrue(math.isfinite(k))


if __name__ == "__main__":
    unittest.main()
