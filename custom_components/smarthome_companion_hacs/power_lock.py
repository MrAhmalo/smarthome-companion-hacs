"""Watt-threshold power-off lock protection for outlets (steckdose) and relays (schalter)."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

# pyrefly: ignore [missing-import]
import homeassistant.const as _ha_const
from homeassistant.core import callback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

EVENT_CALL_SERVICE = getattr(_ha_const, "EVENT_CALL_SERVICE", "call_service")
STATE_ON = getattr(_ha_const, "STATE_ON", "on")
STATE_UNAVAILABLE = getattr(_ha_const, "STATE_UNAVAILABLE", "unavailable")
STATE_UNKNOWN = getattr(_ha_const, "STATE_UNKNOWN", "unknown")

POWER_LOCK_CATEGORIES = frozenset({"steckdose", "schalter"})
_GUARD_DOMAINS = frozenset({"switch", "light", "homeassistant"})
_GUARD_SERVICES = frozenset({"turn_off", "toggle"})


def _parse_watts(st) -> float | None:
    if st is None:
        return None
    raw = str(getattr(st, "state", "") or "").strip()
    if raw.lower() in ("", STATE_UNAVAILABLE, STATE_UNKNOWN, "none", "null", "nan"):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    attrs = getattr(st, "attributes", None) or {}
    unit = str(attrs.get("unit_of_measurement") or "W").strip().lower()
    if unit == "kw":
        val *= 1000.0
    elif unit == "mw":
        val /= 1000.0
    return val


def resolve_power_lock_config(store, entity_id: str) -> dict[str, Any] | None:
    """Return active power-lock config for `entity_id`, or None if disabled/inapplicable."""
    if not store or not entity_id:
        return None
    devices = store.get_devices() or {}
    for cfg in devices.values():
        if not isinstance(cfg, dict):
            continue
        cat = str(cfg.get("category") or "").strip().lower()
        opts = cfg.get("options") or {}
        ents = cfg.get("entities") or {}
        dev_name = cfg.get("custom_name") or entity_id

        subs = ents.get("sub_entities")
        if isinstance(subs, dict) and subs:
            for sub_eid, sub_cfg in subs.items():
                if not isinstance(sub_cfg, dict) or not sub_cfg.get("enabled", True):
                    continue
                if sub_eid != entity_id:
                    continue
                sub_cat = str(sub_cfg.get("category") or cat).strip().lower()
                if sub_cat not in POWER_LOCK_CATEGORIES:
                    return None
                enabled = sub_cfg.get("power_lock_enabled")
                if enabled is None:
                    enabled = opts.get("power_lock_enabled")
                watts_raw = sub_cfg.get("power_lock_watts")
                if watts_raw is None:
                    watts_raw = opts.get("power_lock_watts")
                power_eid = sub_cfg.get("power") or ents.get("power")
                if not enabled or not power_eid:
                    return None
                try:
                    threshold = float(watts_raw)
                except (TypeError, ValueError):
                    return None
                if not math.isfinite(threshold) or threshold <= 0:
                    return None
                return {
                    "enabled": True,
                    "watts": threshold,
                    "power_entity_id": str(power_eid),
                    "name": sub_cfg.get("custom_name") or sub_cfg.get("name") or dev_name,
                }

        if ents.get("primary") == entity_id:
            if cat not in POWER_LOCK_CATEGORIES:
                return None
            if not opts.get("power_lock_enabled"):
                return None
            power_eid = ents.get("power")
            if not power_eid:
                return None
            try:
                threshold = float(opts.get("power_lock_watts"))
            except (TypeError, ValueError):
                return None
            if not math.isfinite(threshold) or threshold <= 0:
                return None
            return {
                "enabled": True,
                "watts": threshold,
                "power_entity_id": str(power_eid),
                "name": dev_name,
            }

    # Also protect underlying transport entities of a power-locked Hybrid Master
    hybrids = store.get_hybrids() or {}
    for h_cfg in hybrids.values():
        if not isinstance(h_cfg, dict):
            continue
        for ch in h_cfg.get("channels") or []:
            if not isinstance(ch, dict):
                continue
            master_eid = ch.get("master_entity_id")
            if not master_eid:
                continue
            for src in (ch.get("sources") or {}).values():
                if isinstance(src, dict) and src.get("entity_id") == entity_id:
                    return resolve_power_lock_config(store, master_eid)
    return None


def grant_force_bypass(hass, entity_id: str, ttl_s: float = 5.0) -> None:
    if not hass or not entity_id:
        return
    domain_data = hass.data.setdefault(DOMAIN, {})
    bypass_map = domain_data.setdefault("_power_lock_bypass", {})
    bypass_map[entity_id] = time.monotonic() + max(0.5, float(ttl_s))


def is_force_bypassed(hass, entity_id: str) -> bool:
    if not hass or not entity_id:
        return False
    bypass_map = hass.data.get(DOMAIN, {}).get("_power_lock_bypass")
    if not isinstance(bypass_map, dict):
        return False
    until = bypass_map.get(entity_id, 0.0)
    if time.monotonic() < until:
        return True
    bypass_map.pop(entity_id, None)
    return False


def evaluate_power_lock(hass, store, entity_id: str, *, ignore_bypass: bool = False) -> dict[str, Any]:
    """Check whether turning off `entity_id` is currently blocked by a Watt power lock."""
    lock_cfg = resolve_power_lock_config(store, entity_id)
    if not lock_cfg:
        return {"blocked": False}

    if not ignore_bypass and is_force_bypassed(hass, entity_id):
        return {"blocked": False, "bypassed": True}

    target_st = hass.states.get(entity_id) if hass else None
    if target_st is None or str(target_st.state).strip().lower() != STATE_ON:
        return {"blocked": False, "threshold_watts": lock_cfg["watts"], "power_entity_id": lock_cfg["power_entity_id"]}

    power_eid = lock_cfg["power_entity_id"]
    power_st = hass.states.get(power_eid) if hass else None
    watts = _parse_watts(power_st)
    if watts is None:
        return {
            "blocked": True,
            "reason": "sensor_unavailable",
            "threshold_watts": lock_cfg["watts"],
            "current_watts": None,
            "power_entity_id": power_eid,
            "name": lock_cfg["name"],
        }

    if watts >= lock_cfg["watts"]:
        return {
            "blocked": True,
            "reason": "threshold_exceeded",
            "threshold_watts": lock_cfg["watts"],
            "current_watts": round(watts, 1),
            "power_entity_id": power_eid,
            "name": lock_cfg["name"],
        }

    return {
        "blocked": False,
        "threshold_watts": lock_cfg["watts"],
        "current_watts": round(watts, 1),
        "power_entity_id": power_eid,
        "name": lock_cfg["name"],
    }


async def async_safe_turn_off(hass, store, entity_id: str, *, force: bool = False) -> dict[str, Any]:
    """Turn off `entity_id` unless blocked by power lock; `force=True` intentionally overrides."""
    if not force:
        check = evaluate_power_lock(hass, store, entity_id)
        if check.get("blocked"):
            _LOGGER.warning(
                "Power-lock blocked turn_off for %s (%s: %s W >= %s W)",
                entity_id,
                check.get("reason"),
                check.get("current_watts"),
                check.get("threshold_watts"),
            )
            return {"success": False, **check}
    else:
        grant_force_bypass(hass, entity_id, ttl_s=6.0)

    dom = entity_id.split(".", 1)[0] if "." in entity_id else "switch"
    svc_dom = dom if dom in ("switch", "light", "input_boolean", "fan") else "homeassistant"
    await hass.services.async_call(svc_dom, "turn_off", {"entity_id": entity_id}, blocking=True)
    return {"success": True, "blocked": False, "forced": bool(force)}


def _extract_entity_ids(hass, service_data: dict[str, Any] | None) -> list[str]:
    if not isinstance(service_data, dict):
        return []
    out: list[str] = []
    raw = service_data.get("entity_id")
    if isinstance(raw, str) and raw:
        out.append(raw)
    elif isinstance(raw, (list, tuple, set)):
        out.extend(str(x) for x in raw if x)
    area_raw = service_data.get("area_id")
    dev_raw = service_data.get("device_id")
    if hass and (area_raw or dev_raw):
        try:
            # pyrefly: ignore [missing-import]
            from homeassistant.helpers import device_registry as dr, entity_registry as er
            ent_reg = er.async_get(hass)
            dev_reg = dr.async_get(hass)
            area_ids = {area_raw} if isinstance(area_raw, str) else set(area_raw or [])
            dev_ids = {dev_raw} if isinstance(dev_raw, str) else set(dev_raw or [])
            if area_ids:
                for d in dev_reg.devices.values():
                    if getattr(d, "area_id", None) in area_ids:
                        dev_ids.add(d.id)
            for e in ent_reg.entities.values():
                if (e.area_id and e.area_id in area_ids) or (e.device_id and e.device_id in dev_ids):
                    if e.entity_id not in out:
                        out.append(e.entity_id)
        except Exception:  # noqa: BLE001
            pass
    return out


def register_power_lock_guard(hass, store) -> None:
    """Guard against direct HA turn_off/toggle service calls on power-locked outlets/relays."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("_power_lock_guard_unsub"):
        return

    reassert_inflight: set[str] = set()

    async def _reassert_on(eid: str, check: dict[str, Any]) -> None:
        if eid in reassert_inflight:
            return
        reassert_inflight.add(eid)
        try:
            _LOGGER.warning(
                "Power-lock guard re-asserting ON for %s (%s: %s W / limit %s W)",
                eid,
                check.get("reason"),
                check.get("current_watts"),
                check.get("threshold_watts"),
            )
            await asyncio.sleep(0.15)
            if is_force_bypassed(hass, eid):
                return
            dom = eid.split(".", 1)[0] if "." in eid else "switch"
            svc_dom = dom if dom in ("switch", "light", "input_boolean", "fan") else "homeassistant"
            await hass.services.async_call(svc_dom, "turn_on", {"entity_id": eid}, blocking=False)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Power-lock guard turn_on failed for %s: %s", eid, err)
        finally:
            reassert_inflight.discard(eid)

    @callback
    def _on_call_service(event) -> None:
        data = getattr(event, "data", None) or {}
        dom = str(data.get("domain") or "").lower()
        svc = str(data.get("service") or "").lower()
        if dom not in _GUARD_DOMAINS or svc not in _GUARD_SERVICES:
            return
        eids = _extract_entity_ids(hass, data.get("service_data"))
        for eid in eids:
            check = evaluate_power_lock(hass, store, eid)
            if check.get("blocked"):
                hass.async_create_task(_reassert_on(eid, check))

    domain_data["_power_lock_guard_unsub"] = hass.bus.async_listen(EVENT_CALL_SERVICE, _on_call_service)
