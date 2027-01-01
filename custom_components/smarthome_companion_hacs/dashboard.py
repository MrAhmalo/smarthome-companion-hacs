"""Companion dashboard: sidebar panel, self-healing layout resolver and WebSocket API.

The panel is a self-contained custom panel (vanilla web components, no HACS
cards required).  The room/tile layout is *resolved server-side on every
request* from the Companion device store, so renaming an entity or setting a
device up again can never leave a dead tile behind:

* tiles reference entities via the immutable ``unique_id`` first
* the current ``entity_id`` is looked up in the entity registry
* area assignment comes from the live HA registries
"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlparse

# pyrefly: ignore [missing-import]
import voluptuous as vol
# pyrefly: ignore [missing-import]
from homeassistant.components import frontend, panel_custom, websocket_api
# pyrefly: ignore [missing-import]
from homeassistant.components.http import StaticPathConfig
# pyrefly: ignore [missing-import]
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
# pyrefly: ignore [missing-import]
from homeassistant.core import callback
# pyrefly: ignore [missing-import]
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from .const import DOMAIN, VERSION
from .device_domains import effective_id
from .entity_sync import (
    _suppress_internal_rename_event,
    async_sync_renamed_entities,
    slugify_ha,
)

_LOGGER = logging.getLogger(__name__)

PANEL_URL = "companion-dashboard"
STATIC_URL = "/smarthome_companion_hacs_static"
UPDATE_EVENT = f"{DOMAIN}_dashboard_updated"

# Registry events that make the client re-fetch its layout.
_WATCHED_EVENTS = (
    "entity_registry_updated",
    "device_registry_updated",
    "area_registry_updated",
    UPDATE_EVENT,
)

# Sort weight of device categories inside a room (lower = further up).
# Strict priority: 0. Rauchmelder, 1. Jalousien (Rollläden), 2. Medien (TV / Apple TV), 3. Der Rest (Lichter, Schalter, etc.)
_CATEGORY_WEIGHT = {
    "rauchmelder": 0,
    "jalousie": 1,
    "cover": 1,
    "fernseher": 2,
    "medien": 2,
    "media_player": 2,
    "leuchte": 3,
    "light": 3,
    "steckdose": 4,
    "schalter": 5,
    "switch": 5,
    "klima": 6,
    "wasserventil": 7,
    "pumpe": 8,
    "bewegungsmelder": 9,
    "raummessgeraet": 10,
    "bodenmessgeraet": 10,
    "kamera": 11,
    "alarmanlage": 12,
    "solar": 13,
    "wetter": 14,
    "kalender": 15,
    "szene": 16,
}

NO_AREA_ID = "__none__"

_CALENDAR_PLATFORMS = frozenset({
    "caldav",
    "local_calendar",
    "ical",
    "ics_calendar",
    "waste_collection_schedule",
    "garbage_collection",
})

_UTILITY_ENTITY_PATTERNS = (
    "overcharge",
    "protection",
    "kindersicherung",
    "child_lock",
    "childlock",
    "led_mode",
    "ledmode",
    "port_forward",
    "deflection",
    "guest_wifi",
)

_IGNORED_PLATFORMS = frozenset({
    "portainer",
    "fritz",
    "systemmonitor",
    "glances",
    "hassio",
    "supervisor",
    "version",
    "webuntis",
    "caldav",
    "local_calendar",
    "ical",
    "ics_calendar",
    "waste_collection_schedule",
    "garbage_collection",
    "sun",
    "hacs",
    "uptime",
    "backup",
    "analytics",
    "diagnostics",
    "speedtestdotnet",
})


def _is_utility_entity(
    hass,
    entry,
    entity_id: str,
    custom_name: str = "",
    *,
    category: str | None = None,
) -> bool:
    """Return True for disabled, config/diagnostic, ignored-platform, or plug protection utility entities."""
    eid_lower = (entity_id or "").lower()
    is_explicit_calendar = category == "kalender" or (
        category is None and eid_lower.startswith("calendar.")
    )
    if entry is not None:
        if entry.disabled_by or getattr(entry, "entity_category", None) in ("config", "diagnostic"):
            return True
        plat = str(getattr(entry, "platform", "") or "").lower()
        if plat in _IGNORED_PLATFORMS:
            if not (is_explicit_calendar and plat in _CALENDAR_PLATFORMS):
                return True
    st = hass.states.get(entity_id) if entity_id else None
    friendly = (st.attributes.get("friendly_name") if st else "") or ""
    entry_name = ((getattr(entry, "name", None) or getattr(entry, "original_name", None) or "") if entry else "")
    name_lower = f"{custom_name} {entry_name} {friendly}".lower()
    return any(p in eid_lower or p in name_lower for p in _UTILITY_ENTITY_PATTERNS)


# ═══════════════════════════════════════════════
# DEFAULT CONFIG (seeded once from the legacy Lovelace dashboard)
# ═══════════════════════════════════════════════

async def _async_default_config(hass) -> dict:
    """Build the neutral initial dashboard config without personal/local PII."""
    return {
        "greeting_entity": "",
        "ui_scale": "medium",
        "sidebar_pin_top": True,
        "light_counter": {"enabled": True, "show_zero": True},
        "badges": [],
        "warning": {},
        "announce": {},
        "trash": {
            "calendar_entities": [],
            "next_days": 2,
            "patterns": [
                {"pattern": "Bioabfall", "icon": "mdi:flower", "color": "lime", "picture": "/local/custom-icons/trash-bins/brown.png"},
                {"pattern": "Papier", "icon": "mdi:newspaper", "color": "blue", "picture": "/local/custom-icons/trash-bins/blue.png"},
                {"pattern": "Leichtverpackungen", "icon": "mdi:recycle-variant", "color": "amber", "picture": "/local/custom-icons/trash-bins/yellow.png"},
                {"pattern": "Restabfall", "icon": "mdi:trash-can-outline", "color": "grey", "picture": "/local/custom-icons/trash-bins/black.png"},
            ],
        },
        "persons": [],
        "nav": [
            {"name": "Sicherheit", "icon": "mdi:shield-home", "view": "security", "path": "companion:security"},
            {"name": "Solar", "icon": "mdi:solar-power-variant", "view": "solar", "path": "companion:solar"},
            {"name": "Rollläden", "icon": "mdi:window-shutter", "view": "blinds", "path": "companion:blinds"},
            {"name": "Mehr", "icon": "mdi:apps", "view": "more", "path": "companion:more"},
        ],
        "greetings": {
            "morning": "Guten Morgen",
            "day": "Guten Tag",
            "evening": "Guten Abend",
        },
        "color_presets": [[234, 136, 140], [136, 198, 237], [140, 231, 185], [255, 119, 0]],
        "room_order": [],
        "rooms": {},
        "tile_order": {},
        "tile_layout": {},
        "pinned_tiles": [],
        "hidden_tiles": [],
        "tile_users": {},
        "extra_tiles": [],
    }


_LEGACY_SEEDED_EXTRA_ENTITIES = {
    "media_player.wohnzimmer",
    "media_player.matilda",
    "climate.meacocool_pro_10000_klimaanlage",
    "input_boolean.disco",
    "input_boolean.pc_system",
}

_LIST_KEYS = ("badges", "nav", "persons", "color_presets", "room_order", "pinned_tiles", "hidden_tiles", "extra_tiles")
_DICT_KEYS = ("light_counter", "greetings", "warning", "announce", "trash", "rooms", "tile_order", "tile_layout", "tile_users", "views")
_SAFE_COLOR_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9_-]{0,31}|#[0-9a-fA-F]{3,8})$")
_SAFE_HTTP_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.IGNORECASE)


def _sanitize_color_token(val, fallback: str = "amber") -> str:
    if isinstance(val, str):
        s = val.strip()
        if _SAFE_COLOR_RE.match(s):
            return s
    return fallback


def _sanitize_http_url(val) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if not s:
        return ""
    if _SAFE_HTTP_URL_RE.match(s):
        parsed = urlparse(s)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return s
    return ""


def _sanitize_config(raw: dict | None) -> dict:
    """Keep only known keys with the expected container types and safe field values."""
    if not isinstance(raw, dict):
        raw = {}
    clean: dict = {}
    if isinstance(raw.get("greeting_entity"), str):
        clean["greeting_entity"] = raw["greeting_entity"].strip()
    ui_scale = raw.get("ui_scale")
    clean["ui_scale"] = ui_scale if ui_scale in ("small", "medium", "large") else "medium"
    sidebar_pin_top = raw.get("sidebar_pin_top")
    clean["sidebar_pin_top"] = sidebar_pin_top if isinstance(sidebar_pin_top, bool) else True
    for key in _LIST_KEYS:
        value = raw.get(key)
        clean[key] = value if isinstance(value, list) else []
    for key in _DICT_KEYS:
        value = raw.get(key)
        clean[key] = value if isinstance(value, dict) else {}

    # Sanitize trash pattern colors against XSS/attribute injection
    trash = clean.get("trash")
    if isinstance(trash, dict) and isinstance(trash.get("patterns"), list):
        sanitized_patterns = []
        for p in trash["patterns"]:
            if isinstance(p, dict):
                pc = dict(p)
                pc["color"] = _sanitize_color_token(pc.get("color"), fallback="amber")
                sanitized_patterns.append(pc)
        trash["patterns"] = sanitized_patterns

    # Sanitize auto webview URL strictly to http:// or https://
    views = clean.get("views")
    if isinstance(views, dict) and isinstance(views.get("auto"), dict):
        if "webview_url" in views["auto"]:
            views["auto"] = dict(views["auto"])
            views["auto"]["webview_url"] = _sanitize_http_url(views["auto"].get("webview_url"))

    return clean


async def async_get_or_create_config(hass, store) -> dict:
    """Return the stored config, seeding it on first use."""
    config = store.get_dashboard_config()
    if config is None:
        config = _sanitize_config(await _async_default_config(hass))
        await store.save_dashboard_config(config)
    else:
        # Migration: Purge legacy hardcoded default extra_tiles so only devices
        # configured in the device manager appear on the dashboard.
        changed = False
        if "sidebar_pin_top" not in config:
            config["sidebar_pin_top"] = True
            changed = True
        extras = config.get("extra_tiles", [])
        if any(isinstance(e, dict) and e.get("entity_id") in _LEGACY_SEEDED_EXTRA_ENTITIES for e in extras):
            config["extra_tiles"] = [
                e for e in extras
                if isinstance(e, dict) and e.get("entity_id") not in _LEGACY_SEEDED_EXTRA_ENTITIES
            ]
            changed = True

        # Migration: Ensure default trash bin picture URLs are populated
        _DEFAULT_TRASH_PICS = {
            "bioabfall": "/local/custom-icons/trash-bins/brown.png",
            "papier": "/local/custom-icons/trash-bins/blue.png",
            "leichtverpackungen": "/local/custom-icons/trash-bins/yellow.png",
            "restabfall": "/local/custom-icons/trash-bins/black.png",
        }
        trash = config.get("trash", {})
        if isinstance(trash, dict):
            for p in trash.get("patterns", []):
                if isinstance(p, dict) and not p.get("picture"):
                    pat_key = str(p.get("pattern", "")).strip().lower()
                    if pat_key in _DEFAULT_TRASH_PICS:
                        p["picture"] = _DEFAULT_TRASH_PICS[pat_key]
                        changed = True

        if changed:
            await store.save_dashboard_config(config)
    return config


# ═══════════════════════════════════════════════
# LAYOUT RESOLVER (self-healing)
# ═══════════════════════════════════════════════

def _device_class(entry) -> str | None:
    return entry.device_class or entry.original_device_class


def _build_uid_index(ent_reg) -> dict:
    return {(e.domain, e.unique_id): e for e in ent_reg.entities.values() if e.unique_id}


def _resolve_entry(ent_reg, by_uid, entity_id, unique_id=None, original_id=None):
    """Find the *current* registry entry: unique_id first, then ids."""
    for candidate in (entity_id, original_id):
        if not candidate:
            continue
        domain = candidate.split(".")[0]
        if unique_id and (domain, unique_id) in by_uid:
            return by_uid[(domain, unique_id)]
    for candidate in (entity_id, original_id):
        if candidate:
            entry = ent_reg.async_get(candidate)
            if entry is not None:
                return entry
    return None


def _clean_icon(icon):
    return icon if isinstance(icon, str) and ":" in icon else None


def _allowed(users, user_id) -> bool:
    return not users or user_id in users


def build_layout(hass, store, config: dict, user_id: str | None, edit: bool = False) -> dict:
    """Resolve the whole room/tile layout against the live registries."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    by_uid = _build_uid_index(ent_reg)
    categories = store.get_categories()

    areas = {a.id: a for a in area_reg.async_list_areas()}
    rooms_cfg = config.get("rooms", {})
    hidden_tiles = set(config.get("hidden_tiles", []))
    tile_users = config.get("tile_users", {})

    def valid_area(aid: str | None) -> str | None:
        return aid if (aid and aid in areas) else None

    tiles_by_area: dict[str, list[dict]] = {}
    configured_sensors: dict[str, dict[str, list[str]]] = {}
    seen_entities: set[str] = set()
    configured_device_ids: set[str] = set()
    configured_entity_ids: set[str] = set()
    entity_to_device: dict[str, str] = {}
    configured_smoke_entries: list[dict] = []
    seen_smoke_ids: set[str] = set()
    configured_camera_entries: list[dict] = []
    seen_camera_ids: set[str] = set()
    configured_alarm_entries: list[dict] = []
    seen_alarm_ids: set[str] = set()
    configured_cover_entries: list[dict] = []
    seen_cover_ids: set[str] = set()
    configured_light_entries: list[dict] = []
    seen_light_ids: set[str] = set()
    configured_weather_entries: list[dict] = []
    seen_weather_ids: set[str] = set()
    configured_calendar_entries: list[dict] = []
    seen_calendar_ids: set[str] = set()
    configured_scene_entries: list[dict] = []
    seen_scene_ids: set[str] = set()
    configured_media_entries: list[dict] = []
    seen_media_ids: set[str] = set()

    def _area_meta(aid: str | None) -> tuple[str, str, str]:
        va = valid_area(aid) or NO_AREA_ID
        rcfg = rooms_cfg.get(va, {}) if isinstance(rooms_cfg.get(va, {}), dict) else {}
        area = areas.get(va)
        a_name = area.name if area else "Nicht zugeordnet"
        a_icon = _clean_icon(rcfg.get("icon")) or (area.icon if area and area.icon else "mdi:home-outline")
        return va, a_name, a_icon

    def _is_view_allowed(vid: str) -> bool:
        views = config.get("views")
        if not isinstance(views, dict):
            return True
        vcfg = views.get(vid)
        if not isinstance(vcfg, dict):
            return True
        if vcfg.get("enabled") is False:
            return False
        v_users = vcfg.get("users") or vcfg.get("visible_users") or []
        return _allowed(v_users, user_id)

    def _room_visible(aid: str | None) -> bool:
        va = valid_area(aid) or NO_AREA_ID
        rcfg = rooms_cfg.get(va, {}) if isinstance(rooms_cfg.get(va, {}), dict) else {}
        return _allowed(rcfg.get("visible_users", []), user_id)

    def _tile_visible(tile_key: str | None, aid: str | None) -> bool:
        if edit:
            return True
        if not _room_visible(aid):
            return False
        if tile_key:
            if tile_key in hidden_tiles:
                return False
            if not _allowed(tile_users.get(tile_key, []), user_id):
                return False
        return True

    def _record_configured_entity(entity_id: str, device_id: str | None, category: str | None, name: str, area_id: str | None, tile_key: str | None = None):
        if not entity_id:
            return
        if not edit and not _tile_visible(tile_key, area_id):
            return
        configured_entity_ids.add(entity_id)
        if device_id:
            configured_device_ids.add(device_id)
            entity_to_device.setdefault(entity_id, device_id)
        va, a_name, a_icon = _area_meta(area_id)
        if category == "rauchmelder" and entity_id not in seen_smoke_ids:
            seen_smoke_ids.add(entity_id)
            configured_smoke_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
                "area_icon": a_icon,
            })
        elif (category == "kamera" or entity_id.startswith("camera.")) and entity_id not in seen_camera_ids:
            seen_camera_ids.add(entity_id)
            configured_camera_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })
        elif (category == "alarmanlage" or entity_id.startswith("alarm_control_panel.")) and entity_id not in seen_alarm_ids:
            seen_alarm_ids.add(entity_id)
            configured_alarm_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })
        elif (category in ("jalousie", "cover") or entity_id.startswith("cover.")) and entity_id not in seen_cover_ids:
            seen_cover_ids.add(entity_id)
            configured_cover_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
                "area_icon": a_icon,
            })
        elif category in ("leuchte", "light") and entity_id not in seen_light_ids:
            seen_light_ids.add(entity_id)
            configured_light_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })
        elif (category == "wetter" or entity_id.startswith("weather.")) and entity_id not in seen_weather_ids:
            seen_weather_ids.add(entity_id)
            configured_weather_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })
        elif (category == "kalender" or entity_id.startswith("calendar.")) and entity_id not in seen_calendar_ids:
            seen_calendar_ids.add(entity_id)
            configured_calendar_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })
        elif (category == "szene" or entity_id.startswith(("scene.", "script."))) and entity_id not in seen_scene_ids:
            seen_scene_ids.add(entity_id)
            configured_scene_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })
        elif (category in ("medien", "fernseher") or entity_id.startswith("media_player.")) and entity_id not in seen_media_ids:
            seen_media_ids.add(entity_id)
            configured_media_entries.append({
                "entity_id": entity_id,
                "device_id": device_id,
                "name": name or entity_id,
                "area_id": va,
                "area_name": a_name,
            })

    def add_tile(area_id, tile):
        eid = tile.get("entity_id")
        if eid and eid in hidden_ent_ids:
            return
        if tile.get("device_id") in hidden_dev_ids:
            return
        if eid:
            if eid in seen_entities:
                return
            seen_entities.add(eid)
        tile["hidden"] = tile["key"] in hidden_tiles
        tile["users"] = tile_users.get(tile["key"], [])
        if not edit:
            if tile["hidden"] or not _allowed(tile["users"], user_id):
                return
        tiles_by_area.setdefault(valid_area(area_id) or NO_AREA_ID, []).append(tile)

    def make_tile(
        key, entry, entity_id, name, category, icon, device,
        power=None, energy=None, force_own_row=False, area_override=None, sub_sensors=None, hybrid_id=None,
        power_lock=None,
    ):
        cat = categories.get(category, {}) if category else {}
        area_id = valid_area(area_override) or valid_area(
            (entry.area_id if entry else None) or (device.area_id if device else None)
        )
        tile_obj = {
            "key": key,
            "device_id": device.id if device else (key.split(":")[0] if ":" in key else None),
            "entity_id": effective_id(ent_reg, entity_id, category, DOMAIN, categories),
            "name": name or "",
            "icon": _clean_icon(icon),
            "category": category,
            "color": cat.get("color"),
            "power": power,
            "energy": energy,
            "force_own_row": bool(force_own_row),
        }
        if hybrid_id:
            tile_obj["hybrid_id"] = hybrid_id
        if sub_sensors:
            tile_obj["sub_sensors"] = sub_sensors
        if power_lock:
            tile_obj["power_lock"] = power_lock
        return area_id, tile_obj

    def resolve_aux(entity_id):
        """Power/energy helper sensors: keep only ones that still exist."""
        if entity_id and (ent_reg.async_get(entity_id) or hass.states.get(entity_id)):
            return entity_id
        return None

    _raw_hidden = (
        store.get_hidden_hybrid_ids() if hasattr(store, "get_hidden_hybrid_ids") else (set(), set())
    )
    hidden_dev_ids, hidden_ent_ids = (
        _raw_hidden if isinstance(_raw_hidden, tuple) and len(_raw_hidden) == 2 else (set(), set())
    )

    # ── Devices configured in the Companion device manager ──
    for device_id, cfg in store.get_devices().items():
        if device_id in hidden_dev_ids:
            continue
        is_virtual = str(device_id).startswith("entity:")
        device = None if is_virtual else dev_reg.async_get(device_id)
        if not is_virtual and device is None:
            continue  # device was deleted in HA
        ents = cfg.get("entities") or {}
        subs = ents.get("sub_entities") or {}
        category = cfg.get("category")
        options = cfg.get("options") or {}
        device_name = cfg.get("custom_name") or (device.name_by_user if device else None) or (device.name if device else None) or ""
        default_placement = "tile" if category in ("bodenmessgeraet", "rauchmelder") else "room"
        sensor_placement = options.get("sensor_placement", default_placement)
        if sensor_placement not in ("tile", "room"):
            sensor_placement = default_placement
        emitted_primary_tile = False
        configured_device_ids.add(device_id)
        dev_area = valid_area(cfg.get("area_id")) or valid_area(device.area_id if device else None)

        if isinstance(subs, dict) and subs:
            valid_subs = []
            for sub_key, sub in subs.items():
                if not isinstance(sub, dict) or not sub.get("enabled", True):
                    continue
                entry = _resolve_entry(ent_reg, by_uid, sub_key, sub.get("unique_id"), sub.get("original_id"))
                if entry is not None:
                    entity_id = entry.entity_id
                elif hass.states.get(sub_key):
                    entity_id = sub_key
                else:
                    continue
                if _is_utility_entity(hass, entry, entity_id, sub.get("custom_name") or sub.get("name") or ""):
                    continue
                valid_subs.append((sub_key, sub, entry, entity_id))

            child_pairs = []
            for sub_key, sub, entry, entity_id in valid_subs:
                uid = sub.get("unique_id") or entity_id
                name = sub.get("custom_name") or sub.get("name") or device_name
                if len(valid_subs) == 1 and not sub.get("custom_name"):
                    name = device_name or name
                sub_force = bool(sub.get("force_own_row", options.get("force_own_row", False)))
                sub_cat = sub.get("category") or category
                sub_power_eid = resolve_aux(sub.get("power"))
                sub_lock_enabled = sub.get("power_lock_enabled") if "power_lock_enabled" in sub else options.get("power_lock_enabled")
                sub_lock_watts = sub.get("power_lock_watts") if sub.get("power_lock_watts") is not None else options.get("power_lock_watts")
                sub_power_lock = None
                if sub_cat in ("steckdose", "schalter") and sub_power_eid and sub_lock_enabled:
                    try:
                        w_val = float(sub_lock_watts)
                        if w_val > 0:
                            sub_power_lock = {"enabled": True, "watts": w_val, "power_entity_id": sub_power_eid}
                    except (TypeError, ValueError):
                        pass
                area_id, tile = make_tile(
                    f"{device_id}:{uid}", entry, entity_id, name, sub_cat,
                    sub.get("icon") or cfg.get("icon"), device,
                    sub_power_eid, resolve_aux(sub.get("energy")),
                    force_own_row=sub_force,
                    area_override=sub.get("area_id"),
                    hybrid_id=cfg.get("hybrid_id"),
                    power_lock=sub_power_lock,
                )
                child_pairs.append((area_id, tile))

            if options.get("display_mode") == "bundled" and len(child_pairs) >= 2:
                bundled_area = valid_area(device.area_id if device else None) or child_pairs[0][0]
                bundled_cat = category or (child_pairs[0][1].get("category")) or "schalter"
                cat_info = categories.get(bundled_cat, {})
                bundled_key = f"bundled:{device_id}"
                for _, ch_tile in child_pairs:
                    seen_entities.add(ch_tile["entity_id"])
                    _record_configured_entity(
                        ch_tile.get("entity_id"), device_id, ch_tile.get("category") or category,
                        ch_tile.get("name"), bundled_area, tile_key=bundled_key,
                    )
                bundled_tile = {
                    "key": bundled_key,
                    "device_id": device_id,
                    "is_group": True,
                    "name": device_name or child_pairs[0][1].get("name") or "Gerät",
                    "category": bundled_cat,
                    "icon": _clean_icon(cfg.get("icon")) or cat_info.get("icon"),
                    "color": cat_info.get("color"),
                    "entity_ids": [ct["entity_id"] for _, ct in child_pairs],
                    "children": [ct for _, ct in child_pairs],
                    "force_own_row": True,
                }
                if cfg.get("hybrid_id"):
                    bundled_tile["hybrid_id"] = cfg.get("hybrid_id")
                add_tile(bundled_area, bundled_tile)
                emitted_primary_tile = True
            else:
                for area_id, tile in child_pairs:
                    add_tile(area_id, tile)
                    _record_configured_entity(
                        tile.get("entity_id"), device_id, tile.get("category") or category,
                        tile.get("name"), area_id, tile_key=tile.get("key"),
                    )
                    emitted_primary_tile = True
        elif ents.get("primary") or is_virtual:
            primary = ents.get("primary") or (str(device_id)[len("entity:"):] if is_virtual else None)
            entry = _resolve_entry(ent_reg, by_uid, primary, ents.get("primary_unique_id"))
            if entry is not None and not entry.disabled_by:
                entity_id = entry.entity_id
            elif hass.states.get(primary):
                entity_id = primary
            else:
                entity_id = None
            if entity_id and _is_utility_entity(hass, entry, entity_id, device_name, category=category):
                entity_id = None
                fallback_entry = next(
                    (
                        e for e in ent_reg.entities.values()
                        if getattr(e, "device_id", None) == device_id
                        and (getattr(e, "domain", None) or e.entity_id.split(".", 1)[0]) in ("switch", "light", "cover", "valve", "climate", "media_player", "fan", "camera", "alarm_control_panel", "weather", "calendar", "scene", "script")
                        and not getattr(e, "disabled_by", None)
                        and not _is_utility_entity(hass, e, e.entity_id, device_name, category=category)
                    ),
                    None,
                )
                if fallback_entry is not None:
                    entry = fallback_entry
                    entity_id = fallback_entry.entity_id
            if entity_id:
                p_area = valid_area((entry.area_id if entry else None) or dev_area)
                uid = ents.get("primary_unique_id") or entity_id
                primary_tile_key = f"{device_id}:{uid}"
                skip_tile = (
                    category in ("wetter", "kalender", "szene")
                    or (category in ("bodenmessgeraet", "rauchmelder", "raummessgeraet", "bewegungsmelder") and sensor_placement == "room")
                )
                _record_configured_entity(
                    effective_id(ent_reg, entity_id, category, DOMAIN, categories), device_id, category,
                    device_name or (entry.name or entry.original_name if entry else entity_id),
                    p_area,
                    tile_key=None if skip_tile else primary_tile_key,
                )
                if category == "rauchmelder" and sensor_placement == "room":
                    if edit or _room_visible(p_area):
                        s_bucket = configured_sensors.setdefault(p_area or NO_AREA_ID, {}).setdefault("smoke", [])
                        if entity_id not in s_bucket:
                            s_bucket.append(entity_id)
                if not skip_tile:
                    dev_force = bool(options.get("force_own_row", False))
                    sub_sensors = []
                    if category in ("bodenmessgeraet", "raummessgeraet"):
                        room_sensors_map = ents.get("room_sensors") or {}
                        if isinstance(room_sensors_map, dict):
                            for s_key, s_cfg in room_sensors_map.items():
                                if not isinstance(s_cfg, dict) or not s_cfg.get("enabled", True):
                                    continue
                                s_plac = s_cfg.get("placement") if s_cfg.get("placement") in ("tile", "room") else sensor_placement
                                if s_plac != "tile":
                                    continue
                                s_entry = _resolve_entry(ent_reg, by_uid, s_key, s_cfg.get("unique_id"), s_cfg.get("original_id"))
                                s_eid = s_entry.entity_id if (s_entry and not s_entry.disabled_by) else (s_key if s_entry is None and hass.states.get(s_key) else None)
                                if s_eid:
                                    sub_sensors.append({"entity_id": s_eid, "type": s_cfg.get("type") or "other"})
                    single_power_eid = resolve_aux(ents.get("power"))
                    single_power_lock = None
                    if category in ("steckdose", "schalter") and single_power_eid and options.get("power_lock_enabled"):
                        try:
                            w_val = float(options.get("power_lock_watts"))
                            if w_val > 0:
                                single_power_lock = {"enabled": True, "watts": w_val, "power_entity_id": single_power_eid}
                        except (TypeError, ValueError):
                            pass
                    area_id, tile = make_tile(
                        primary_tile_key, entry, entity_id, device_name or (entry.name or entry.original_name if entry else ""),
                        category, cfg.get("icon"), device,
                        single_power_eid, resolve_aux(ents.get("energy")),
                        force_own_row=dev_force,
                        sub_sensors=sub_sensors or None,
                        area_override=p_area,
                        hybrid_id=cfg.get("hybrid_id"),
                        power_lock=single_power_lock,
                    )
                    tile["device_id"] = device_id
                    add_tile(area_id, tile)
                    emitted_primary_tile = True

        # Explicitly configured room sensors on this device
        room_sensors = ents.get("room_sensors") or {}
        if isinstance(room_sensors, dict) and room_sensors:
            resolved_sensors = []
            for s_key, s_cfg in room_sensors.items():
                if not isinstance(s_cfg, dict) or not s_cfg.get("enabled", True):
                    continue
                s_type = s_cfg.get("type")
                if not s_type:
                    continue
                s_entry = _resolve_entry(
                    ent_reg, by_uid, s_key, s_cfg.get("unique_id"), s_cfg.get("original_id")
                )
                if s_entry is not None:
                    if s_entry.disabled_by or getattr(s_entry, "entity_category", None) in ("config", "diagnostic"):
                        continue
                    s_eid = s_entry.entity_id
                elif hass.states.get(s_key):
                    s_eid = s_key
                else:
                    continue
                s_plac = s_cfg.get("placement") if s_cfg.get("placement") in ("tile", "room") else sensor_placement
                resolved_sensors.append((s_eid, s_type, s_entry, s_plac))

            tile_sensors = [item for item in resolved_sensors if item[3] == "tile"]
            bar_sensors = [item for item in resolved_sensors if item[3] == "room"]

            if tile_sensors:
                if category in ("bodenmessgeraet", "raummessgeraet") and not emitted_primary_tile:
                    pref_type = "moisture" if category == "bodenmessgeraet" else "temperature"
                    pref_entry = next(((eid, tp, ent, pl) for eid, tp, ent, pl in tile_sensors if tp == pref_type), tile_sensors[0])
                    p_eid, _, p_ent, _ = pref_entry
                    dev_force = bool(options.get("force_own_row", False))
                    area_id, tile = make_tile(
                        f"{device_id}:{p_eid}", p_ent, p_eid, device_name or ("Bodenmessgerät" if category == "bodenmessgeraet" else "Raummessgerät"),
                        category, cfg.get("icon"), device,
                        force_own_row=dev_force,
                        sub_sensors=[{"entity_id": eid, "type": tp} for eid, tp, _, _ in tile_sensors],
                    )
                    tile["device_id"] = device_id
                    add_tile(area_id, tile)
                    emitted_primary_tile = True
                elif not emitted_primary_tile:
                    for s_eid, s_type, s_entry, _ in tile_sensors:
                        if s_type == "smoke" and category == "rauchmelder":
                            continue
                        s_cat = "rauchmelder" if s_type == "smoke" else ("bewegungsmelder" if s_type == "motion" else "raummessgeraet")
                        s_name = (
                            (s_entry.name or s_entry.original_name if s_entry else None)
                            or device_name
                            or s_eid
                        )
                        if device_name and s_name != device_name and not s_name.lower().startswith(device_name.lower()):
                            s_name = f"{device_name} ({s_name})"
                        s_uid = (s_entry.unique_id if s_entry and s_entry.unique_id else s_eid)
                        dev_force = bool(options.get("force_own_row", False))
                        area_id, tile = make_tile(
                            f"{device_id}:{s_uid}", s_entry, s_eid, s_name,
                            s_cat if category not in ("bodenmessgeraet", "rauchmelder", "raummessgeraet", "bewegungsmelder") else category,
                            cfg.get("icon"), device,
                            force_own_row=dev_force,
                            area_override=valid_area((s_entry.area_id if s_entry else None) or dev_area),
                        )
                        tile["device_id"] = device_id
                        add_tile(area_id, tile)
                        if s_type == "smoke":
                            _record_configured_entity(s_eid, device_id, "rauchmelder", s_name, area_id, tile_key=tile.get("key"))

            for s_eid, s_type, s_entry, _ in bar_sensors:
                if s_type not in ("temperature", "humidity", "motion", "moisture", "smoke"):
                    continue
                s_area = valid_area((s_entry.area_id if s_entry else None) or dev_area) or NO_AREA_ID
                if not edit and not _room_visible(s_area):
                    continue
                bucket = configured_sensors.setdefault(s_area, {}).setdefault(s_type, [])
                if s_eid not in bucket:
                    bucket.append(s_eid)
                if s_type == "smoke":
                    _record_configured_entity(s_eid, device_id, "rauchmelder", device_name or s_eid, s_area)
                else:
                    configured_entity_ids.add(s_eid)
                    entity_to_device.setdefault(s_eid, device_id)

    # Also include bundled multi-channel entities in configured inventory
    # (covered cleanly below as well; record extra_tiles & security config settings)
    for extra in config.get("extra_tiles", []):
        if not isinstance(extra, dict) or not extra.get("entity_id"):
            continue
        entry = _resolve_entry(ent_reg, by_uid, extra["entity_id"], extra.get("unique_id"))
        entity_id = entry.entity_id if entry else extra["entity_id"]
        if entry is None and hass.states.get(entity_id) is None:
            continue
        if _is_utility_entity(hass, entry, entity_id, extra.get("name") or ""):
            continue
        device = dev_reg.async_get(entry.device_id) if entry and entry.device_id else None
        area_id, tile = make_tile(
            f"extra:{(entry.unique_id if entry and entry.unique_id else entity_id)}",
            entry, entity_id, extra.get("name"), None, extra.get("icon"), device,
        )
        eff_area = valid_area(extra.get("area_id")) or area_id
        add_tile(eff_area, tile)
        _record_configured_entity(
            entity_id, entry.device_id if entry else None, None,
            extra.get("name") or entity_id, eff_area, tile_key=tile.get("key"),
        )

    sec_cfg = (config.get("views") or {}).get("security") or {}
    if isinstance(sec_cfg, dict) and (edit or _is_view_allowed("security")):
        alarm_eid = sec_cfg.get("alarm_entity")
        if isinstance(alarm_eid, str) and alarm_eid:
            a_entry = ent_reg.async_get(alarm_eid)
            a_area = a_entry.area_id if a_entry else None
            _record_configured_entity(alarm_eid, a_entry.device_id if a_entry else None, "alarmanlage", (a_entry.name or a_entry.original_name) if a_entry else alarm_eid, a_area)
        cam_eids = sec_cfg.get("camera_entities")
        if isinstance(cam_eids, list):
            for c_eid in cam_eids:
                if isinstance(c_eid, str) and c_eid:
                    c_entry = ent_reg.async_get(c_eid)
                    c_area = c_entry.area_id if c_entry else None
                    _record_configured_entity(c_eid, c_entry.device_id if c_entry else None, "kamera", (c_entry.name or c_entry.original_name) if c_entry else c_eid, c_area)

    # Only configured devices and extra_tiles are included on the dashboard

    # ── Hierarchical Groups (Multi-device / Nested Groups) ──
    groups = store.get_groups()
    if groups:
        tile_by_dev: dict[str, list[dict]] = {}
        tile_by_ent: dict[str, dict] = {}
        for a_id, t_list in list(tiles_by_area.items()):
            for t in t_list:
                if t.get("device_id"):
                    tile_by_dev.setdefault(t["device_id"], []).append(t)
                if t.get("entity_id"):
                    tile_by_ent[t["entity_id"]] = t

        subgroup_ids = set()
        for g in groups.values():
            for child_ref in g.get("children", []):
                if child_ref in groups:
                    subgroup_ids.add(child_ref)

        def resolve_group(gid, visited=None):
            if visited is None:
                visited = set()
            if gid in visited or gid not in groups:
                return None
            visited.add(gid)
            g = groups[gid]
            g_cat = g.get("category") or "leuchte"
            cat_info = categories.get(g_cat, {})

            child_specs = []
            descendant_eids = []

            for ref in g.get("children", []):
                if ref in groups:
                    sub_spec = resolve_group(ref, visited.copy())
                    if sub_spec:
                        child_specs.append(sub_spec)
                        descendant_eids.extend(sub_spec.get("entity_ids", []))
                elif ref in tile_by_dev:
                    for t in tile_by_dev[ref]:
                        child_specs.append(t)
                        if t.get("entity_id"):
                            descendant_eids.append(t["entity_id"])
                elif ref in tile_by_ent:
                    t = tile_by_ent[ref]
                    child_specs.append(t)
                    if t.get("entity_id"):
                        descendant_eids.append(t["entity_id"])
                elif ref.startswith("d:"):
                    parts = ref.split(":", 2)
                    if len(parts) >= 3 and hass.states.get(parts[2]):
                        eid = parts[2]
                        e_entry = ent_reg.async_get(eid)
                        if _is_utility_entity(hass, e_entry, eid):
                            continue
                        st = hass.states.get(eid)
                        eid = effective_id(ent_reg, eid, g_cat, DOMAIN, categories)
                        descendant_eids.append(eid)
                        raw_fn = st.attributes.get("friendly_name") or eid
                        g_area_obj = areas.get(g.get("area_id")) if g.get("area_id") else None
                        if g_area_obj and raw_fn.lower().startswith(f"{g_area_obj.name.lower()} ") and len(raw_fn) > len(g_area_obj.name) + 1:
                            raw_fn = raw_fn[len(g_area_obj.name) + 1:].strip()
                        child_specs.append({
                            "key": ref,
                            "entity_id": eid,
                            "device_id": parts[1],
                            "name": raw_fn,
                            "category": g_cat,
                            "icon": g.get("icon") or cat_info.get("icon"),
                            "area_id": g.get("area_id"),
                        })
                elif hass.states.get(ref):
                    e_entry = ent_reg.async_get(ref)
                    if _is_utility_entity(hass, e_entry, ref):
                        continue
                    group_entity = effective_id(ent_reg, ref, g_cat, DOMAIN, categories)
                    descendant_eids.append(group_entity)
                    raw_fn = hass.states.get(ref).attributes.get("friendly_name") or ref
                    g_area_obj = areas.get(g.get("area_id")) if g.get("area_id") else None
                    if g_area_obj and raw_fn.lower().startswith(f"{g_area_obj.name.lower()} ") and len(raw_fn) > len(g_area_obj.name) + 1:
                        raw_fn = raw_fn[len(g_area_obj.name) + 1:].strip()
                    child_specs.append({
                        "key": f"e:{ref}",
                        "entity_id": group_entity,
                        "name": raw_fn,
                        "category": g_cat,
                        "icon": g.get("icon") or cat_info.get("icon"),
                    })
                elif dev_reg.async_get(ref):
                    dev = dev_reg.async_get(ref)
                    dev_name = dev.name_by_user or dev.name or "Gerät"
                    dev_ents = [
                        e for e in ent_reg.entities.values()
                        if e.device_id == ref
                        and not _is_utility_entity(hass, e, e.entity_id, dev_name)
                        and e.domain in ("light", "switch", "cover", "valve", "media_player")
                    ]
                    if dev_ents:
                        # Prioritize lights if group category is leuchte/light
                        matching_ents = [e for e in dev_ents if (e.domain == "light" if g_cat in ("leuchte", "light") else e.domain in ("switch", "light"))]
                        ents_to_use = matching_ents or dev_ents
                        for e_item in ents_to_use:
                            group_entity = effective_id(ent_reg, e_item.entity_id, g_cat, DOMAIN, categories)
                            descendant_eids.append(group_entity)
                            ent_st = hass.states.get(e_item.entity_id)
                            item_name = (
                                (ent_st.attributes.get("friendly_name") if ent_st else None)
                                or e_item.name
                                or e_item.original_name
                                or dev_name
                            )
                            child_specs.append({
                                "key": f"d:{ref}:{e_item.entity_id}",
                                "device_id": ref,
                                "entity_id": group_entity,
                                "name": item_name,
                                "category": g_cat,
                                "icon": g.get("icon") or cat_info.get("icon"),
                                "area_id": valid_area(dev.area_id) or valid_area(g.get("area_id")),
                            })

            unique_eids = list(dict.fromkeys(descendant_eids))
            area_id = valid_area(g.get("area_id"))
            if not area_id and child_specs:
                first = child_specs[0]
                area_id = valid_area(first.get("area_id"))

            group_entry = (
                by_uid.get(("light", f"smarthome_companion_group_light_{gid}"))
                or by_uid.get(("cover", f"smarthome_companion_group_cover_{gid}"))
                or by_uid.get(("switch", f"smarthome_companion_group_switch_{gid}"))
            )
            group_eid = group_entry.entity_id if group_entry else None
            if not group_eid:
                safe_gid = re.sub(r"[^a-zA-Z0-9_]", "_", str(gid)).lower()
                if hass.states.get(f"group.{safe_gid}") is not None:
                    group_eid = f"group.{safe_gid}"
            grp_power_entry = by_uid.get(("sensor", f"smarthome_companion_group_sensor_{gid}_power"))
            grp_energy_entry = by_uid.get(("sensor", f"smarthome_companion_group_sensor_{gid}_energy"))
            return {
                "key": f"group:{gid}",
                "is_group": True,
                "group_id": gid,
                "entity_id": group_eid,
                "name": g.get("name") or "Gruppe",
                "category": g_cat,
                "icon": g.get("icon") or "mdi:lightbulb-group",
                "color": cat_info.get("color"),
                "area_id": area_id,
                "power": grp_power_entry.entity_id if grp_power_entry else None,
                "energy": grp_energy_entry.entity_id if grp_energy_entry else None,
                "entity_ids": unique_eids,
                "children": child_specs,
            }

        claimed_tile_keys = set()
        root_group_tiles: list[dict] = []

        for gid in groups:
            if gid not in subgroup_ids:
                spec = resolve_group(gid)
                if spec and spec["entity_ids"]:
                    root_group_tiles.append(spec)
                    def mark_claimed(s):
                        for c in s.get("children", []):
                            if c.get("is_group"):
                                mark_claimed(c)
                            elif c.get("key"):
                                claimed_tile_keys.add(c["key"])
                    mark_claimed(spec)

        for a_id in list(tiles_by_area):
            tiles_by_area[a_id] = [t for t in tiles_by_area[a_id] if t["key"] not in claimed_tile_keys]

        for g_tile in root_group_tiles:
            target_area = g_tile.get("area_id") or NO_AREA_ID
            tiles_by_area.setdefault(target_area, []).append(g_tile)

    # ── Assemble rooms (only configured devices/sensors appear) ──
    order = [a for a in config.get("room_order", []) if isinstance(a, str)]
    all_ids = set(tiles_by_area) | set(configured_sensors)
    if edit:
        all_ids |= set(areas.keys())
    ordered = [a for a in order if a in all_ids]
    rest = sorted(
        (a for a in all_ids if a not in order and a != NO_AREA_ID),
        key=lambda a: (areas[a].name.lower() if a in areas else a),
    )
    ordered += rest
    if NO_AREA_ID in all_ids and NO_AREA_ID not in ordered:
        ordered.append(NO_AREA_ID)

    pinned_set = set(str(k) for k in (config.get("pinned_tiles") or []) if k)
    configured_devices = store.get_devices()
    rooms = []
    for area_id in ordered:
        rcfg = rooms_cfg.get(area_id, {}) if isinstance(rooms_cfg.get(area_id, {}), dict) else {}
        visible_users = rcfg.get("visible_users", [])
        if not edit and not _allowed(visible_users, user_id):
            continue
        tiles = list(tiles_by_area.get(area_id, []))
        all_room_sensors = configured_sensors.get(area_id, {})
        if (not edit or area_id == NO_AREA_ID) and not tiles and not all_room_sensors:
            continue
        room_layout = config.get("tile_layout", {}).get(area_id, {})
        if not isinstance(room_layout, dict):
            room_layout = {}
        for t in tiles:
            dev_id = t.get("device_id")
            gid = t.get("group_id")
            dev_pinned = bool((configured_devices.get(dev_id, {}).get("options") or {}).get("pinned")) if dev_id else False
            grp_cfg = groups.get(gid, {}) if gid else {}
            grp_pinned = bool(grp_cfg.get("pinned") or (grp_cfg.get("options") or {}).get("pinned")) if gid else False
            t["pinned"] = bool(
                t["key"] in pinned_set
                or (dev_id and f"dev:{dev_id}" in pinned_set)
                or (gid and (f"g:{gid}" in pinned_set or f"group:{gid}" in pinned_set))
                or dev_pinned
                or grp_pinned
            )
            layout_mode = room_layout.get(t["key"])
            t["layout_mode"] = layout_mode if layout_mode in ("compact", "wide") else None
        custom_order = config.get("tile_order", {}).get(area_id, [])
        pos = {k: i for i, k in enumerate(custom_order)}
        if custom_order:
            tiles_snapshot = list(tiles)

            def _tile_sort_pos(t):
                if t["key"] in pos:
                    return float(pos[t["key"]])
                if t.get("pinned"):
                    w = _CATEGORY_WEIGHT.get(t["category"], 50)
                    candidates = [
                        float(pos[o["key"]])
                        for o in tiles_snapshot
                        if o["key"] in pos and (
                            _CATEGORY_WEIGHT.get(o["category"], 50) > w
                            or (_CATEGORY_WEIGHT.get(o["category"], 50) == w and not o.get("pinned"))
                        )
                    ]
                    if candidates:
                        return min(candidates) - 0.5
                    # If all items in pos belong to lighter/same-pinned categories, place after them but before unpinned 10_000
                    return float(len(pos)) - 0.5 if pos else -0.5
                return 10_000.0

            tiles.sort(key=lambda t: (
                _tile_sort_pos(t),
                _CATEGORY_WEIGHT.get(t["category"], 50),
                0 if t.get("pinned") else 1,
                t["name"].lower(),
            ))
        else:
            # Strict category hierarchy, with pinned devices/groups at top of their own category.
            tiles.sort(key=lambda t: (
                _CATEGORY_WEIGHT.get(t["category"], 50),
                0 if t.get("pinned") else 1,
                t["name"].lower(),
            ))
        mode = rcfg.get("expanded", "collapsed")
        user_expanded = rcfg.get("user_expanded", {})
        if not isinstance(user_expanded, dict):
            user_expanded = {}
        expanded_users = rcfg.get("expanded_users", [])
        if not isinstance(expanded_users, list):
            expanded_users = []
        if mode == "always":
            expanded = True
        elif user_id in user_expanded and user_expanded[user_id] in ("expanded", "collapsed"):
            expanded = user_expanded[user_id] == "expanded"
        elif user_id in expanded_users:
            expanded = True
        else:
            expanded = mode == "expanded"
        area = areas.get(area_id)
        sensor_prefs = rcfg.get("sensor_prefs", {}) if isinstance(rcfg.get("sensor_prefs"), dict) else {}
        effective_sensors: dict[str, list[str]] = {}
        sensor_meta: dict[str, dict[str, Any]] = {}
        for s_type, eids in all_room_sensors.items():
            pref = sensor_prefs.get(s_type)
            if isinstance(pref, dict) and isinstance(pref.get("entities"), list):
                valid_sel = [e for e in pref["entities"] if e in eids]
                if valid_sel:
                    effective_sensors[s_type] = [valid_sel[0]] if pref.get("mode") == "single" else valid_sel
                else:
                    effective_sensors[s_type] = list(eids)
            else:
                effective_sensors[s_type] = list(eids)
            for s_eid in effective_sensors[s_type]:
                if s_eid in sensor_meta:
                    continue
                st = hass.states.get(s_eid)
                s_ent = ent_reg.async_get(s_eid)
                raw_st = str(st.state).strip() if st is not None else ""
                is_unavail = (st is None) or (raw_st.lower() in ("unavailable", "unknown", ""))
                st_attrs = st.attributes if st is not None else {}
                dc = str(
                    st_attrs.get("device_class")
                    or getattr(s_ent, "device_class", None)
                    or getattr(s_ent, "original_device_class", None)
                    or ""
                ).lower()
                uom = str(st_attrs.get("unit_of_measurement") or getattr(s_ent, "unit_of_measurement", None) or "")
                dom = s_eid.split(".", 1)[0]
                is_num = (dom == "sensor") and bool(
                    uom or dc in ("temperature", "humidity", "moisture", "battery", "illuminance", "pressure", "power", "energy", "voltage", "current", "co2", "pm25", "pm10", "voc")
                )
                sensor_meta[s_eid] = {
                    "available": not is_unavail,
                    "is_numeric": is_num,
                    "device_class": dc,
                    "unit": uom,
                }

        room_entry = {
            "area_id": area_id,
            "name": area.name if area else "Nicht zugeordnet",
            "icon": _clean_icon(rcfg.get("icon")) or (area.icon if area and area.icon else "mdi:home-outline"),
            "tiles": tiles,
            "has_custom_order": bool(custom_order),
            "expanded": expanded,
            "always_open": mode == "always",
            "mode": mode,
            "sensors": effective_sensors,
            "sensor_meta": sensor_meta,
            "all_sensors": all_room_sensors,
            "sensor_prefs": sensor_prefs,
        }
        if edit:
            room_entry["visible_users"] = visible_users
            room_entry["expanded_users"] = expanded_users
            room_entry["user_expanded"] = user_expanded
        elif user_id and user_id in user_expanded:
            room_entry["user_expanded"] = {user_id: user_expanded[user_id]}
        rooms.append(room_entry)

    visible_areas = [
        {"area_id": a.id, "name": a.name, "icon": a.icon or ""}
        for a in sorted(areas.values(), key=lambda x: x.name.lower())
        if edit or _room_visible(a.id)
    ]

    return {
        "rooms": rooms,
        "areas": visible_areas,
        "configured": {
            "device_ids": sorted(configured_device_ids) if edit else [],
            "entity_ids": sorted(configured_entity_ids),
            "entity_to_device": entity_to_device if edit else {},
            "smoke": configured_smoke_entries,
            "cameras": configured_camera_entries,
            "lights": configured_light_entries,
            "alarms": configured_alarm_entries,
            "covers": configured_cover_entries,
            "weather": configured_weather_entries,
            "calendars": configured_calendar_entries,
            "scenes": configured_scene_entries,
            "media": configured_media_entries,
        },
    }


