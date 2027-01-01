"""Regression tests for configured Companion domains (no HA runtime required)."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "smarthome_companion_hacs"))
from device_domains import configured_relays, effective_id, incompatible_channel, target_domain
from const import DEFAULT_CATEGORIES
sys.path.pop(0)


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.row = SimpleNamespace(domain="switch", platform="test", entity_id="switch.flur", id="stable", unique_id="relay", area_id="flur")
        self.registry = Mock()
        self.registry.entities = {"switch.flur": self.row}
        self.registry.async_get = self.registry.entities.get
        self.store = Mock()
        self.store.get_categories.return_value = {}
        self.store.get_hidden_hybrid_ids.return_value = set(), set()
        self.device = {"category": "leuchte", "entities": {"primary": "switch.flur", "primary_unique_id": "relay"}}
        self.store.get_devices.return_value = {"d": self.device}

    def lights(self):
        return dict(configured_relays(self.store, self.registry, "light"))

    def test_existing_and_renamed(self):
        key, = self.lights()
        self.row.entity_id = "switch.neu"
        self.registry.entities["switch.neu"] = self.registry.entities.pop("switch.flur")
        self.assertEqual(self.lights(), {key: ("switch.neu", "neu", "flur")})

    def test_mixed_channels(self):
        self.device["entities"]["sub_entities"] = {
            "switch.flur": {"custom_name": "Decke"},
            "switch.other": {"category": "steckdose"},
            "switch.disabled": {"enabled": False},
            "light.native": {},
        }
        self.assertEqual(list(self.lights().values()), [("switch.flur", "Decke", "flur")])

    def test_reclassification_and_hidden(self):
        self.device["category"] = "schalter"
        self.assertFalse(self.lights())
        self.device["category"] = "light"
        self.store.get_hidden_hybrid_ids.return_value = {"d"}, set()
        self.assertFalse(self.lights())

    def test_registry_name_and_disabled_fallback(self):
        self.registry.async_get_entity_id.return_value = "light.flur_2"
        light = SimpleNamespace(disabled_by=None)
        self.registry.entities["light.flur_2"] = light
        self.assertEqual(effective_id(self.registry, "switch.flur", "leuchte", "test"), "light.flur_2")
        light.disabled_by = "user"
        self.assertEqual(effective_id(self.registry, "switch.flur", "leuchte", "test"), "switch.flur")

    def test_all_builtin_categories(self):
        for category in DEFAULT_CATEGORIES:
            domain = target_domain(category, "")
            self.assertNotEqual(domain, category)
            self.assertIsNone(incompatible_channel({"primary": domain + ".test"}, category, {}))
        self.assertEqual(target_domain("szene", "script.test"), "script")

    def test_channels_use_independent_domains(self):
        channels = {"switch.a": {"category": "wasserventil"},
                    "switch.b": {"category": "jalousie"},
                    "light.c": {"category": "steckdose"},
                    "switch.d": {"category": "fernseher"},
                    "switch.e": {"category": "pumpe"}}
        self.device["entities"]["sub_entities"] = channels
        for target, source in [("valve", "switch.a"), ("cover", "switch.b"),
                               ("switch", "light.c"), ("media_player", "switch.d")]:
            result = dict(configured_relays(self.store, self.registry, target))
            self.assertEqual([v[0] for v in result.values()], [source])
        self.assertFalse(self.lights())

    def test_custom_domain_and_mismatch(self):
        self.store.get_categories.return_value = {"garten": {"domain": "valve"}}
        self.device["category"] = "garten"
        self.assertEqual(len(dict(configured_relays(self.store, self.registry, "valve"))), 1)
        for category, domain in [("kamera", "camera"), ("klima", "climate"),
                                 ("rauchmelder", "binary_sensor")]:
            self.assertEqual(incompatible_channel(self.device["entities"], category, {}),
                             ("switch.flur", domain))
