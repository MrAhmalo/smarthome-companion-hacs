"""Unit tests for Phase 3 Managed Native HA Automations."""
import copy
import datetime as _dt
import importlib.util
import pathlib
import sys
import types
import unittest
from unittest.mock import patch

_ROOT = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "smarthome_companion_hacs"


def _ensure_ha_stubs():
    sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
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
    _ = (ha_helpers, ha_util)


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
_load("smarthome_companion_hacs.entity_resolver", "entity_resolver.py")
ma = _load("smarthome_companion_hacs.managed_automations", "managed_automations.py")


class _FakeStore:
    def __init__(self, hybrids=None, managed=None, devices=None, groups=None):
        self._hybrids = hybrids or {}
        self._managed = managed if managed is not None else {}
        self._devices = devices or {}
        self._groups = groups or {}

    def get_devices(self):
        return self._devices

    def get_groups(self):
        return self._groups

    def get_hybrids(self):
        return self._hybrids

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
            for ev in h_cfg.get("events") or []:
                for src in ev.get("sources") or []:
                    if src.get("entity_id"):
                        ent_ids.add(src["entity_id"])
        return dev_ids, ent_ids

    def get_managed_automations(self):
        return self._managed

    async def save_managed_automations(self, automations):
        self._managed = copy.deepcopy(automations)
        return True


class _FakeHass:
    pass