# ═══════════════════════════════════════════════
# WEBSOCKET API
# ═══════════════════════════════════════════════

def _get_dash_store(hass, connection, msg):
    store = (hass.data.get(DOMAIN) or {}).get("store")
    if store is None:
        connection.send_error(msg["id"], "not_ready", "SmartHome Companion store is not initialized.")
    return store


async def _update_dash_config(store, mutator_fn):
    """Run mutator atomically via store.async_update_dashboard_config when available."""
    if hasattr(store, "async_update_dashboard_config"):
        return await store.async_update_dashboard_config(mutator_fn)
    cur = store.get_dashboard_config()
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
    if not should_save:
        return True, new_cfg, extra
    ok = await store.save_dashboard_config(new_cfg)
    return ok, new_cfg, extra


def _filter_config_for_user(config: dict, user_id: str | None) -> dict:
    """Return a user-scoped projection of dashboard config for non-admin users."""
    filtered = copy.deepcopy(config)
    filtered["hidden_tiles"] = []
    filtered["tile_users"] = {}

    # Filter persons without exposing foreign user IDs
    raw_persons = filtered.get("persons") or []
    filtered["persons"] = [
        {k: v for k, v in p.items() if k != "users"}
        for p in raw_persons
        if isinstance(p, dict) and _allowed(p.get("users", []), user_id)
    ]

    # Filter rooms strictly to visible rooms and strip foreign user IDs
    raw_rooms = filtered.get("rooms") or {}
    clean_rooms: dict = {}
    if isinstance(raw_rooms, dict):
        for aid, rcfg in raw_rooms.items():
            if not isinstance(rcfg, dict):
                continue
            if not _allowed(rcfg.get("visible_users", []), user_id):
                continue
            r_copy = {k: v for k, v in rcfg.items() if k not in ("visible_users", "expanded_users", "user_expanded")}
            ue = rcfg.get("user_expanded")
            if isinstance(ue, dict) and user_id and user_id in ue:
                r_copy["user_expanded"] = {user_id: ue[user_id]}
            clean_rooms[aid] = r_copy
    filtered["rooms"] = clean_rooms

    # Enforce view enabled / users restrictions and strip restricted config/secrets
    raw_views = filtered.get("views") or {}
    allowed_views: dict[str, bool] = {}
    clean_views: dict = {}
    if isinstance(raw_views, dict):
        for vid, vcfg in raw_views.items():
            if not isinstance(vcfg, dict):
                allowed_views[vid] = True
                continue
            is_ok = vcfg.get("enabled") is not False and _allowed(vcfg.get("users") or vcfg.get("visible_users") or [], user_id)
            allowed_views[vid] = is_ok
            if is_ok:
                clean_views[vid] = {k: v for k, v in vcfg.items() if k not in ("users", "visible_users")}
            else:
                clean_views[vid] = {"enabled": False}
    filtered["views"] = clean_views

    # Filter navigation buttons matching view/user visibility
    raw_nav = filtered.get("nav") or []
    clean_nav = []
    for n in raw_nav:
        if not isinstance(n, dict):
            continue
        if not _allowed(n.get("users") or n.get("visible_users") or [], user_id):
            continue
        vid = n.get("view")
        if vid and allowed_views.get(vid) is False:
            continue
        clean_nav.append({k: v for k, v in n.items() if k not in ("users", "visible_users")})
    filtered["nav"] = clean_nav

    return filtered


