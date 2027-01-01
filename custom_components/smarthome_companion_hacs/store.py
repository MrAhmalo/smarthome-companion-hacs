import asyncio
import logging
import copy
import re
from homeassistant.helpers.storage import Store
from .const import STORAGE_KEY, STORAGE_VERSION, DEFAULT_CATEGORIES

_LOGGER = logging.getLogger(__name__)

class CompanionStore:
    def __init__(self, hass):
        self.hass = hass
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._save_lock = asyncio.Lock()
        self.data = {
            "blinds": {},
            "irrigation": {},
            "settings": {},
            "devices": {},
            "categories": {},
            "dismissed_devices": [],
            "adaptive_light": {},
            "simulation": {},
            "notifications": {},
            "health_watchdog": {},
            "managed_automations": {},
            "groups": {},
            "hybrids": {},
            "hybrid_settings": {
                "preferred_protocol": "zigbee",
                "protocol_priority": ["zigbee", "matter", "wlan"],
                "failover_timeout_s": 1.8,
                "desync_guard_s": 2.5,
                "event_debounce_ms": 400,
            },
            "dismissed_hybrid_pairs": [],
            "dashboard": None,
            "walldisplay_config": None,
            "migrations": {},
        }

    async def async_load(self):
        saved = await self._store.async_load()
        if saved:
            self.data = saved
            # Ensure new keys exist for backward compatibility
            self.data.setdefault("devices", {})
            self.data.setdefault("settings", {})
            self.data.setdefault("categories", {})
            self.data.setdefault("dismissed_devices", [])
            self.data.setdefault("adaptive_light", {})
            self.data.setdefault("simulation", {})
            self.data.setdefault("notifications", {})
            self.data.setdefault("health_watchdog", {})
            self.data.setdefault("managed_automations", {})
            self.data.setdefault("groups", {})
            self.data.setdefault("hybrids", {})
            self.data.setdefault(
                "hybrid_settings",
                {
                    "preferred_protocol": "zigbee",
                    "protocol_priority": ["zigbee", "matter", "wlan"],
                    "failover_timeout_s": 1.8,
                    "desync_guard_s": 2.5,
                    "event_debounce_ms": 400,
                },
            )
            self.data.setdefault("dismissed_hybrid_pairs", [])
            self.data.setdefault("dashboard", None)
            self.data.setdefault("walldisplay_config", None)
            self.data.setdefault("migrations", {})

            # Migrate / sanitize zone IDs in irrigation store if they contain invalid characters
            irrigation = self.data.get("irrigation")
            if isinstance(irrigation, dict) and "zones" in irrigation:
                modified = False
                for z in irrigation.get("zones", []):
                    zid = str(z.get("id", ""))
                    clean_id = re.sub(r"[^a-zA-Z0-9_]", "", zid).lower()
                    if clean_id and clean_id != zid:
                        z["id"] = clean_id
                        modified = True
                if modified:
                    await self.async_save()
        return self.data

    async def _async_save_unlocked(self, data=None):
        """Serialize and write store data while `_save_lock` is held."""
        if data is not None and data is not self.data:
            self.data = data

        try:
            # We deepcopy to avoid mutating the dict while it's being serialized
            # by Home Assistant's executor job, which could raise
            # "dictionary changed size during iteration".
            data_to_save = copy.deepcopy(self.data)
        except Exception as e:
            _LOGGER.error("Deepcopy failed in CompanionStore, falling back to JSON copy: %s", e)
            import json
            # Fallback to json dump/load to strip uncopyable/unserializable objects
            data_to_save = json.loads(json.dumps(self.data, default=str))

        try:
            await self._store.async_save(data_to_save)
            return True
        except Exception as e:
            _LOGGER.error("HA Store async_save failed: %s", e)
            return False

    async def async_save(self, data=None):
        """Save the current data to disk.
        
        If data is provided, it will be set as the current data first.
        """
        async with self._save_lock:
            return await self._async_save_unlocked(data)

    async def _async_set_and_save(self, key: str, value) -> bool:
        async with self._save_lock:
            self.data[key] = value
            return await self._async_save_unlocked()

    async def async_update_dashboard_config(self, mutator_fn):
        """Atomically read, mutate, and save `self.data["dashboard"]` under `_save_lock`.

        `mutator_fn(current_config)` may return `(new_config, extra_result, should_save)`
        or `new_config`. Returns `(ok, new_config, extra_result)`.
        """
        async with self._save_lock:
            cur = self.get_dashboard_config()
            if cur is None:
                cur = self.data.get("dashboard")
            res = mutator_fn(cur)
            extra = None
            should_save = True
            if isinstance(res, tuple):
                if len(res) == 3:
                    new_cfg, extra, should_save = res
                elif len(res) == 2:
                    new_cfg, extra = res
                else:
                    new_cfg = res[0]
            else:
                new_cfg = res
            self.data["dashboard"] = new_cfg
            if not should_save:
                return True, new_cfg, extra
            if "save_dashboard_config" in getattr(self, "__dict__", {}):
                ok = await self.save_dashboard_config(new_cfg)
            else:
                ok = await self._async_save_unlocked()
            return ok, new_cfg, extra

    # ── Blinds ──

    def get_blinds(self):
        return self.data.get("blinds", {})

    async def save_blinds(self, blinds_data):
        return await self._async_set_and_save("blinds", blinds_data)

    # ── Irrigation ──

    def get_irrigation(self):
        return self.data.get("irrigation", {})

    async def save_irrigation(self, data):
        return await self._async_set_and_save("irrigation", data)

    # ── Devices ──

    def get_devices(self):
        return self.data.get("devices", {})

    async def save_devices(self, devices_data):
        return await self._async_set_and_save("devices", devices_data)

    # ── Groups ──

    def get_groups(self):
        return self.data.get("groups", {})

    async def save_groups(self, groups_data):
        return await self._async_set_and_save("groups", groups_data)

    # ── Hybrids (Multi-Protocol Devices) ──

    def get_hybrids(self):
        hybrids = self.data.get("hybrids")
        return hybrids if isinstance(hybrids, dict) else {}

    async def save_hybrids(self, hybrids_data):
        return await self._async_set_and_save("hybrids", hybrids_data if isinstance(hybrids_data, dict) else {})

    def get_hybrid_settings(self):
        defaults = {
            "preferred_protocol": "zigbee",
            "protocol_priority": ["zigbee", "matter", "wlan"],
            "failover_timeout_s": 1.8,
            "desync_guard_s": 2.5,
            "event_debounce_ms": 400,
        }
        cur = self.data.get("hybrid_settings")
        if not isinstance(cur, dict):
            return dict(defaults)
        merged = dict(defaults)
        merged.update(cur)
        if merged.get("preferred_protocol") not in ("zigbee", "wlan", "matter"):
            merged["preferred_protocol"] = "zigbee"
        return merged

    async def save_hybrid_settings(self, cfg):
        async with self._save_lock:
            cur = self.get_hybrid_settings()
            if isinstance(cfg, dict):
                cur.update(cfg)
            pref = cur.get("preferred_protocol")
            if pref not in ("zigbee", "wlan", "matter"):
                pref = "zigbee"
            cur["preferred_protocol"] = pref
            cur["protocol_priority"] = [pref] + [p for p in ("zigbee", "matter", "wlan") if p != pref]
            self.data["hybrid_settings"] = cur
            return await self._async_save_unlocked()

    def get_dismissed_hybrid_pairs(self):
        raw = self.data.get("dismissed_hybrid_pairs")
        return raw if isinstance(raw, list) else []

    async def save_dismissed_hybrid_pairs(self, pairs):
        return await self._async_set_and_save(
            "dismissed_hybrid_pairs",
            list(dict.fromkeys(str(p) for p in (pairs or []) if p)),
        )

    def get_hidden_hybrid_ids(self) -> tuple[set[str], set[str]]:
        """Return (underlying_device_ids, underlying_entity_ids) hidden from dashboards/automation scans."""
        dev_ids: set[str] = set()
        ent_ids: set[str] = set()
        for h_cfg in self.get_hybrids().values():
            if not isinstance(h_cfg, dict):
                continue
            for t_info in (h_cfg.get("transports") or {}).values():
                if isinstance(t_info, dict) and t_info.get("device_id"):
                    dev_ids.add(str(t_info["device_id"]))
            for ch in h_cfg.get("channels") or []:
                if not isinstance(ch, dict):
                    continue
                for src in (ch.get("sources") or {}).values():
                    if isinstance(src, dict) and src.get("entity_id"):
                        ent_ids.add(str(src["entity_id"]))
            for s_spec in h_cfg.get("sensors") or []:
                if not isinstance(s_spec, dict):
                    continue
                for src in (s_spec.get("sources") or {}).values():
                    if isinstance(src, dict) and src.get("entity_id"):
                        ent_ids.add(str(src["entity_id"]))
            for ev in h_cfg.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                for src in ev.get("sources") or []:
                    if isinstance(src, dict) and src.get("entity_id"):
                        ent_ids.add(str(src["entity_id"]))
        return dev_ids, ent_ids

    # ── Categories ──

    def get_categories(self):
        """Returns merged default + custom categories."""
        custom = self.data.get("categories", {})
        merged = dict(DEFAULT_CATEGORIES)
        merged.update(custom)
        return merged

    def get_custom_categories(self):
        """Returns only user-defined categories."""
        return self.data.get("categories", {})

    async def save_categories(self, categories_data):
        return await self._async_set_and_save("categories", categories_data)

    # ── Dismissed Devices ──

    def get_dismissed_devices(self):
        return self.data.get("dismissed_devices", [])

    async def save_dismissed_devices(self, dismissed):
        return await self._async_set_and_save("dismissed_devices", dismissed)

    # ── Adaptive Light ──

    def get_adaptive_light_config(self):
        return self.data.get("adaptive_light", {})

    async def save_adaptive_light_config(self, config: dict):
        return await self._async_set_and_save("adaptive_light", config)

    # ── Dashboard ──

    def get_dashboard_config(self):
        """Returns the stored dashboard config or None if never initialised."""
        return self.data.get("dashboard")

    async def save_dashboard_config(self, config: dict):
        return await self._async_set_and_save("dashboard", config)

    # ── Walldisplay Config (Flutter SSOT Sync) ──

    def get_walldisplay_config(self):
        """Returns the stored walldisplay SSOT bundle or None if awaiting master."""
        return self.data.get("walldisplay_config")

    async def save_walldisplay_config(self, payload: dict):
        return await self._async_set_and_save("walldisplay_config", payload)

    # ── Settings ──

    def get_settings(self) -> dict:
        settings = self.data.get("settings")
        return settings if isinstance(settings, dict) else {}

    async def save_settings(self, settings: dict) -> bool:
        return await self._async_set_and_save(
            "settings",
            settings if isinstance(settings, dict) else {},
        )

    # ── Notifications & Health Watchdog ──

    def get_notification_config(self) -> dict:
        cfg = self.data.get("notifications")
        return cfg if isinstance(cfg, dict) else {}

    async def save_notification_config(self, cfg: dict) -> bool:
        return await self._async_set_and_save(
            "notifications",
            cfg if isinstance(cfg, dict) else {},
        )

    def get_health_watchdog_config(self) -> dict:
        cfg = self.data.get("health_watchdog")
        return cfg if isinstance(cfg, dict) else {}

    async def save_health_watchdog_config(self, cfg: dict) -> bool:
        return await self._async_set_and_save(
            "health_watchdog",
            cfg if isinstance(cfg, dict) else {},
        )

    # ── Managed Native HA Automations ──

    def get_managed_automations(self) -> dict:
        raw = self.data.get("managed_automations")
        return raw if isinstance(raw, dict) else {}

    async def save_managed_automations(self, automations: dict) -> bool:
        return await self._async_set_and_save(
            "managed_automations",
            automations if isinstance(automations, dict) else {},
        )

    # ── Migrations ──

    def get_migrations(self) -> dict:
        migrations = self.data.get("migrations")
        if not isinstance(migrations, dict):
            migrations = {}
            self.data["migrations"] = migrations
        return migrations

    async def set_migration_done(self, name: str, value=True) -> bool:
        async with self._save_lock:
            self.get_migrations()[name] = value
            return await self._async_save_unlocked()