class TestManagedAutomations(unittest.IsolatedAsyncioTestCase):
    def _make_store(self):
        return _FakeStore(
            hybrids={
                "h_hall": {
                    "transports": {"zigbee": {"device_id": "d_zb"}, "wlan": {"device_id": "d_wifi"}},
                    "channels": [
                        {
                            "master_entity_id": "light.hall_master",
                            "sources": {
                                "zigbee": {"entity_id": "light.hall_zb"},
                                "wlan": {"entity_id": "light.hall_wifi"},
                            },
                        }
                    ],
                    "events": [
                        {
                            "master_entity_id": "event.hall_btn_master",
                            "sources": [
                                {"entity_id": "event.hall_btn_zb"},
                                {"entity_id": "event.hall_btn_wifi"},
                            ],
                        }
                    ],
                }
            }
        )

    def test_build_event_automation_resolves_hybrids_and_uses_safe_turn_off(self):
        store = self._make_store()
        spec = {
            "id": "flur_taster",
            "name": "Flur Taster",
            "trigger_entity": "event.hall_btn_zb",
            "mode": "single",
            "bindings": [
                {
                    "press_type": "single_press",
                    "action": "turn_off",
                    "targets": ["light.hall_zb", "light.hall_wifi", "switch.desk"],
                },
                {
                    "press_type": "double_press",
                    "action": "turn_on",
                    "targets": ["light.hall_zb"],
                    "brightness_pct": 65,
                },
                {
                    "press_type": "long_press",
                    "action": "cover_close",
                    "targets": ["cover.living_room"],
                },
            ],
        }
        auto = ma.build_ha_automation_dict(store, spec)
        self.assertEqual(auto["id"], "smc_managed_flur_taster")
        self.assertEqual(auto["triggers"][0]["entity_id"], "event.hall_btn_master")

        choices = auto["actions"][0]["choose"]
        self.assertEqual(len(choices), 3)

        # single_press: light.hall_zb + light.hall_wifi deduplicated to light.hall_master; safe_turn_off used
        single_seq = choices[0]["sequence"]
        self.assertEqual(
            single_seq,
            [
                {"action": "smarthome_companion_hacs.safe_turn_off", "data": {"entity_id": "light.hall_master"}},
                {"action": "smarthome_companion_hacs.safe_turn_off", "data": {"entity_id": "switch.desk"}},
            ],
        )

        # double_press: light.turn_on with brightness_pct
        double_seq = choices[1]["sequence"]
        self.assertEqual(
            double_seq,
            [
                {
                    "action": "light.turn_on",
                    "target": {"entity_id": "light.hall_master"},
                    "data": {"brightness_pct": 65},
                }
            ],
        )

        # long_press: cover.close_cover
        self.assertEqual(
            choices[2]["sequence"],
            [{"action": "cover.close_cover", "target": {"entity_id": "cover.living_room"}}],
        )

    def test_build_binary_sensor_and_button_triggers(self):
        store = self._make_store()
        bs = ma.build_ha_automation_dict(
            store,
            {
                "id": "pir_flur",
                "name": "PIR Flur",
                "trigger_entity": "binary_sensor.motion_hall",
                "bindings": [{"action": "toggle", "targets": ["light.hall_master"]}],
            },
        )
        self.assertEqual(bs["triggers"][0]["to"], "on")
        self.assertEqual(bs["actions"][0]["action"], "homeassistant.toggle")

        btn = ma.build_ha_automation_dict(
            store,
            {
                "id": "virt_btn",
                "name": "Virtual Button",
                "trigger_entity": "input_button.all_off",
                "bindings": [{"action": "scene", "targets": ["scene.night"]}],
            },
        )
        self.assertEqual(btn["triggers"][0]["entity_id"], "input_button.all_off")
        self.assertEqual(btn["actions"][0]["action"], "scene.turn_on")

    async def test_drift_detection_and_conditional_reset_guard(self):
        store = self._make_store()
        hass = _FakeHass()
        yaml_state = []
        reloads = []

        async def _fake_read(_h):
            return copy.deepcopy(yaml_state)

        async def _fake_write(_h, data):
            yaml_state[:] = copy.deepcopy(data)

        async def _fake_reload(_h):
            reloads.append(True)

        with (
            patch.object(ma, "async_read_ha_automations", _fake_read),
            patch.object(ma, "async_write_ha_automations", _fake_write),
            patch.object(ma, "async_reload_ha_automations", _fake_reload),
        ):
            # 1. Create -> clean
            res = await ma.async_upsert_managed_automation(
                hass,
                store,
                {
                    "id": "desk_btn",
                    "name": "Schreibtisch",
                    "trigger_entity": "input_button.desk",
                    "bindings": [{"action": "turn_off", "targets": ["switch.desk"]}],
                },
            )
            self.assertTrue(res["saved"])
            self.assertEqual(res["drift_status"], "clean")
            self.assertEqual(len(yaml_state), 1)
            self.assertEqual(len(reloads), 1)

            listed = await ma.async_list_managed_automations(hass, store)
            self.assertEqual(listed[0]["drift_status"], "clean")

            # 2. Manual edit in HA -> drift_status == 'modified'
            yaml_state[0]["alias"] = "Manuell in HA geaendert"
            listed_mod = await ma.async_list_managed_automations(hass, store)
            self.assertEqual(listed_mod[0]["drift_status"], "modified")

            # 3. Upsert & Reset without force_overwrite -> requires_confirmation
            save_guard = await ma.async_upsert_managed_automation(
                hass,
                store,
                {
                    "id": "desk_btn",
                    "name": "Schreibtisch Neu",
                    "trigger_entity": "input_button.desk",
                    "bindings": [{"action": "turn_off", "targets": ["switch.desk"]}],
                },
            )
            self.assertFalse(save_guard["saved"])
            self.assertTrue(save_guard["requires_confirmation"])
            self.assertEqual(yaml_state[0]["alias"], "Manuell in HA geaendert")

            reset_guard = await ma.async_reset_managed_automation(hass, store, "desk_btn")
            self.assertFalse(reset_guard["reset"])
            self.assertTrue(reset_guard["requires_confirmation"])
            self.assertEqual(yaml_state[0]["alias"], "Manuell in HA geaendert")

            # 4. Reset WITH force_overwrite -> restores original and status is clean
            reset_ok = await ma.async_reset_managed_automation(
                hass, store, "desk_btn", force_overwrite=True
            )
            self.assertTrue(reset_ok["reset"])
            self.assertEqual(reset_ok["drift_status"], "clean")
            self.assertEqual(yaml_state[0]["alias"], "Schreibtisch")

            # 5. Delete in HA -> missing -> reset WITHOUT force_overwrite succeeds immediately
            yaml_state.clear()
            listed_miss = await ma.async_list_managed_automations(hass, store)
            self.assertEqual(listed_miss[0]["drift_status"], "missing")

            reset_miss = await ma.async_reset_managed_automation(hass, store, "desk_btn")
            self.assertTrue(reset_miss["reset"])
            self.assertEqual(len(yaml_state), 1)

            # 6. Delete via API removes from both YAML and store
            del_res = await ma.async_delete_managed_automation(hass, store, "desk_btn")
            self.assertTrue(del_res["deleted"])
            self.assertEqual(yaml_state, [])
            self.assertEqual(store.get_managed_automations(), {})

    def test_get_configured_automation_entity_sets_excludes_hybrids_and_unconfigured(self):
        store = _FakeStore(
            devices={
                "d_phys_btn": {
                    "category": "schalter",
                    "entities": {"primary": "switch.desk"},
                },
                "d_zb": {
                    "category": "leuchte",
                    "entities": {"primary": "light.hall_zb"},
                },
            },
            hybrids={
                "h_hall": {
                    "master_device_id": "d_hybrid_master",
                    "transports": {
                        "zigbee": {"device_id": "d_zb"},
                        "wlan": {"device_id": "d_wifi"},
                    },
                    "channels": [
                        {
                            "master_entity_id": "light.hall_master",
                            "sources": {
                                "zigbee": {"entity_id": "light.hall_zb"},
                                "wlan": {"entity_id": "light.hall_wifi"},
                            },
                        }
                    ],
                    "events": [
                        {
                            "master_entity_id": "event.hall_btn_master",
                            "sources": [
                                {"entity_id": "event.hall_btn_zb"},
                                {"entity_id": "event.hall_btn_wifi"},
                            ],
                        }
                    ],
                }
            },
            groups={
                "g_living": {
                    "category": "leuchte",
                    "master_entity_id": "light.living_group",
                }
            },
        )

        class _FakeRegEntry:
            def __init__(self, entity_id, device_id, disabled_by=None):
                self.entity_id = entity_id
                self.device_id = device_id
                self.disabled_by = disabled_by

        fake_er = types.ModuleType("homeassistant.helpers.entity_registry")
        fake_reg = types.SimpleNamespace(
            entities={
                "event.phys_btn_press": _FakeRegEntry("event.phys_btn_press", "d_phys_btn"),
                "button.phys_btn_disabled": _FakeRegEntry("button.phys_btn_disabled", "d_phys_btn", disabled_by="user"),
                "event.hall_btn_zb": _FakeRegEntry("event.hall_btn_zb", "d_zb"),
                "event.unconfigured_dev": _FakeRegEntry("event.unconfigured_dev", "d_other"),
                "button.master_identify": _FakeRegEntry("button.master_identify", "d_hybrid_master"),
            }
        )
        fake_er.async_get = lambda _hass: fake_reg

        with patch.dict(sys.modules, {"homeassistant.helpers.entity_registry": fake_er}):
            sets = ma.get_configured_automation_entity_sets(_FakeHass(), store)

        self.assertEqual(
            sets["configured_trigger_ids"],
            ["button.master_identify", "event.hall_btn_master", "event.phys_btn_press"],
        )
        self.assertEqual(
            sets["configured_target_ids"],
            ["light.hall_master", "light.living_group", "switch.desk"],
        )


if __name__ == "__main__":
    unittest.main()