def async_register_dashboard_websockets(hass):
    websocket_api.async_register_command(hass, handle_dashboard_get)
    websocket_api.async_register_command(hass, handle_dashboard_sidebar_pref)
    websocket_api.async_register_command(hass, handle_dashboard_save)
    websocket_api.async_register_command(hass, handle_dashboard_room_create)
    websocket_api.async_register_command(hass, handle_dashboard_room_update)
    websocket_api.async_register_command(hass, handle_dashboard_room_delete)
    websocket_api.async_register_command(hass, handle_dashboard_set_room_expanded)
    websocket_api.async_register_command(hass, handle_dashboard_tile_order)
    websocket_api.async_register_command(hass, handle_dashboard_users)
    websocket_api.async_register_command(hass, handle_dashboard_subscribe)


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/sidebar_pref",
})
@callback
def handle_dashboard_sidebar_pref(hass, connection, msg):
    """Lightweight global endpoint to read sidebar_pin_top without building the full layout."""
    store = (hass.data.get(DOMAIN) or {}).get("store")
    cfg = (store.get_dashboard_config() if store else None) or {}
    connection.send_result(msg["id"], {
        "sidebar_pin_top": cfg.get("sidebar_pin_top", True) is not False,
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/get",
    vol.Optional("edit", default=False): bool,
})
@websocket_api.async_response
async def handle_dashboard_get(hass, connection, msg):
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    config = await async_get_or_create_config(hass, store)
    user = connection.user
    edit = bool(msg.get("edit")) and user.is_admin
    out_config = config if user.is_admin else _filter_config_for_user(config, user.id)
    connection.send_result(msg["id"], {
        "config": out_config,
        "layout": build_layout(hass, store, config, user.id, edit=edit),
        "user": {"id": user.id, "name": user.name, "is_admin": user.is_admin},
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/save",
    vol.Required("config"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dashboard_save(hass, connection, msg):
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    config = _sanitize_config(msg["config"])

    # Pin extra tiles to their immutable unique_id (self-healing on rename).
    ent_reg = er.async_get(hass)
    for extra in config["extra_tiles"]:
        if isinstance(extra, dict) and extra.get("entity_id") and not extra.get("unique_id"):
            entry = ent_reg.async_get(extra["entity_id"])
            if entry and entry.unique_id:
                extra["unique_id"] = entry.unique_id

    if not await store.save_dashboard_config(config):
        connection.send_error(msg["id"], "save_failed", "Failed to save dashboard configuration.")
        return
    hass.bus.async_fire(UPDATE_EVENT)
    connection.send_result(msg["id"], {"success": True, "config": config})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/room_create",
    vol.Required("name"): str,
    vol.Optional("icon"): vol.Any(str, None),
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dashboard_room_create(hass, connection, msg):
    """Create a new Home Assistant area/room (idempotent by case-insensitive name)."""
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    raw_name = str(msg["name"] or "").strip()
    if not raw_name:
        connection.send_error(msg["id"], "invalid_name", "Room name must not be empty.")
        return
    icon = msg.get("icon")
    area_reg = ar.async_get(hass)

    existing = None
    target_lower = raw_name.lower()
    for a in area_reg.async_list_areas():
        if a.name and a.name.strip().lower() == target_lower:
            existing = a
            break

    if existing is not None:
        connection.send_result(msg["id"], {
            "success": True,
            "created": False,
            "area_id": existing.id,
            "name": existing.name,
            "icon": getattr(existing, "icon", None),
        })
        return

    try:
        created = area_reg.async_create(raw_name, icon=icon)
    except TypeError:
        created = area_reg.async_create(raw_name)
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "create_failed", str(err))
        return

    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {
        "success": True,
        "created": True,
        "area_id": created.id,
        "name": created.name,
        "icon": getattr(created, "icon", None),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/room_update",
    vol.Required("area_id"): str,
    vol.Optional("name"): str,
    vol.Optional("icon"): vol.Any(str, None),
    vol.Optional("sensor_prefs"): dict,
    vol.Optional("expanded"): vol.In(["collapsed", "expanded", "always"]),
    vol.Optional("expanded_users"): list,
    vol.Optional("user_expanded"): dict,
    vol.Optional("visible_users"): list,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dashboard_room_update(hass, connection, msg):
    """Update a room's settings/name/icon/sensor_prefs and cascade room slug changes to entities."""
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    area_id = msg["area_id"]
    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    old_slug = ""
    new_slug = ""
    renamed_map: dict[str, str] = {}

    if area_id != NO_AREA_ID:
        area_entry = area_reg.async_get_area(area_id)
        if area_entry:
            old_slug = slugify_ha(area_entry.name)
            area_kwargs = {}
            new_name = (msg.get("name") or "").strip()
            if new_name and new_name != area_entry.name:
                area_kwargs["name"] = new_name
                new_slug = slugify_ha(new_name)
            if "icon" in msg:
                area_kwargs["icon"] = msg["icon"] or None
            if area_kwargs:
                try:
                    area_reg.async_update(area_id, **area_kwargs)
                except ValueError as err:
                    connection.send_error(msg["id"], "invalid_format", str(err))
                    return

    default_seed = (
        await _async_default_config(hass)
        if not isinstance(store.data.get("dashboard"), dict) or store.get_dashboard_config() is None
        else None
    )

    def _mutate_room(cur_cfg):
        cfg = _sanitize_config(cur_cfg if isinstance(cur_cfg, dict) else default_seed)
        room_cfg = cfg["rooms"].setdefault(area_id, {})
        if "icon" in msg:
            room_cfg["icon"] = msg["icon"]
        if "sensor_prefs" in msg:
            room_cfg["sensor_prefs"] = msg["sensor_prefs"]
        if "expanded" in msg:
            room_cfg["expanded"] = msg["expanded"]
        if "visible_users" in msg:
            room_cfg["visible_users"] = [str(u) for u in msg["visible_users"] if u]
        if "user_expanded" in msg:
            clean_ue = {
                str(uid): val
                for uid, val in msg["user_expanded"].items()
                if uid and val in ("expanded", "collapsed")
            }
            room_cfg["user_expanded"] = clean_ue
            room_cfg["expanded_users"] = [uid for uid, val in clean_ue.items() if val == "expanded"]
        elif "expanded_users" in msg:
            room_cfg["expanded_users"] = [str(u) for u in msg["expanded_users"] if u]
        return cfg

    ok, _new_cfg, _ = await _update_dash_config(store, _mutate_room)
    if not ok:
        connection.send_error(msg["id"], "save_failed", "Failed to save room configuration.")
        return

    if old_slug and new_slug and old_slug != new_slug:
        room_dev_ids = {d.id for d in dev_reg.devices.values() if d.area_id == area_id}
        for e in list(ent_reg.entities.values()):
            in_room = e.area_id == area_id or (e.device_id in room_dev_ids and not e.area_id)
            if not in_room:
                continue
            prefix = f"{e.domain}.{old_slug}_"
            if not e.entity_id.startswith(prefix):
                continue
            suffix = e.entity_id[len(prefix):]
            target_eid = f"{e.domain}.{new_slug}_{suffix}"
            if target_eid != e.entity_id and not ent_reg.async_get(target_eid):
                try:
                    _suppress_internal_rename_event(hass, e.entity_id, target_eid)
                    ent_reg.async_update_entity(e.entity_id, new_entity_id=target_eid)
                    renamed_map[e.entity_id] = target_eid
                    _LOGGER.info("Cascaded room rename to entity ID: %s -> %s", e.entity_id, target_eid)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Could not cascade room rename to %s: %s", e.entity_id, err)
        if renamed_map:
            await async_sync_renamed_entities(hass, store, renamed_map)
        from .entity_sync import sync_device_friendly_names
        for d_id, d_cfg in store.get_devices().items():
            if not isinstance(d_cfg, dict):
                continue
            d_obj = dev_reg.async_get(d_id)
            if (d_obj and d_obj.area_id == area_id) or d_id in room_dev_ids:
                sync_device_friendly_names(hass, d_id, d_cfg, area_id=area_id)

    hass.bus.async_fire(UPDATE_EVENT)
    connection.send_result(msg["id"], {"success": True, "renamed": renamed_map})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/room_delete",
    vol.Required("area_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dashboard_room_delete(hass, connection, msg):
    """Delete an HA area cleanly and unassign all devices, entities, groups, and dashboard refs."""
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    area_id = msg["area_id"]
    if area_id == NO_AREA_ID:
        connection.send_result(msg["id"], {"success": True})
        return

    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    if area_reg.async_get_area(area_id):
        area_reg.async_delete(area_id)

    for d in list(dev_reg.devices.values()):
        if d.area_id == area_id:
            dev_reg.async_update_device(d.id, area_id=None)

    for e in list(ent_reg.entities.values()):
        if e.area_id == area_id:
            ent_reg.async_update_entity(e.entity_id, area_id=None)

    groups = store.get_groups()
    groups_changed = False
    for g in groups.values():
        if isinstance(g, dict) and g.get("area_id") == area_id:
            g["area_id"] = ""
            groups_changed = True
    if groups_changed:
        await store.save_groups(groups)

    default_seed = (
        await _async_default_config(hass)
        if not isinstance(store.data.get("dashboard"), dict) or store.get_dashboard_config() is None
        else None
    )

    def _mutate_delete_room(cur_cfg):
        cfg = _sanitize_config(cur_cfg if isinstance(cur_cfg, dict) else default_seed)
        for extra in cfg["extra_tiles"]:
            if isinstance(extra, dict) and extra.get("area_id") == area_id:
                extra["area_id"] = ""
        cfg["rooms"].pop(area_id, None)
        cfg["room_order"] = [rid for rid in cfg["room_order"] if rid != area_id]
        cfg["tile_order"].pop(area_id, None)
        return cfg

    ok, _new_cfg, _ = await _update_dash_config(store, _mutate_delete_room)
    if not ok:
        connection.send_error(msg["id"], "save_failed", "Failed to save dashboard config after room deletion.")
        return

    hass.bus.async_fire(UPDATE_EVENT)
    connection.send_result(msg["id"], {"success": True})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/set_room_expanded",
    vol.Required("area_id"): str,
    vol.Required("mode"): vol.In(["default", "collapsed", "expanded"]),
})
@websocket_api.async_response
async def handle_dashboard_set_room_expanded(hass, connection, msg):
    """Allow any authorized user to set their own personal room default (default/collapsed/expanded)."""
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    user = connection.user
    user_id = user.id
    area_id = msg["area_id"]
    if area_id != NO_AREA_ID:
        area_reg = ar.async_get(hass)
        if area_reg.async_get_area(area_id) is None:
            connection.send_error(msg["id"], "not_found", f"Unknown area_id: {area_id}")
            return

    mode = msg["mode"]
    default_seed = (
        await _async_default_config(hass)
        if not isinstance(store.data.get("dashboard"), dict) or store.get_dashboard_config() is None
        else None
    )

    def _mutate_expanded(cur_cfg):
        cfg = _sanitize_config(cur_cfg if isinstance(cur_cfg, dict) else default_seed)
        existing_room = cfg["rooms"].get(area_id)
        if isinstance(existing_room, dict) and not user.is_admin:
            if not _allowed(existing_room.get("visible_users", []), user_id):
                return cur_cfg, "unauthorized", False

        room_cfg = cfg["rooms"].setdefault(area_id, {})
        ue = room_cfg.get("user_expanded")
        if not isinstance(ue, dict):
            ue = {}
        else:
            ue = dict(ue)
        # Preserve legacy expanded_users entries for other users before recomputing
        for legacy_uid in (room_cfg.get("expanded_users") or []):
            if isinstance(legacy_uid, str) and legacy_uid:
                ue.setdefault(legacy_uid, "expanded")

        prev_val = ue.get(user_id)
        if mode == "default":
            if user_id not in ue:
                return cfg, "noop", False
            ue.pop(user_id, None)
        else:
            if prev_val == mode:
                return cfg, "noop", False
            ue[user_id] = mode

        room_cfg["user_expanded"] = ue
        room_cfg["expanded_users"] = [uid for uid, val in ue.items() if val == "expanded"]
        return cfg, "changed", True

    ok, _new_cfg, status = await _update_dash_config(store, _mutate_expanded)
    if status == "unauthorized":
        connection.send_error(msg["id"], "unauthorized", "Access denied for this room.")
        return
    if status == "noop":
        connection.send_result(msg["id"], {"success": True})
        return
    if not ok:
        connection.send_error(msg["id"], "save_failed", "Failed to save room expanded state.")
        return
    hass.bus.async_fire(UPDATE_EVENT)
    connection.send_result(msg["id"], {"success": True})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/tile_order",
    vol.Required("area_id"): str,
    vol.Optional("tile_order"): [str],
    vol.Optional("tile_layout"): {str: vol.Any("compact", "wide", None)},
    vol.Optional("pin_key"): str,
    vol.Optional("pinned"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dashboard_tile_order(hass, connection, msg):
    """Persist per-room drag-and-drop tile order, tile layout modes, and/or tile pin state."""
    store = _get_dash_store(hass, connection, msg)
    if store is None:
        return
    area_id = msg["area_id"]
    default_seed = (
        await _async_default_config(hass)
        if not isinstance(store.data.get("dashboard"), dict) or store.get_dashboard_config() is None
        else None
    )

    def _mutate_tile_order(cur_cfg):
        cfg = _sanitize_config(cur_cfg if isinstance(cur_cfg, dict) else default_seed)
        if "tile_order" in msg:
            order = [str(k) for k in (msg.get("tile_order") or []) if isinstance(k, str) and k]
            if order:
                cfg["tile_order"][area_id] = order
            else:
                cfg["tile_order"].pop(area_id, None)

        if "tile_layout" in msg:
            raw_layout = msg.get("tile_layout") or {}
            clean_layout = {
                str(k): v
                for k, v in raw_layout.items()
                if isinstance(k, str) and k and v in ("compact", "wide")
            }
            all_layouts = cfg.setdefault("tile_layout", {})
            if clean_layout:
                all_layouts[area_id] = clean_layout
            else:
                all_layouts.pop(area_id, None)

        if "pin_key" in msg and "pinned" in msg:
            pin_key = str(msg["pin_key"]).strip()
            pinned_list = [str(k) for k in cfg.get("pinned_tiles", []) if isinstance(k, str) and k]
            if msg["pinned"]:
                if pin_key and pin_key not in pinned_list:
                    pinned_list.append(pin_key)
                # Remove newly-pinned item from custom tile_order so build_layout promotes it to top of its category
                if pin_key and area_id in cfg.get("tile_order", {}):
                    dev_id = pin_key[4:] if pin_key.startswith("dev:") else ""
                    grp_id = pin_key[2:] if pin_key.startswith("g:") else (pin_key[6:] if pin_key.startswith("group:") else "")
                    def _matches_pin(k: str) -> bool:
                        if k == pin_key:
                            return True
                        if dev_id and (k.startswith(f"{dev_id}:") or k.startswith(f"d:{dev_id}:") or k == f"bundled:{dev_id}"):
                            return True
                        if grp_id and (k == f"g:{grp_id}" or k == f"group:{grp_id}"):
                            return True
                        return False
                    filtered_order = [k for k in cfg["tile_order"][area_id] if not _matches_pin(k)]
                    if filtered_order:
                        cfg["tile_order"][area_id] = filtered_order
                    else:
                        cfg["tile_order"].pop(area_id, None)
            else:
                pinned_list = [k for k in pinned_list if k != pin_key]
            cfg["pinned_tiles"] = pinned_list
        return cfg

    ok, _new_cfg, _ = await _update_dash_config(store, _mutate_tile_order)
    if not ok:
        connection.send_error(msg["id"], "save_failed", "Failed to save tile order.")
        return
    hass.bus.async_fire(UPDATE_EVENT)
    connection.send_result(msg["id"], {"success": True})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/users",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dashboard_users(hass, connection, msg):
    users = [
        {"id": u.id, "name": u.name}
        for u in await hass.auth.async_get_users()
        if u.is_active and not u.system_generated
    ]
    connection.send_result(msg["id"], {"users": sorted(users, key=lambda u: (u["name"] or "").lower())})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/dashboard/subscribe",
})
@callback
def handle_dashboard_subscribe(hass, connection, msg):
    """Forward registry/config changes (works for non-admin users, too)."""
    @callback
    def forward(event):
        connection.send_message(websocket_api.event_message(msg["id"], {"event": event.event_type}))

    unsubs = [hass.bus.async_listen(evt, forward) for evt in _WATCHED_EVENTS]

    @callback
    def unsub():
        for fn in unsubs:
            fn()

    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])


