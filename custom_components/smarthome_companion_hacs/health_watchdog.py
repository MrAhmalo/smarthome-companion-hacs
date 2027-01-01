"""Device Health & Safety Watchdog for SmartHome Companion.

Monitors ONLY Companion-configured devices, groups, and hybrid masters via
EntityResolver so hidden underlying hybrid transport entities never cause
duplicate or false alarms.
"""
from __future__ import annotations

from datetime import timedelta
import logging
import math
from typing import Any

# pyrefly: ignore [missing-import]
from homeassistant.core import callback
# pyrefly: ignore [missing-import]
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
# pyrefly: ignore [missing-import]
import homeassistant.util.dt as dt_util

from .const import DOMAIN
from .entity_resolver import get_configured_entity_ids, get_hidden_hybrid_ids
from .util import safe_fire_event

_LOGGER = logging.getLogger(__name__)

SAFETY_DEVICE_CLASSES = frozenset({"smoke", "moisture", "gas"})
_BATTERY_COOLDOWN_S = 24 * 3600
_OFFLINE_COOLDOWN_S = 6 * 3600
_SAFETY_COOLDOWN_S = 5 * 60
_BATTERY_HYSTERESIS_PCT = 5.0


def _parse_float(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in ("", "unavailable", "unknown", "none", "null", "nan"):
        return None
    try:
        val = float(s)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


class HealthWatchdog:
    """Monitors low battery, prolonged offline states, and critical safety alarms."""

    def __init__(self, hass, store, dispatcher) -> None:
        self.hass = hass
        self.store = store
        self.dispatcher = dispatcher
        self._interval_unsub = None
        self._safety_unsub = None
        # Ephemeral runtime state (never persisted in CompanionStore)
        self._offline_since: dict[str, Any] = {}
        self._low_battery_entities: dict[str, dict[str, Any]] = {}
        self._offline_entities: dict[str, dict[str, Any]] = {}
        self._safety_alarms: dict[str, dict[str, Any]] = {}
        self._last_check_at: str | None = None

    def get_config(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "enabled": True,
            "battery_threshold_pct": 20,
            "offline_minutes": 60,
            "monitor_smoke": True,
            "monitor_moisture": True,
            "check_interval_min": 15,
        }
        raw = (
            self.store.get_health_watchdog_config()
            if hasattr(self.store, "get_health_watchdog_config")
            else {}
        )
        if isinstance(raw, dict):
            defaults.update(raw)
        return defaults

    def _collect_monitored_entities(self) -> tuple[list[str], list[str], list[str]]:
        """Return `(battery_eids, primary_eids, safety_binary_eids)` strictly excluding hidden hybrids."""
        _, hidden_ent_ids = get_hidden_hybrid_ids(self.store)
        configured = get_configured_entity_ids(
            self.store,
            include_groups=True,
            exclude_hidden_hybrids=True,
        )

        battery_eids: list[str] = []
        primary_eids: list[str] = []
        safety_eids: list[str] = []
        seen_bat: set[str] = set()
        seen_prim: set[str] = set()
        seen_safe: set[str] = set()

        def _check_battery(eid: str | None) -> None:
            if not eid or eid in hidden_ent_ids or eid in seen_bat:
                return
            st = self.hass.states.get(eid)
            if st is None:
                return
            attrs = getattr(st, "attributes", None) or {}
            dc = str(attrs.get("device_class") or "").lower()
            if dc == "battery" and eid.startswith("sensor."):
                seen_bat.add(eid)
                battery_eids.append(eid)

        def _check_safety(eid: str | None) -> None:
            if not eid or eid in hidden_ent_ids or eid in seen_safe:
                return
            if not eid.startswith("binary_sensor."):
                return
            st = self.hass.states.get(eid)
            if st is None:
                return
            attrs = getattr(st, "attributes", None) or {}
            dc = str(attrs.get("device_class") or "").lower()
            if dc in SAFETY_DEVICE_CLASSES:
                seen_safe.add(eid)
                safety_eids.append(eid)

        for eid in configured:
            if eid not in seen_prim:
                seen_prim.add(eid)
                primary_eids.append(eid)
            _check_battery(eid)
            _check_safety(eid)

        # Also check explicit battery/smoke sensors declared inside device configs
        devices = (self.store.get_devices() if hasattr(self.store, "get_devices") else None) or {}
        for cfg in devices.values():
            if not isinstance(cfg, dict):
                continue
            ents = cfg.get("entities") or {}
            if not isinstance(ents, dict):
                continue
            bat_id = ents.get("battery")
            if bat_id:
                _check_battery(str(bat_id))
            smoke_id = ents.get("smoke")
            if smoke_id:
                _check_safety(str(smoke_id))

        return battery_eids, primary_eids, safety_eids

    async def async_setup(self) -> None:
        await self.async_reload()

    async def async_reload(self) -> None:
        self.unload()
        cfg = self.get_config()
        if not cfg.get("enabled", True):
            return

        interval_min = max(1, int(cfg.get("check_interval_min", 15) or 15))
        self._interval_unsub = async_track_time_interval(
            self.hass, self._async_periodic_check, timedelta(minutes=interval_min)
        )

        _, _, safety_eids = self._collect_monitored_entities()
        if safety_eids:
            self._safety_unsub = async_track_state_change_event(
                self.hass, safety_eids, self._handle_safety_event
            )

        await self.async_run_check()

    def unload(self) -> None:
        if self._interval_unsub:
            self._interval_unsub()
            self._interval_unsub = None
        if self._safety_unsub:
            self._safety_unsub()
            self._safety_unsub = None

    @callback
    def _handle_safety_event(self, event) -> None:
        eid = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        if not eid or new_state is None:
            return
        old_state = event.data.get("old_state")
        old_val = str(getattr(old_state, "state", "") or "").lower()
        new_val = str(getattr(new_state, "state", "") or "").lower()
        if new_val == "on" and old_val != "on":
            self.hass.async_create_task(self._async_trigger_safety_alarm(eid, new_state))
        elif new_val == "off" and eid in self._safety_alarms:
            self._safety_alarms.pop(eid, None)
            safe_fire_event(self.hass, f"{DOMAIN}_health_updated")

    async def _async_trigger_safety_alarm(self, eid: str, state_obj) -> None:
        cfg = self.get_config()
        if not cfg.get("enabled", True):
            return
        _, hidden_ent_ids = get_hidden_hybrid_ids(self.store)
        if eid in hidden_ent_ids:
            return

        attrs = getattr(state_obj, "attributes", None) or {}
        dc = str(attrs.get("device_class") or "safety").lower()
        if dc == "smoke" and not cfg.get("monitor_smoke", True):
            return
        if dc == "moisture" and not cfg.get("monitor_moisture", True):
            return

        friendly = str(attrs.get("friendly_name") or eid)
        now_iso = dt_util.now().isoformat()
        self._safety_alarms[eid] = {
            "entity_id": eid,
            "name": friendly,
            "device_class": dc,
            "triggered_at": now_iso,
        }
        safe_fire_event(self.hass, f"{DOMAIN}_health_updated")

        label = {
            "smoke": "Rauchalarm",
            "moisture": "Wasseralarm",
            "gas": "Gasalarm",
        }.get(dc, "Sicherheitsalarm")
        await self.dispatcher.async_send(
            key=f"safety_{eid}",
            title=f"{label}: {friendly}",
            message=f"{friendly} hat ausgelöst ({label}).",
            severity="critical",
            cooldown_s=_SAFETY_COOLDOWN_S,
            data={"entity_id": eid, "device_class": dc},
        )

    async def _async_periodic_check(self, _now=None) -> None:
        await self.async_run_check()

    async def async_run_check(self) -> dict[str, Any]:
        cfg = self.get_config()
        if not cfg.get("enabled", True):
            return self.get_status()

        now = dt_util.now()
        self._last_check_at = now.isoformat()
        threshold = float(cfg.get("battery_threshold_pct", 20))
        offline_limit = timedelta(minutes=max(1, int(cfg.get("offline_minutes", 60))))

        battery_eids, primary_eids, safety_eids = self._collect_monitored_entities()
        changed = False

        # 1. Low battery check with hysteresis recovery
        seen_low: set[str] = set()
        for eid in battery_eids:
            st = self.hass.states.get(eid)
            val = _parse_float(getattr(st, "state", None))
            if val is None:
                continue
            attrs = getattr(st, "attributes", None) or {}
            friendly = str(attrs.get("friendly_name") or eid)

            if val <= threshold:
                seen_low.add(eid)
                if eid not in self._low_battery_entities:
                    changed = True
                self._low_battery_entities[eid] = {
                    "entity_id": eid,
                    "name": friendly,
                    "level_pct": round(val, 1),
                    "detected_at": self._low_battery_entities.get(eid, {}).get("detected_at", self._last_check_at),
                }
                await self.dispatcher.async_send(
                    key=f"battery_{eid}",
                    title=f"Batterie schwach: {friendly}",
                    message=f"Ladestand bei {round(val)}% (Schwellwert {round(threshold)}%).",
                    severity="warning",
                    cooldown_s=_BATTERY_COOLDOWN_S,
                    data={"entity_id": eid, "battery_pct": round(val, 1)},
                )
            elif eid in self._low_battery_entities and val >= (threshold + _BATTERY_HYSTERESIS_PCT):
                self._low_battery_entities.pop(eid, None)
                self.dispatcher.clear_cooldown(f"battery_{eid}")
                changed = True

        # Remove batteries no longer configured
        for stale in list(self._low_battery_entities):
            if stale not in battery_eids:
                self._low_battery_entities.pop(stale, None)
                changed = True

        # 2. Prolonged offline check (`unavailable`)
        for eid in primary_eids:
            st = self.hass.states.get(eid)
            state_val = str(getattr(st, "state", "") or "").lower() if st is not None else "unavailable"
            if state_val == "unavailable":
                since = self._offline_since.get(eid)
                if since is None:
                    self._offline_since[eid] = now
                    continue
                if (now - since) >= offline_limit:
                    attrs = getattr(st, "attributes", None) or {}
                    friendly = str(attrs.get("friendly_name") or eid)
                    offline_min = int((now - since).total_seconds() // 60)
                    if eid not in self._offline_entities:
                        changed = True
                    self._offline_entities[eid] = {
                        "entity_id": eid,
                        "name": friendly,
                        "offline_since": since.isoformat(),
                        "offline_minutes": offline_min,
                    }
                    await self.dispatcher.async_send(
                        key=f"offline_{eid}",
                        title=f"Gerät offline: {friendly}",
                        message=f"{friendly} seit {offline_min} Min. nicht erreichbar.",
                        severity="warning",
                        cooldown_s=_OFFLINE_COOLDOWN_S,
                        data={"entity_id": eid, "offline_minutes": offline_min},
                    )
            else:
                if eid in self._offline_since:
                    self._offline_since.pop(eid, None)
                if eid in self._offline_entities:
                    self._offline_entities.pop(eid, None)
                    self.dispatcher.clear_cooldown(f"offline_{eid}")
                    changed = True

        for stale in list(self._offline_entities):
            if stale not in primary_eids:
                self._offline_entities.pop(stale, None)
                self._offline_since.pop(stale, None)
                changed = True

        # 3. Sync currently active safety alarms (in case state was already 'on' before setup)
        for eid in safety_eids:
            st = self.hass.states.get(eid)
            state_val = str(getattr(st, "state", "") or "").lower() if st is not None else ""
            if state_val == "on" and eid not in self._safety_alarms:
                await self._async_trigger_safety_alarm(eid, st)
                changed = True
            elif state_val != "on" and eid in self._safety_alarms:
                self._safety_alarms.pop(eid, None)
                changed = True

        if changed:
            safe_fire_event(self.hass, f"{DOMAIN}_health_updated")

        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        low_bat = list(self._low_battery_entities.values())
        offline = list(self._offline_entities.values())
        safety = list(self._safety_alarms.values())
        return {
            "enabled": bool(self.get_config().get("enabled", True)),
            "last_check_at": self._last_check_at,
            "active_issues": {
                "low_battery": low_bat,
                "offline": offline,
                "safety_alarm": safety,
            },
            "counts": {
                "low_battery": len(low_bat),
                "offline": len(offline),
                "safety_alarm": len(safety),
                "total": len(low_bat) + len(offline) + len(safety),
            },
            "config": self.get_config(),
        }
