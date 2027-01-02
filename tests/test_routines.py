"""Regression tests with isolated HA state and temporary YAML only."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_phase3_managed_automations import _FakeStore, ma

# isort: split
# The test fixture above installs Home Assistant stubs before importing routines.
from smarthome_companion_hacs.routines import build_routine, learn_signal, overview

ACTION = [{"action": "turn_on", "targets": ["light.flur"]}]
EXAMPLES = {
    "light": {"target_entity": ["light.flur"], "brightness": 65, "sunset_offset": -15},
    "presence": {"presence_trigger": ["person.test"], "actions_to_execute": ACTION},
    "adaptive": {"target_label": "adaptive"},
    "night": {"target_areas": ["flur"]},
    "blinds": {"shutter_entity": ["cover.test"], "time_open": "07:30"},
    "shelly": {"shelly_input_left": "event.input", "left_lights": ["light.flur"]},
    "aqara": {"aqara_h1_switch": "zha_device", "button_single_press_both": ACTION},
    "learn": {
        "signal": {"kind": "mqtt", "topic": "zigbee2mqtt/hall", "command": "single"},
        "actions": ACTION,
    },
}


def build(kind, **extra):
    return build_routine(
        _FakeStore(),
        {
            "kind": kind,
            "name": kind,
            "ha_id": "test",
            "inputs": {**EXAMPLES[kind], **extra},
        },
    )


class Routines(unittest.IsolatedAsyncioTestCase):
    def test_native_automations(self):
        for kind in EXAMPLES:
            with self.subTest(kind=kind):
                result = build(kind)
                self.assertNotIn("$input", json.dumps(result))
                self.assertNotIn("use_blueprint", result)
                self.assertTrue(result.get("trigger") or result.get("triggers"))
                self.assertTrue(result.get("action") or result.get("actions"))

    def test_specific_fields(self):
        self.assertEqual(build("light")["trigger"][0]["offset"], "-00:15:00")
        self.assertEqual(build("blinds")["trigger_variables"]["t_open"], "07:30:00")
        self.assertEqual(len(build("shelly")["triggers"]), 1)
        self.assertEqual(build("learn")["trigger"][0]["payload"], "single")
        self.assertEqual(
            build("aqara")["action"][1]["choose"][8]["sequence"][0]["action"],
            "homeassistant.turn_on",
        )
        with self.assertRaises(ValueError):
            build("presence", actions_to_execute=[])

    def test_shelly_edges_and_events(self):
        for click, old, new in [("push", "off", "on"), ("release", "on", "off")]:
            row = build(
                "shelly", shelly_input_left="binary_sensor.wall", left_click_type=click
            )["triggers"][0]
            self.assertEqual((row["from"], row["to"]), (old, new))
        self.assertNotIn("to", build("shelly")["triggers"][0])
        with self.assertRaises(ValueError):
            build("shelly", inputs="both")

        with self.assertRaises(ValueError):
            build("shelly", inputs="both", shelly_input_right="event.input")
        build(
            "shelly",
            shelly_input_left="binary_sensor.wall",
            left_lights=[],
            left_switches=["switch.outlet"],
            left_custom_action_double=[{}],
        )

    def test_presence_in_named_zone(self):
        from jinja2 import Template

        rule = build("presence", presence_state="not_home_any")
        departure = rule["action"][0]["choose"][2]["conditions"][1]
        for old, new, expected in [
            ("home", "Work", True),
            ("Work", "not_home", False),
            ("unavailable", "home", False),
            ("home", "unavailable", False),
        ]:
            trigger = {
                "from_state": {"state": old},
                "to_state": {"domain": "person", "state": new},
            }
            conditions = [rule["condition"][0]["value_template"], departure]
            self.assertEqual(
                all(
                    Template(t).render(trigger=trigger).strip() == "True"
                    for t in conditions
                ),
                expected,
            )

    def test_incomplete_inputs(self):
        for inputs in [
            {"condition_on": [{}]},
            {"fixed_time_on": None},
            {"sunset_state": "invalid"},
            {"brightness": 101},
            {"enable_fixed_on": True, "days_slot_1": []},
            {"target_entity": ["switch.desk"]},
        ]:
            with self.assertRaises(ValueError):
                build("light", **inputs)

    async def test_learn_unsubscribes(self):
        for kind, details in [
            ("zha_event", {"command": "1_single", "endpoint_id": 1}),
            ("shelly.click", {"click_type": "single_push", "channel": 0}),
        ]:
            bus = Mock()
            task = asyncio.create_task(learn_signal(SimpleNamespace(bus=bus), kind))
            await asyncio.sleep(0)
            listener = bus.async_listen.call_args.args[1]
            if kind == "shelly.click":
                listener(
                    SimpleNamespace(
                        data={"device_id": "test", "click_type": "btn_down"}
                    )
                )
            listener(SimpleNamespace(data={"device_id": "test", **details}))
            signal = await task
            self.assertEqual(signal["data"], {"device_id": "test", **details})
            bus.async_listen.return_value.assert_called_once()
            self.assertEqual(
                build("learn", signal=signal)["trigger"][0]["event_data"],
                signal["data"],
            )

    async def test_mqtt_learning(self):
        subscribe = AsyncMock(return_value=Mock())
        component = SimpleNamespace(mqtt=SimpleNamespace(async_subscribe=subscribe))
        with patch.dict(sys.modules, {"homeassistant.components": component}):
            task = asyncio.create_task(learn_signal(None, "mqtt"))
            await asyncio.sleep(0)
            receive = subscribe.call_args.args[2]
            receive(
                SimpleNamespace(
                    retain=True, topic="zigbee2mqtt/hall/action", payload="ignored"
                )
            )
            receive(
                SimpleNamespace(
                    retain=False,
                    topic="zigbee2mqtt/hall",
                    payload='{"action":"double"}',
                )
            )
            signal = await task
            self.assertEqual(signal["command"], "double")
            subscribe.return_value.assert_called_once()

    async def test_configured_domain_and_device_link(self):
        store = _FakeStore(
            devices={
                "dev": {"category": "leuchte", "entities": {"primary": "switch.relay"}}
            }
        )
        store.get_categories = store.get_blinds = store.get_adaptive_light_config = dict
        registry = Mock()
        registry.async_list_areas.return_value = []
        registry.async_list_labels.return_value = []
        registry.async_list_floors.return_value = []
        registry.devices = {}
        registry.entities = {
            "light.hall": SimpleNamespace(
                entity_id="light.hall",
                domain="light",
                device_id=None,
                area_id="hall",
                labels={"evening"},
            )
        }
        registry.async_get = lambda eid: {
            "switch.relay": SimpleNamespace(id="relay"),
            "light.hall": SimpleNamespace(disabled_by=None),
        }.get(eid)
        registry.async_get_entity_id = lambda domain, platform, unique_id: (
            "light.hall" if unique_id == "companion_relay_light_relay" else None
        )
        helpers = sys.modules["homeassistant.helpers"]
        modules = {
            name + "_registry": SimpleNamespace(async_get=lambda _: registry)
            for name in ("area", "device", "entity", "floor", "label")
        }
        hass = SimpleNamespace(
            async_add_executor_job=asyncio.to_thread,
            states=SimpleNamespace(async_all=lambda _: [], get=lambda _: True),
        )
        items = [{"kind": "light", "inputs": {"target_entity": ["light.hall"]}}]
        items.extend(
            [
                {"kind": "adaptive", "inputs": {"target_label": "evening"}},
                {
                    "kind": "night",
                    "inputs": {
                        "target_areas": ["hall"],
                        "exclude_entities": ["light.hall"],
                    },
                },
            ]
        )
        entities = {"configured_target_ids": ["switch.relay"]}
        with patch.multiple(helpers, create=True, **modules):
            await overview(hass, store, items, entities)
        self.assertEqual(entities["configured_target_ids"], ["light.hall"])
        self.assertEqual(items[0]["device_ids"], ["dev"])
        self.assertEqual(items[1]["device_ids"], ["dev"])
        self.assertEqual(items[1]["area_ids"], ["hall"])
        self.assertEqual(items[2]["device_ids"], [])

    async def test_existing_blueprint_survives_all_operations(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "automations.yaml"
            original = b"# keep this comment\n- id: 'existing'\n  use_blueprint:\n    path: My/Old.yaml\n"
            path.write_bytes(original)
            hass = SimpleNamespace(
                config=SimpleNamespace(path=lambda _: str(path)),
                async_add_executor_job=asyncio.to_thread,
                services=SimpleNamespace(has_service=lambda *_: False),
            )
            store = _FakeStore()
            for kind, inputs in EXAMPLES.items():
                with self.subTest(kind=kind):
                    result = await ma.async_upsert_managed_automation(
                        hass,
                        store,
                        {
                            "name": kind,
                            "kind": kind,
                            "inputs": inputs,
                            "ha_id": "existing",
                        },
                    )
                    record = result["record"]
                    self.assertNotEqual(record["ha_id"], "existing")
                    self.assertTrue(path.read_bytes().startswith(original))
                    self.assertEqual(
                        (await ma.async_list_managed_automations(hass, store))[0][
                            "drift_status"
                        ],
                        "clean",
                    )
                    await ma.async_upsert_managed_automation(
                        hass, store, dict(record, name="New")
                    )
                    await ma.async_reset_managed_automation(hass, store, record["id"])
                    await ma.async_delete_managed_automation(hass, store, record["id"])
                    self.assertEqual(path.read_bytes(), original)