# ═══════════════════════════════════════════════
# PANEL REGISTRATION
# ═══════════════════════════════════════════════

def _frontend_asset_version(file_path: Path) -> str:
    """Return VERSION plus a short content digest for cache busting."""
    try:
        digest = hashlib.sha256(file_path.read_bytes()).hexdigest()[:10]
        return f"{VERSION}-{digest}"
    except OSError:
        return VERSION


async def _async_ensure_lovelace_dashboard(hass, module_url: str) -> bool:
    """Register JS resource + Lovelace storage dashboard so HA lists Übersicht under Einstellungen -> Dashboards."""
    try:
        from homeassistant.components.lovelace import dashboard as ll_dashboard
    except ImportError:
        return False

    lovelace_data = hass.data.get("lovelace")
    if lovelace_data is None:
        return False

    # 1. Ensure custom card JS module URL is registered (extra_js + lovelace resources collection)
    try:
        frontend.add_extra_js_url(hass, module_url)
    except Exception:  # noqa: BLE001
        pass

    resources = getattr(lovelace_data, "resources", None) if not isinstance(lovelace_data, dict) else lovelace_data.get("resources")
    if resources is not None:
        try:
            if hasattr(resources, "loaded") and not resources.loaded and hasattr(resources, "async_load"):
                await resources.async_load()
            if hasattr(resources, "async_items") and hasattr(resources, "async_create_item"):
                existing_res = next(
                    (
                        item for item in resources.async_items()
                        if str(item.get("url", "")).startswith(f"{STATIC_URL}/")
                    ),
                    None,
                )
                if existing_res is None:
                    await resources.async_create_item({"res_type": "module", "url": module_url})
                elif existing_res.get("url") != module_url and hasattr(resources, "async_update_item"):
                    await resources.async_update_item(existing_res["id"], {"res_type": "module", "url": module_url})
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Skipping lovelace resources update: %s", err)

    # 2. Create/ensure Lovelace storage dashboard entry in .storage/lovelace_dashboards
    try:
        dash_col = ll_dashboard.DashboardsCollection(hass)
        await dash_col.async_load()
        item = next(
            (i for i in dash_col.async_items() if i.get("url_path") == PANEL_URL),
            None,
        )
        if item is None:
            item = await dash_col.async_create_item({
                "allow_single_word": True,
                "url_path": PANEL_URL,
                "title": "Übersicht",
                "icon": "mdi:view-dashboard",
                "require_admin": False,
                "show_in_sidebar": True,
            })

        dashboards = getattr(lovelace_data, "dashboards", None) if not isinstance(lovelace_data, dict) else lovelace_data.get("dashboards")
        if not isinstance(dashboards, dict):
            return False

        ll_storage = dashboards.get(PANEL_URL)
        if ll_storage is None:
            ll_storage = ll_dashboard.LovelaceStorage(hass, item)
            dashboards[PANEL_URL] = ll_storage

        # Seed the initial panel view with our custom card only if no saved Lovelace config exists yet
        has_config = False
        try:
            existing_cfg = await ll_storage.async_load(False)
            has_config = isinstance(existing_cfg, dict) and bool(existing_cfg.get("views"))
        except Exception:  # noqa: BLE001
            has_config = False

        if not has_config:
            await ll_storage.async_save({
                "views": [
                    {
                        "type": "panel",
                        "title": "Übersicht",
                        "path": "overview",
                        "cards": [
                            {"type": "custom:companion-dashboard-card"},
                        ],
                    }
                ]
            })

        try:
            frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
        except Exception:  # noqa: BLE001
            pass

        frontend.async_register_built_in_panel(
            hass,
            "lovelace",
            frontend_url_path=PANEL_URL,
            sidebar_title=item.get("title", "Übersicht"),
            sidebar_icon=item.get("icon", "mdi:view-dashboard"),
            require_admin=bool(item.get("require_admin", False)),
            config={"mode": "storage"},
            update=True,
        )
        _LOGGER.info("Companion Lovelace dashboard registered at /%s", PANEL_URL)
        return True
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Could not register Lovelace storage dashboard: %s", err)
        return False


