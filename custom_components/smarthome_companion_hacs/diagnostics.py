"""Home Assistant diagnostics support for SmartHome Companion Backend."""
from __future__ import annotations

from typing import Any

# pyrefly: ignore [missing-import]
from homeassistant.components.diagnostics import async_redact_data
# pyrefly: ignore [missing-import]
from homeassistant.config_entries import ConfigEntry
# pyrefly: ignore [missing-import]
from homeassistant.core import HomeAssistant

from .const import DOMAIN, VERSION
from .entity_resolver import get_hidden_hybrid_ids

TO_REDACT = {
    "token",
    "access_token",
    "api_key",
    "password",
    "haToken",
    "massToken",
    "immichApiKey",
    "mqttPassword",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics snapshot for SmartHome Companion."""
    domain_data = hass.data.get(DOMAIN) or {}
    store = domain_data.get("store")
    blinds_mgr = domain_data.get("blinds_manager")
    sim_mgr = domain_data.get("simulation_manager")
    adaptive_mgr = domain_data.get("adaptive_light_manager")
    hybrid_mgr = domain_data.get("hybrid_manager")
    health_watchdog = domain_data.get("health_watchdog")
    notif_dispatcher = domain_data.get("notification_dispatcher")

    if store is None:
        return {"version": VERSION, "error": "store_not_initialized"}

    hidden_devs, hidden_ents = get_hidden_hybrid_ids(store)
    blinds_cfg = store.get_blinds() or {}
    irrigation_cfg = store.get_irrigation() or {}
    zones = irrigation_cfg.get("zones", []) if isinstance(irrigation_cfg, dict) else []

    blinds_traces: dict[str, Any] = {}
    if blinds_mgr is not None and hasattr(blinds_mgr, "get_traces"):
        for eid in blinds_cfg:
            traces = blinds_mgr.get_traces(eid)
            if traces:
                blinds_traces[eid] = traces

    hybrid_summary: dict[str, Any] = {
        "count": len(store.get_hybrids() or {}),
        "hidden_device_count": len(hidden_devs),
        "hidden_entity_count": len(hidden_ents),
        "settings": store.get_hybrid_settings(),
        "dismissed_pairs_count": len(store.get_dismissed_hybrid_pairs()),
    }
    if hybrid_mgr is not None and hasattr(hybrid_mgr, "get_runtime_snapshot"):
        try:
            hybrid_summary["runtime"] = hybrid_mgr.get_runtime_snapshot()
        except Exception as err:  # noqa: BLE001
            hybrid_summary["runtime_error"] = str(err)

    payload = {
        "version": VERSION,
        "entry_id": entry.entry_id,
        "counts": {
            "devices": len(store.get_devices() or {}),
            "groups": len(store.get_groups() or {}),
            "hybrids": len(store.get_hybrids() or {}),
            "blinds": len(blinds_cfg),
            "irrigation_zones": len(zones),
            "managed_automations": len(store.get_managed_automations() or {}),
            "dismissed_devices": len(store.get_dismissed_devices() or []),
            "custom_categories": len(store.get_custom_categories() or {}),
        },
        "holiday_flags": {
            "date": store.data.get("holiday_flags_date"),
            "today_is_holiday": bool(store.data.get("today_is_holiday")),
            "today_is_vacation": bool(store.data.get("today_is_vacation")),
            "today_is_urlaub": bool(store.data.get("today_is_urlaub")),
            "tomorrow_is_holiday": bool(store.data.get("tomorrow_is_holiday")),
            "tomorrow_is_vacation": bool(store.data.get("tomorrow_is_vacation")),
            "tomorrow_is_urlaub": bool(store.data.get("tomorrow_is_urlaub")),
        },
        "simulation": {
            "enabled": bool((store.data.get("simulation") or {}).get("enabled")),
            "active": bool(getattr(sim_mgr, "is_active", False)) if sim_mgr else False,
            "active_triggers": list(getattr(sim_mgr, "active_triggers", [])) if sim_mgr else [],
        },
        "adaptive_light": {
            "enabled": bool(adaptive_mgr.is_enabled()) if adaptive_mgr else False,
            "manual_overrides": len(getattr(adaptive_mgr, "_manual_overrides", {}))
            if adaptive_mgr
            else 0,
        },
        "hybrids": hybrid_summary,
        "blinds_traces": blinds_traces,
        "health_watchdog": health_watchdog.get_status() if health_watchdog else None,
        "notifications_recent": {
            "count": len(notif_dispatcher.get_recent_notifications(50)) if notif_dispatcher else 0,
            "items": notif_dispatcher.get_recent_notifications(10) if notif_dispatcher else [],
        },
        "migrations": store.get_migrations(),
        "walldisplay_config_meta": {
            "initialized": isinstance(store.get_walldisplay_config(), dict),
            "version": (store.get_walldisplay_config() or {}).get("version", 0)
            if isinstance(store.get_walldisplay_config(), dict)
            else 0,
            "updated_at": (store.get_walldisplay_config() or {}).get("updated_at")
            if isinstance(store.get_walldisplay_config(), dict)
            else None,
        },
    }
    return async_redact_data(payload, TO_REDACT)