def _resolve_frontend_asset_url(frontend_dir: Path) -> str:
    """Resolve active bundle/entrypoint URL with content hash on an executor thread."""
    bundle_file = frontend_dir / "dist" / "companion-dashboard.bundle.js"
    if bundle_file.exists():
        ver = _frontend_asset_version(bundle_file)
        return f"{STATIC_URL}/dist/companion-dashboard.bundle.js?v={ver}"
    entry_file = frontend_dir / "companion-dashboard.js"
    ver = _frontend_asset_version(entry_file)
    return f"{STATIC_URL}/companion-dashboard.js?v={ver}"


async def async_register_dashboard_panel(hass):
    """Serve the frontend bundle and register Companion Dashboard in HA Dashboards & sidebar."""
    frontend_dir = Path(__file__).parent / "frontend"
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(frontend_dir), cache_headers=False)]
        )
    except RuntimeError:
        pass  # already registered (config entry reload)

    raw_dev_server = os.environ.get("COMPANION_DEV_SERVER")
    dev_server = None
    if raw_dev_server:
        parsed_dev = urlparse(raw_dev_server.strip())
        if parsed_dev.scheme in ("http", "https") and parsed_dev.hostname in ("localhost", "127.0.0.1", "::1"):
            dev_server = raw_dev_server.strip().rstrip("/")
        else:
            _LOGGER.warning("Ignoring non-local COMPANION_DEV_SERVER value: %s", raw_dev_server)

    if dev_server:
        module_url = f"{dev_server}/companion-dashboard.js"
        _LOGGER.warning("Companion Dashboard running in LIVE DEV MODE from: %s", module_url)
    else:
        module_url = await hass.async_add_executor_job(_resolve_frontend_asset_url, frontend_dir)

    domain_data = hass.data.setdefault(DOMAIN, {})
    prev_extra_url = domain_data.get("_extra_js_url")
    remove_extra_fn = getattr(frontend, "remove_extra_js_url", None)
    if prev_extra_url and prev_extra_url != module_url and callable(remove_extra_fn):
        try:
            remove_extra_fn(hass, prev_extra_url)
        except Exception:  # noqa: BLE001
            pass

    # Always inject module_url globally so sidebar pin-top bootstrap runs for every user on first HA load
    try:
        frontend.add_extra_js_url(hass, module_url)
        domain_data["_extra_js_url"] = module_url
    except Exception:  # noqa: BLE001
        pass

    if await _async_ensure_lovelace_dashboard(hass, module_url):
        return

    # Defer Lovelace dashboard registration until HA finishes starting up if lovelace hasn't loaded yet
    domain_data["_module_url"] = module_url
    if not domain_data.get("_lovelace_boot_listener"):
        domain_data["_lovelace_boot_listener"] = True

        async def _on_ha_started(_event):
            url = hass.data.get(DOMAIN, {}).get("_module_url") or module_url
            await _async_ensure_lovelace_dashboard(hass, url)

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_ha_started)

    try:
        frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
    except Exception:  # noqa: BLE001
        pass

    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name="companion-dashboard-panel",
        sidebar_title="Übersicht",
        sidebar_icon="mdi:view-dashboard",
        module_url=module_url,
        embed_iframe=False,
        require_admin=False,
        config={},
    )
    _LOGGER.info("Companion fallback custom panel registered at /%s", PANEL_URL)


def async_remove_dashboard_panel(hass):
    domain_data = hass.data.get(DOMAIN, {})
    prev_extra_url = domain_data.pop("_extra_js_url", None)
    remove_extra_fn = getattr(frontend, "remove_extra_js_url", None)
    if prev_extra_url and callable(remove_extra_fn):
        try:
            remove_extra_fn(hass, prev_extra_url)
        except Exception:  # noqa: BLE001
            pass
    try:
        frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
    except Exception:  # noqa: BLE001
        pass
