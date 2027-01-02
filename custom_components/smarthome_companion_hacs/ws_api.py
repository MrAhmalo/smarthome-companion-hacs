from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any
# pyrefly: ignore [missing-import]
import voluptuous as vol
# pyrefly: ignore [missing-import]
from homeassistant.components import websocket_api
# pyrefly: ignore [missing-import]
from homeassistant.helpers import (
    entity_registry as er,
    device_registry as dr,
    label_registry as lr,
    area_registry as ar,
)
from .const import DOMAIN
from .device_domains import incompatible_channel
from .device_helpers import get_device_by_identifier_compat
from .util import safe_fire_event
from .entity_sync import (
    _suppress_internal_rename_event,
    async_sync_renamed_entities,
    slugify_ha,
    sync_device_entity_ids,
    sync_device_friendly_names,
)

_LOGGER = logging.getLogger(__name__)

def async_register_websockets(hass):
    # Blinds
    websocket_api.async_register_command(hass, handle_get_blinds_config)
    websocket_api.async_register_command(hass, handle_save_blinds_config)
    websocket_api.async_register_command(hass, handle_cleanup_blinds_config)
    # Settings
    websocket_api.async_register_command(hass, handle_get_settings)
    websocket_api.async_register_command(hass, handle_save_settings)
    # Irrigation
    websocket_api.async_register_command(hass, handle_get_irrigation_config)
    websocket_api.async_register_command(hass, handle_save_irrigation_config)
    websocket_api.async_register_command(hass, handle_cleanup_irrigation_config)
    websocket_api.async_register_command(hass, handle_irrigation_manual_start)
    websocket_api.async_register_command(hass, handle_irrigation_manual_toggle)
    websocket_api.async_register_command(hass, handle_irrigation_force_check)
    # Devices
    websocket_api.async_register_command(hass, handle_get_devices)
    websocket_api.async_register_command(hass, handle_configure_device)
    websocket_api.async_register_command(hass, handle_remove_device_config)
    websocket_api.async_register_command(hass, handle_dismiss_device)
    websocket_api.async_register_command(hass, handle_safe_turn_off)
    websocket_api.async_register_command(hass, handle_get_categories)
    websocket_api.async_register_command(hass, handle_save_category)
    websocket_api.async_register_command(hass, handle_delete_category)
    # Groups
    websocket_api.async_register_command(hass, handle_get_groups)
    websocket_api.async_register_command(hass, handle_save_group)
    websocket_api.async_register_command(hass, handle_delete_group)
    # Adaptive Light
    websocket_api.async_register_command(hass, handle_get_adaptive_light_config)
    websocket_api.async_register_command(hass, handle_save_adaptive_light_config)
    # Simulation
    websocket_api.async_register_command(hass, handle_get_simulation_config)
    websocket_api.async_register_command(hass, handle_save_simulation_config)
    # Hybrids (Multi-Protocol Devices)
    websocket_api.async_register_command(hass, handle_get_hybrids)
    websocket_api.async_register_command(hass, handle_discover_hybrids)
    websocket_api.async_register_command(hass, handle_save_hybrid)
    websocket_api.async_register_command(hass, handle_unpair_hybrid)
    websocket_api.async_register_command(hass, handle_dismiss_hybrid_pair)
    websocket_api.async_register_command(hass, handle_restore_hybrid_pair)
    websocket_api.async_register_command(hass, handle_hybrid_settings)
    # Walldisplay SSOT Config Sync
    websocket_api.async_register_command(hass, handle_get_walldisplay_config)
    websocket_api.async_register_command(hass, handle_save_walldisplay_config)
    # Config Backup Export / Import
    websocket_api.async_register_command(hass, handle_export_config)
    websocket_api.async_register_command(hass, handle_import_config)
    # Observability, Notifications & Health Watchdog
    websocket_api.async_register_command(hass, handle_get_blinds_traces)
    websocket_api.async_register_command(hass, handle_get_irrigation_status)
    websocket_api.async_register_command(hass, handle_get_simulation_status)
    websocket_api.async_register_command(hass, handle_get_notifications)
    websocket_api.async_register_command(hass, handle_save_notifications)
    websocket_api.async_register_command(hass, handle_test_notification)
    websocket_api.async_register_command(hass, handle_get_health_status)
    websocket_api.async_register_command(hass, handle_save_health_config)
    # Managed Native HA Automations
    websocket_api.async_register_command(hass, handle_list_managed_automations)
    websocket_api.async_register_command(hass, handle_learn_signal)
    websocket_api.async_register_command(hass, handle_save_managed_automation)
    websocket_api.async_register_command(hass, handle_reset_managed_automation)
    websocket_api.async_register_command(hass, handle_delete_managed_automation)

# ── Helpers ──

def _get_store(hass, connection, msg):
    """Return CompanionStore from hass.data or send a 'not_ready' WS error."""
    store = (hass.data.get(DOMAIN) or {}).get("store")
    if store is None:
        connection.send_error(msg["id"], "not_ready", "SmartHome Companion store is not initialized.")
    return store


def _ensure_label_exists(hass, label_id: str, name: str | None = None, icon: str | None = None, color: str | None = None) -> str | None:
    """Ensure a label exists in HA's label registry and return its actual label_id."""
    label_reg = lr.async_get(hass)
    existing = label_reg.async_get_label(label_id)
    if existing is not None:
        return existing.label_id

    target_name = (name or label_id).strip()
    # HA slugifies label names into label_id (e.g. 'Steckdosen' -> 'steckdosen'),
    # so lookup by name prevents duplicate-name ValueErrors when label_id != slug(name).
    if hasattr(label_reg, "async_get_label_by_name"):
        by_name = label_reg.async_get_label_by_name(target_name)
        if by_name is not None:
            return by_name.label_id
    if hasattr(label_reg, "async_list_labels"):
        target_lower = target_name.lower()
        for lbl in label_reg.async_list_labels():
            if lbl.label_id == label_id or (lbl.name and lbl.name.strip().lower() == target_lower):
                return lbl.label_id

    try:
        created = label_reg.async_create(
            name=target_name,
            icon=icon,
            color=color,
        )
        created_id = getattr(created, "label_id", label_id)
        _LOGGER.info("Created HA label: %s (%s)", target_name, created_id)
        return created_id
    except Exception as e:
        _LOGGER.warning("Could not create label '%s': %s", label_id, e)
        return None

def _sync_entity_labels(hass, entity_id: str, labels_to_add: list[str]):
    """Add labels to an entity without removing existing ones."""
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(entity_id)
    if entry is None:
        return
    current = set(entry.labels or frozenset())
    updated = current | set(labels_to_add)
    if updated != current:
        try:
            ent_reg.async_update_entity(entity_id, labels=updated)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not sync labels onto %s: %s", entity_id, err)

def _remove_entity_labels(hass, entity_id: str, labels_to_remove: list[str]):
    """Remove specific labels from an entity."""
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(entity_id)
    if entry is None:
        return
    current = set(entry.labels or frozenset())
    updated = current - set(labels_to_remove)
    if updated != current:
        try:
            ent_reg.async_update_entity(entity_id, labels=updated)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not remove labels from %s: %s", entity_id, err)


# ═══════════════════════════════════════════════
# DEVICES
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/devices/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_devices(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    hidden_dev_ids, hidden_ent_ids = (
        store.get_hidden_hybrid_ids() if hasattr(store, "get_hidden_hybrid_ids") else (set(), set())
    )
    connection.send_result(msg["id"], {
        "devices": store.get_devices(),
        "categories": store.get_categories(),
        "dismissed": store.get_dismissed_devices(),
        "groups": store.get_groups(),
        "hybrids": store.get_hybrids() if hasattr(store, "get_hybrids") else {},
        "hybrid_settings": store.get_hybrid_settings() if hasattr(store, "get_hybrid_settings") else {},
        "hidden_hybrid_device_ids": sorted(hidden_dev_ids),
        "hidden_hybrid_entity_ids": sorted(hidden_ent_ids),
    })

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/devices/configure",
    vol.Required("device_id"): str,
    vol.Required("category"): str,
    vol.Optional("entities", default={}): dict,
    vol.Optional("custom_name"): vol.Any(str, None),
    vol.Optional("area_id"): vol.Any(str, None),
    vol.Optional("options", default={}): dict,
    vol.Optional("icon"): vol.Any(str, None),
    vol.Optional("rename_in_ha", default=True): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_configure_device(hass, connection, msg):
    """Configure a device: save to store + sync HA labels."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    try:
        await _handle_configure_device_impl(hass, connection, msg, store)
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed configuring device %s: %s", msg.get("device_id"), err)
        connection.send_error(msg["id"], "configure_failed", str(err))


async def _handle_configure_device_impl(hass, connection, msg, store):
    device_id = msg["device_id"]
    category = msg["category"]
    entities = msg.get("entities", {})
    custom_name = msg.get("custom_name")
    area_id = msg.get("area_id")
    options = msg.get("options", {})
    custom_icon = msg.get("icon")

    categories = store.get_categories()

    mismatch = incompatible_channel(entities, category, categories)
    if mismatch:
        source, target = mismatch
        connection.send_error(
            msg["id"], "incompatible_domain",
            f"Für diese Kategorie ist eine Entität der Domain {target} erforderlich. "
            f"Wähle eine passende Entität oder ändere die Kategorie für {source}.",
        )
        return

    # Enrich entities and sub_entities with immutable unique_ids from entity registry
    ent_reg = er.async_get(hass)
    if isinstance(entities, dict):
        primary_id = entities.get("primary")
        if primary_id and "primary_unique_id" not in entities:
            entry = ent_reg.async_get(primary_id)
            if entry and entry.unique_id:
                entities["primary_unique_id"] = entry.unique_id

        sub_entities = entities.get("sub_entities")
        if isinstance(sub_entities, dict):
            single_sub = len(sub_entities) == 1 and bool(custom_name)
            for sub_id, sub_data in sub_entities.items():
                if not isinstance(sub_data, dict):
                    continue
                if single_sub:
                    sub_data["custom_name"] = custom_name
                    sub_data["name"] = custom_name
                if not sub_data.get("unique_id"):
                    entry = ent_reg.async_get(sub_id) or ent_reg.async_get(sub_data.get("original_id", ""))
                    if entry and entry.unique_id:
                        sub_data["unique_id"] = entry.unique_id

        room_sensors = entities.get("room_sensors")
        if isinstance(room_sensors, dict):
            for s_id, s_data in room_sensors.items():
                if isinstance(s_data, dict) and not s_data.get("unique_id"):
                    entry = ent_reg.async_get(s_id) or ent_reg.async_get(s_data.get("original_id", ""))
                    if entry and entry.unique_id:
                        s_data["unique_id"] = entry.unique_id

    # Save device config (capture previous device config first to catch prior renames)
    devices = store.get_devices()
    hybrids = dict(store.get_hybrids() or {})
    prev_dev = devices.get(device_id)
    preserved_meta = {}
    if isinstance(prev_dev, dict):
        for m_key in ("hybrid_id", "protocol"):
            if m_key in prev_dev and prev_dev[m_key] is not None:
                preserved_meta[m_key] = prev_dev[m_key]

    matched_hid = preserved_meta.get("hybrid_id") or (options.get("hybrid_id") if isinstance(options, dict) else None)
    if not matched_hid or matched_hid not in hybrids:
        for h_id, h_item in hybrids.items():
            if isinstance(h_item, dict) and h_item.get("master_device_id") == device_id:
                matched_hid = h_id
                break
    h_cfg = hybrids.get(matched_hid) if (matched_hid and matched_hid in hybrids) else None
    if h_cfg is not None:
        preserved_meta["hybrid_id"] = matched_hid
        if not isinstance(options, dict):
            options = {}
        options["hybrid_id"] = matched_hid
        if not isinstance(entities, dict):
            entities = {}
        has_entities = bool(
            entities.get("primary")
            or any(isinstance(v, dict) and v.get("enabled", True) for v in (entities.get("sub_entities") or {}).values())
            or any(isinstance(v, dict) and v.get("enabled", True) for v in (entities.get("room_sensors") or {}).values())
        )
        if not has_entities:
            prev_ents = prev_dev.get("entities") if isinstance(prev_dev, dict) and isinstance(prev_dev.get("entities"), dict) else None
            if prev_ents and (
                prev_ents.get("primary")
                or any(isinstance(v, dict) and v.get("enabled", True) for v in (prev_ents.get("sub_entities") or {}).values())
            ):
                entities = dict(prev_ents)
            else:
                from .hybrid_manager import rebuild_master_entities_from_hybrid
                entities = rebuild_master_entities_from_hybrid(h_cfg, existing_entities=entities)

    devices[device_id] = {
        **preserved_meta,
        "category": category,
        "configured_at": datetime.now().isoformat(),
        "custom_name": custom_name,
        **({"area_id": area_id} if area_id else {}),
        "entities": entities,
        "options": options,
        "icon": custom_icon,
    }
    hybrids_dirty = False
    if h_cfg is not None and matched_hid:
        h_updated = dict(h_cfg)
        if custom_name:
            h_updated["name"] = custom_name
        if area_id is not None:
            h_updated["area_id"] = area_id or ""
        h_updated["category"] = category
        h_updated["icon"] = custom_icon
        if isinstance(options, dict) and "preferred_protocol" in options:
            pp = options.get("preferred_protocol")
            h_updated["preferred_protocol"] = pp if pp in ("zigbee", "wlan", "matter") else None
        hybrids[matched_hid] = h_updated
        store.data["hybrids"] = hybrids
        hybrids_dirty = True

    success = await store.save_devices(devices)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save device configuration.")
        return

    # Remove from dismissed
    dismissed = store.get_dismissed_devices()
    if device_id in dismissed:
        dismissed.remove(device_id)
        await store.save_dismissed_devices(dismissed)

    # Ensure HA labels exist
    cat_info = categories.get(category, {})
    cat_label_id = _ensure_label_exists(hass, category, name=cat_info.get("display_name", category), icon=cat_info.get("icon"), color=cat_info.get("color"))
    power_label_id = None
    if entities.get("power"):
        power_label_id = _ensure_label_exists(hass, f"{category}_power", name=f"{cat_info.get('display_name', category)} Power")
    energy_label_id = None
    if entities.get("energy"):
        energy_label_id = _ensure_label_exists(hass, f"{category}_energy", name=f"{cat_info.get('display_name', category)} Energy")

    # Sync labels onto entities
    primary = entities.get("primary")
    if primary and cat_label_id:
        _sync_entity_labels(hass, primary, [cat_label_id])

    power = entities.get("power")
    if power and power_label_id:
        _sync_entity_labels(hass, power, [power_label_id])

    energy = entities.get("energy")
    if energy and energy_label_id:
        _sync_entity_labels(hass, energy, [energy_label_id])

    sub_entities_for_labels = entities.get("sub_entities") if isinstance(entities, dict) else None
    if isinstance(sub_entities_for_labels, dict):
        for sub_eid, sub_data in sub_entities_for_labels.items():
            if not isinstance(sub_data, dict):
                continue
            sub_cat = sub_data.get("category") or category
            sub_cat_info = categories.get(sub_cat, {})
            if sub_data.get("power"):
                sub_p_lbl = _ensure_label_exists(
                    hass,
                    f"{sub_cat}_power",
                    name=f"{sub_cat_info.get('display_name', sub_cat)} Power",
                )
                if sub_p_lbl:
                    _sync_entity_labels(hass, sub_data["power"], [sub_p_lbl])
            if sub_data.get("energy"):
                sub_e_lbl = _ensure_label_exists(
                    hass,
                    f"{sub_cat}_energy",
                    name=f"{sub_cat_info.get('display_name', sub_cat)} Energy",
                )
                if sub_e_lbl:
                    _sync_entity_labels(hass, sub_data["energy"], [sub_e_lbl])

    # Update area in HA registry, then apply '<Raumname> <Gerätename>' friendly names
    is_virtual_entity = str(device_id).startswith("entity:")
    dev_reg = dr.async_get(hass)
    if is_virtual_entity:
        if primary and area_id is not None:
            try:
                ent_reg.async_update_entity(primary, area_id=area_id if area_id else None)
            except Exception as e:
                _LOGGER.warning("Could not update virtual entity area for %s: %s", primary, e)
    else:
        if area_id is not None:
            try:
                dev_reg.async_update_device(device_id, area_id=area_id if area_id else None)
            except Exception as e:
                _LOGGER.warning("Could not update device area for %s: %s", device_id, e)
        if h_cfg is not None and area_id is not None:
            for t_info in (h_cfg.get("transports") or {}).values():
                t_did = t_info.get("device_id") if isinstance(t_info, dict) else None
                if t_did and dev_reg.async_get(t_did) is not None:
                    try:
                        dev_reg.async_update_device(t_did, area_id=area_id if area_id else None)
                    except Exception as e:
                        _LOGGER.warning("Could not update transport device area for %s: %s", t_did, e)

    if h_cfg is not None:
        target_eids = [ch.get("master_entity_id") for ch in (h_cfg.get("channels") or []) if isinstance(ch, dict) and ch.get("master_entity_id")]
        if not target_eids and primary:
            target_eids = [primary]
        for target_eid in target_eids:
            if ent_reg.async_get(target_eid) is not None:
                try:
                    ent_reg.async_update_entity(target_eid, icon=custom_icon or None)
                except Exception:  # noqa: BLE001
                    pass

    # Apply per-channel room overrides when specified on multi-channel devices
    if isinstance(sub_entities_for_labels, dict):
        for sub_eid, sub_data in sub_entities_for_labels.items():
            if not isinstance(sub_data, dict) or not sub_data.get("enabled", True):
                continue
            if "area_id" in sub_data:
                ch_area = sub_data.get("area_id") or None
                try:
                    if ent_reg.async_get(sub_eid) is not None:
                        ent_reg.async_update_entity(sub_eid, area_id=ch_area)
                except Exception as e:
                    _LOGGER.warning("Could not update area for channel %s: %s", sub_eid, e)

    rename_in_ha = bool(msg.get("rename_in_ha", True))
    if is_virtual_entity and category in ("wetter", "kalender", "szene"):
        rename_in_ha = False
    renamed_map = {}
    if rename_in_ha:
        sync_device_friendly_names(hass, device_id, devices[device_id], area_id=area_id)

        # Sync primary, channel, room-sensor, and ALL remaining sub-entity IDs of this device
        renamed_map = sync_device_entity_ids(
            hass,
            device_id,
            devices[device_id],
            area_id=area_id,
            prev_dev=prev_dev,
        )

        if renamed_map:
            await async_sync_renamed_entities(hass, store, renamed_map)

    if hybrids_dirty:
        safe_fire_event(hass, f"{DOMAIN}_hybrids_updated")
    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {"success": True, "renamed": renamed_map})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/devices/remove",
    vol.Required("device_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_remove_device_config(hass, connection, msg):
    """Remove a device configuration and clean up its HA labels."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    device_id = msg["device_id"]
    devices = store.get_devices()

    old_config = devices.get(device_id)
    hybrids = store.get_hybrids() or {}
    matched_hid = (old_config or {}).get("hybrid_id")
    if not matched_hid or matched_hid not in hybrids:
        for h_id, h_item in hybrids.items():
            if isinstance(h_item, dict) and h_item.get("master_device_id") == device_id:
                matched_hid = h_id
                break

    if matched_hid and matched_hid in hybrids:
        hybrid_mgr = hass.data.get(DOMAIN, {}).get("hybrid_manager")
        if hybrid_mgr is not None:
            res = await hybrid_mgr.async_unpair_hybrid(matched_hid)
            surv_did = res.get("surviving_device_id") if isinstance(res, dict) else None
            if surv_did:
                cur_devs = store.get_devices()
                if surv_did in cur_devs:
                    cur_devs.pop(surv_did, None)
                    await store.save_devices(cur_devs)
                    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
            connection.send_result(msg["id"], {"success": True, "unpaired_hybrid_id": matched_hid})
            return

    old_config = devices.pop(device_id, None)
    success = await store.save_devices(devices)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save device configuration.")
        return

    # Clean up labels from entities
    if old_config:
        cat = old_config.get("category", "")
        ents = old_config.get("entities", {})
        if ents.get("primary"):
            _remove_entity_labels(hass, ents["primary"], [cat])
        if ents.get("power"):
            _remove_entity_labels(hass, ents["power"], [f"{cat}_power"])
        if ents.get("energy"):
            _remove_entity_labels(hass, ents["energy"], [f"{cat}_energy"])
        if isinstance(ents.get("sub_entities"), dict):
            for sub in ents["sub_entities"].values():
                if not isinstance(sub, dict):
                    continue
                sub_cat = sub.get("category") or cat
                if sub.get("power"):
                    _remove_entity_labels(hass, sub["power"], [f"{sub_cat}_power"])
                if sub.get("energy"):
                    _remove_entity_labels(hass, sub["energy"], [f"{sub_cat}_energy"])

    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/devices/dismiss",
    vol.Required("device_id"): str,
    vol.Optional("dismiss", default=True): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dismiss_device(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    dismissed = store.get_dismissed_devices()
    device_id = msg["device_id"]

    if msg["dismiss"]:
        if device_id not in dismissed:
            dismissed.append(device_id)
    else:
        if device_id in dismissed:
            dismissed.remove(device_id)

    success = await store.save_dismissed_devices(dismissed)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save dismissed devices.")
        return
    connection.send_result(msg["id"], {"success": True})


# ═══════════════════════════════════════════════
# GROUPS (Hierarchical / Multi-device grouping)
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/groups/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_groups(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    connection.send_result(msg["id"], store.get_groups())

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/groups/save",
    vol.Required("group"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_group(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    group = dict(msg["group"])
    raw_id = group.get("id")
    if raw_id is None or raw_id == "":
        group_id = f"group_{int(datetime.now().timestamp() * 1000)}"
        group["id"] = group_id
    elif not isinstance(raw_id, str) or not raw_id.strip():
        connection.send_error(msg["id"], "invalid_format", "group.id must be a non-empty string.")
        return
    else:
        group_id = raw_id.strip()
        group["id"] = group_id

    raw_children = group.get("children", [])
    if not isinstance(raw_children, list) or any(not isinstance(c, str) or not c.strip() for c in raw_children):
        connection.send_error(msg["id"], "invalid_format", "group.children must be a list of non-empty strings.")
        return

    groups = store.get_groups()
    groups[group_id] = group
    success = await store.save_groups(groups)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save group.")
        return

    # Sync native Home Assistant group entity if possible
    try:
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
        group_name = group.get("name") or "Gruppe"
        area_id = group.get("area_id")

        # 1. Update group device in device registry
        dev_entry = get_device_by_identifier_compat(dev_reg, (DOMAIN, f"group_{group_id}"))
        if dev_entry:
            dev_reg.async_update_device(dev_entry.id, name_by_user=group_name, area_id=area_id or None)

        # 2. Update group entity in entity registry (light or switch, clean slug)
        g_cat = (group.get("category") or "leuchte").strip()
        target_domain = "light" if g_cat in ("leuchte", "light") else "cover" if g_cat in ("cover", "jalousie") else "switch"
        unique_id = f"smarthome_companion_group_{target_domain}_{group_id}"
        current_eid = ent_reg.async_get_entity_id(target_domain, DOMAIN, unique_id)
        if current_eid:
            clean_name = slugify_ha(group_name)
            area_name = ""
            area_slug = ""
            if area_id:
                area_reg = ar.async_get(hass)
                a_entry = area_reg.async_get_area(area_id)
                if a_entry:
                    area_name = (a_entry.name or "").strip()
                    area_slug = slugify_ha(area_name)
            if area_slug and clean_name and not clean_name.startswith(f"{area_slug}_") and clean_name != area_slug:
                clean_slug = f"{area_slug}_{clean_name}"
            else:
                clean_slug = clean_name
            target_eid = f"{target_domain}.{clean_slug}" if clean_slug else current_eid
            expected_friendly = group_name
            if area_name and group_name and not group_name.lower().startswith(area_name.lower()):
                expected_friendly = f"{area_name} {group_name}"
            update_kwargs: dict[str, Any] = {}
            cur_entry = ent_reg.async_get(current_eid)
            if expected_friendly and (not cur_entry or cur_entry.name != expected_friendly):
                update_kwargs["name"] = expected_friendly
            if current_eid != target_eid:
                existing = ent_reg.async_get(target_eid)
                if not existing or existing.unique_id == unique_id:
                    update_kwargs["new_entity_id"] = target_eid
                    update_kwargs["original_name"] = None
            if update_kwargs:
                try:
                    if "new_entity_id" in update_kwargs:
                        _suppress_internal_rename_event(hass, current_eid, update_kwargs["new_entity_id"])
                    ent_reg.async_update_entity(current_eid, **update_kwargs)
                    if "new_entity_id" in update_kwargs:
                        _LOGGER.info("Synchronized group entity ID: %s -> %s", current_eid, target_eid)
                        await async_sync_renamed_entities(hass, store, {current_eid: target_eid})
                except Exception as err:
                    _LOGGER.warning("Could not update group entity %s: %s", current_eid, err)

        if hass.services.has_service("group", "set"):
            eids = []
            for child_ref in group.get("children", []):
                if child_ref.startswith("d:"):
                    parts = child_ref.split(":", 2)
                    if len(parts) >= 3 and hass.states.get(parts[2]):
                        eids.append(parts[2])
                elif hass.states.get(child_ref):
                    eids.append(child_ref)
                elif dev_reg.async_get(child_ref):
                    dev_ents = [
                        e.entity_id for e in ent_reg.entities.values()
                        if e.device_id == child_ref and not e.disabled_by
                        and e.domain in ("light", "switch", "cover", "valve", "media_player")
                    ]
                    if dev_ents:
                        eids.append(dev_ents[0])
            if eids:
                safe_object_id = re.sub(r"[^a-zA-Z0-9_]", "_", group_id).lower()
                await hass.services.async_call(
                    "group", "set",
                    {"object_id": safe_object_id, "name": group.get("name") or "Gruppe", "entities": eids},
                    blocking=False
                )
    except Exception as err:
        _LOGGER.debug("Could not create native HA group: %s", err)

    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {"success": True, "group_id": group_id, "group": group})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/groups/delete",
    vol.Required("group_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_delete_group(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    group_id = msg["group_id"]
    groups = store.get_groups()
    if group_id in groups:
        del groups[group_id]
        # Also clean up any references in parent groups
        for g in groups.values():
            children = g.get("children", [])
            if group_id in children:
                children.remove(group_id)
        if not await store.save_groups(groups):
            connection.send_error(msg["id"], "save_failed", "Failed to delete group.")
            return

        # Remove ALL Companion group entities & device from HA registries cleanly
        try:
            ent_reg = er.async_get(hass)
            dev_reg = dr.async_get(hass)
            dev_entry = get_device_by_identifier_compat(dev_reg, (DOMAIN, f"group_{group_id}"))
            dev_id_to_clean = dev_entry.id if dev_entry else None
            group_uid_marker = f"_{group_id}"
            for e_entry in list(ent_reg.entities.values()):
                if getattr(e_entry, "platform", None) != DOMAIN:
                    continue
                uid = str(getattr(e_entry, "unique_id", "") or "")
                matches_dev = dev_id_to_clean and getattr(e_entry, "device_id", None) == dev_id_to_clean
                matches_uid = uid.startswith("smarthome_companion_group_") and (
                    uid.endswith(group_uid_marker) or f"{group_uid_marker}_" in uid
                )
                if matches_dev or matches_uid:
                    ent_reg.async_remove(e_entry.entity_id)
            if dev_entry:
                dev_reg.async_remove_device(dev_entry.id)
        except Exception as err:
            _LOGGER.debug("Could not clean up Companion group device %s: %s", group_id, err)

        # Remove native HA group entity if possible
        try:
            if hass.services.has_service("group", "remove"):
                safe_object_id = re.sub(r"[^a-zA-Z0-9_]", "_", group_id).lower()
                await hass.services.async_call("group", "remove", {"object_id": safe_object_id}, blocking=False)
        except Exception as err:
            _LOGGER.debug("Could not remove native HA group: %s", err)
    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {"success": True})


# ═══════════════════════════════════════════════
# CATEGORIES
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/categories/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_categories(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    connection.send_result(msg["id"], store.get_categories())

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/categories/save",
    vol.Required("category_id"): str,
    vol.Required("category"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_category(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    custom = store.get_custom_categories()
    custom[msg["category_id"]] = msg["category"]
    success = await store.save_categories(custom)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save category.")
        return
    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/categories/delete",
    vol.Required("category_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_delete_category(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    custom = store.get_custom_categories()
    custom.pop(msg["category_id"], None)
    success = await store.save_categories(custom)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to delete category.")
        return
    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    connection.send_result(msg["id"], {"success": True})


# ═══════════════════════════════════════════════
# BLINDS (unchanged)
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/blinds/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_blinds_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    blinds = store.get_blinds()
    connection.send_result(msg["id"], blinds)

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/settings/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_settings(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    settings = store.data.get("settings", {})
    connection.send_result(msg["id"], settings)

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/settings/save",
    vol.Required("settings"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_settings(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    store.data["settings"] = msg["settings"]
    if not await store.async_save(store.data):
        connection.send_error(msg["id"], "save_failed", "Failed to save settings.")
        return

    # Notify manager to reload config and trigger state update
    blinds_manager = (hass.data.get(DOMAIN) or {}).get("blinds_manager")
    if blinds_manager:
        try:
            await blinds_manager.async_reload()
        except Exception as e:
            _LOGGER.error("Error reloading blinds manager after settings save: %s", e, exc_info=True)

    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/blinds/save",
    vol.Required("blinds"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_blinds_config(hass, connection, msg):
    _LOGGER.info(f"Received blinds config save request: {msg['blinds']}")
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    success = await store.save_blinds(msg["blinds"])
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save configuration (serialization or I/O error).")
        return

    # Notify manager to reload config
    blinds_manager = (hass.data.get(DOMAIN) or {}).get("blinds_manager")
    if blinds_manager:
        try:
            await blinds_manager.async_reload()
        except Exception as e:
            _LOGGER.error("Error reloading blinds manager: %s", e, exc_info=True)

    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/blinds/cleanup",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_cleanup_blinds_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    if not await store.save_blinds({}):
        connection.send_error(msg["id"], "save_failed", "Failed to clean up blinds config.")
        return

    # Notify manager to reload config
    blinds_manager = (hass.data.get(DOMAIN) or {}).get("blinds_manager")
    if blinds_manager:
        await blinds_manager.async_reload()

    connection.send_result(msg["id"], {"success": True})


# ═══════════════════════════════════════════════
# IRRIGATION (unchanged)
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_irrigation_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    irrigation = store.get_irrigation()
    connection.send_result(msg["id"], irrigation)

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/save",
    vol.Required("irrigation"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_irrigation_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    new_irrigation = msg["irrigation"]
    raw_zones = new_irrigation.get("zones", [])
    if "zones" in new_irrigation and (
        not isinstance(raw_zones, list) or any(not isinstance(z, dict) for z in raw_zones)
    ):
        connection.send_error(msg["id"], "invalid_format", "irrigation.zones must be a list of objects.")
        return

    domain_data = hass.data.get(DOMAIN) or {}
    if "irrigation_manager" in domain_data:
        irrigation_manager = domain_data["irrigation_manager"]
        try:
            irrigation_manager.validate_config(new_irrigation)
        except ValueError as e:
            connection.send_error(msg["id"], "invalid_format", str(e))
            return

    current_irrigation = store.get_irrigation()
    current_zones_by_id = {z.get("id"): z for z in current_irrigation.get("zones", []) if isinstance(z, dict) and z.get("id")}
    current_zones_by_valve = {z.get("valve_entity_id"): z for z in current_irrigation.get("zones", []) if isinstance(z, dict) and z.get("valve_entity_id")}

    for new_z in raw_zones if isinstance(raw_zones, list) else []:
        zid = new_z.get("id")
        if zid:
            clean_id = re.sub(r"[^a-zA-Z0-9_]", "", str(zid)).lower()
            if clean_id:
                new_z["id"] = clean_id
                zid = clean_id
        valve_id = new_z.get("valve_entity_id")
        
        old_z = None
        if zid and zid in current_zones_by_id:
            old_z = current_zones_by_id[zid]
        elif valve_id and valve_id in current_zones_by_valve:
            old_z = current_zones_by_valve[valve_id]
            
        if old_z:
            if not zid and old_z.get("id"):
                new_z["id"] = old_z["id"]
            for attr in ("last_watered_at", "last_skipped_at", "last_skipped_reason", "_last_auto_start_date"):
                if old_z.get(attr) is not None:
                    new_z[attr] = old_z[attr]

    success = await store.save_irrigation(new_irrigation)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save configuration (serialization or I/O error).")
        return

    if "irrigation_manager" in domain_data:
        await domain_data["irrigation_manager"].async_reload()

    safe_fire_event(hass, "smarthome_companion_irrigation_updated")

    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/cleanup",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_cleanup_irrigation_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    if not await store.save_irrigation({}):
        connection.send_error(msg["id"], "save_failed", "Failed to clean up irrigation configuration.")
        return

    irrigation_manager = (hass.data.get(DOMAIN) or {}).get("irrigation_manager")
    if irrigation_manager:
        await irrigation_manager.async_reload()

    safe_fire_event(hass, "smarthome_companion_irrigation_updated")

    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/manual_start",
    vol.Required("zone_id"): str,
    vol.Optional("duration"): int,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_irrigation_manual_start(hass, connection, msg):
    duration = msg.get("duration")
    if duration is not None and (isinstance(duration, bool) or not isinstance(duration, int) or duration < 1 or duration > 240):
        connection.send_error(msg["id"], "invalid_format", "duration must be an integer between 1 and 240.")
        return
    clean_zone_id = re.sub(r"[^a-zA-Z0-9_]", "", str(msg["zone_id"])).lower()
    irrigation_manager = (hass.data.get(DOMAIN) or {}).get("irrigation_manager")
    if irrigation_manager:
        await irrigation_manager.async_manual_start(clean_zone_id, duration_minutes=duration)
    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/manual_toggle",
    vol.Required("zone_id"): str,
    vol.Required("state"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_irrigation_manual_toggle(hass, connection, msg):
    clean_zone_id = re.sub(r"[^a-zA-Z0-9_]", "", str(msg["zone_id"])).lower()
    irrigation_manager = (hass.data.get(DOMAIN) or {}).get("irrigation_manager")
    if irrigation_manager:
        await irrigation_manager.async_manual_toggle(clean_zone_id, msg["state"])
    connection.send_result(msg["id"], {"success": True})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/force_check",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_irrigation_force_check(hass, connection, msg):
    irrigation_manager = (hass.data.get(DOMAIN) or {}).get("irrigation_manager")
    if irrigation_manager:
        await irrigation_manager.async_force_check()
    connection.send_result(msg["id"], {"success": True})


# ── Adaptive Light ──

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/adaptive_light/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_adaptive_light_config(hass, connection, msg):
    """Returns the current adaptive light configuration."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    config = store.get_adaptive_light_config()
    connection.send_result(msg["id"], {"config": config})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/adaptive_light/save",
    vol.Required("config"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_adaptive_light_config(hass, connection, msg):
    """Saves adaptive light configuration and restarts the manager."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    config = msg["config"]

    success = await store.save_adaptive_light_config(config)
    if not success:
        connection.send_error(msg["id"], "save_failed", "Failed to save adaptive light config.")
        return

    # Restart manager so new config and scoped listeners take effect immediately
    mgr = (hass.data.get(DOMAIN) or {}).get("adaptive_light_manager")
    if mgr is not None:
        await mgr.stop()
        if config.get("enabled", False):
            await mgr.start()
            # Apply immediately
            mgr.apply_immediately()
        elif hasattr(mgr, "reload_listeners"):
            mgr.reload_listeners()

    connection.send_result(msg["id"], {"success": True})


# ═══════════════════════════════════════════════
# SIMULATION
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/simulation/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_simulation_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    connection.send_result(msg["id"], {"config": store.data.get("simulation", {})})

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/simulation/save",
    vol.Required("config"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_simulation_config(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    store.data["simulation"] = msg["config"]
    if not await store.async_save():
        connection.send_error(msg["id"], "save_failed", "Failed to save simulation config.")
        return

    # Notify manager to reload config
    manager = (hass.data.get(DOMAIN) or {}).get("simulation_manager")
    if manager:
        await manager.async_reload_config()

    connection.send_result(msg["id"], {"success": True})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/get",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_hybrids(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    connection.send_result(msg["id"], {
        "hybrids": store.get_hybrids() if hasattr(store, "get_hybrids") else store.data.get("hybrids", {}),
        "hybrid_settings": store.get_hybrid_settings() if hasattr(store, "get_hybrid_settings") else store.data.get("hybrid_settings", {}),
        "dismissed_hybrid_pairs": store.get_dismissed_hybrid_pairs() if hasattr(store, "get_dismissed_hybrid_pairs") else store.data.get("dismissed_hybrid_pairs", []),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/discover",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_discover_hybrids(hass, connection, msg):
    from .hybrid_discovery import async_discover_hybrid_pairs_with_dismissed
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    proposals, dismissed_proposals = await async_discover_hybrid_pairs_with_dismissed(hass, store)
    connection.send_result(msg["id"], {
        "proposals": proposals,
        "dismissed_proposals": dismissed_proposals,
        "hybrids": store.get_hybrids(),
        "hybrid_settings": store.get_hybrid_settings(),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/save",
    vol.Optional("hybrid_id"): vol.Any(str, None),
    vol.Optional("name"): vol.Any(str, None),
    vol.Optional("area_id"): vol.Any(str, None),
    vol.Optional("category"): vol.Any(str, None),
    vol.Optional("icon"): vol.Any(str, None),
    vol.Optional("preferred_protocol"): vol.Any(str, None),
    vol.Optional("transports"): dict,
    vol.Optional("adopted_device_id"): vol.Any(str, None),
    vol.Optional("adopted_protocol"): vol.Any(str, None),
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_hybrid(hass, connection, msg):
    manager = (hass.data.get(DOMAIN) or {}).get("hybrid_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "HybridManager is not initialized")
        return
    try:
        # Strip HA's transport message `id` (integer) & `type` before converting
        clean_payload = {k: v for k, v in msg.items() if k not in ("id", "type")}
        hybrid = await manager.async_convert_to_hybrid(clean_payload)
        connection.send_result(msg["id"], {"success": True, "hybrid": hybrid})
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_format", str(err))
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed saving hybrid device: %s", err)
        connection.send_error(msg["id"], "save_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/unpair",
    vol.Required("hybrid_id"): str,
    vol.Optional("reclaim_protocol"): vol.Any(str, None),
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_unpair_hybrid(hass, connection, msg):
    manager = (hass.data.get(DOMAIN) or {}).get("hybrid_manager")
    if manager is None:
        connection.send_error(msg["id"], "not_ready", "HybridManager is not initialized")
        return
    try:
        res = await manager.async_unpair_hybrid(
            msg["hybrid_id"],
            reclaim_protocol=msg.get("reclaim_protocol"),
        )
        connection.send_result(msg["id"], res)
    except ValueError as err:
        connection.send_error(msg["id"], "not_found", str(err))
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed unpairing hybrid device: %s", err)
        connection.send_error(msg["id"], "unpair_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/dismiss_pair",
    vol.Optional("pair_key"): str,
    vol.Optional("device_a"): str,
    vol.Optional("device_b"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_dismiss_hybrid_pair(hass, connection, msg):
    from .hybrid_discovery import make_pair_key
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    pk = msg.get("pair_key")
    if not pk and msg.get("device_a") and msg.get("device_b"):
        pk = make_pair_key(msg["device_a"], msg["device_b"])
    if not pk:
        connection.send_error(msg["id"], "invalid_format", "pair_key required")
        return
    dismissed = list(store.get_dismissed_hybrid_pairs())
    if pk not in dismissed:
        dismissed.append(pk)
    if not await store.save_dismissed_hybrid_pairs(dismissed):
        connection.send_error(msg["id"], "save_failed", "Failed to save dismissed hybrid pairs.")
        return
    connection.send_result(msg["id"], {"success": True, "pair_key": pk})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/restore_pair",
    vol.Optional("pair_key"): str,
    vol.Optional("restore_all"): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_restore_hybrid_pair(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    dismissed = list(store.get_dismissed_hybrid_pairs())
    if msg.get("restore_all"):
        remaining: list[str] = []
    else:
        pk = msg.get("pair_key")
        remaining = [item for item in dismissed if item != pk]
    if not await store.save_dismissed_hybrid_pairs(remaining):
        connection.send_error(msg["id"], "save_failed", "Failed to restore hybrid pair.")
        return
    connection.send_result(msg["id"], {"success": True, "dismissed_hybrid_pairs": remaining})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/hybrids/settings",
    vol.Optional("preferred_protocol"): vol.In(["zigbee", "wlan", "matter"]),
    vol.Optional("failover_timeout_s"): vol.Any(int, float),
    vol.Optional("event_debounce_ms"): vol.Any(int, float),
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_hybrid_settings(hass, connection, msg):
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    cur = dict(store.get_hybrid_settings())
    changed = False
    if "preferred_protocol" in msg:
        cur["preferred_protocol"] = msg["preferred_protocol"]
        changed = True
    if "failover_timeout_s" in msg:
        cur["failover_timeout_s"] = max(1.0, min(5.0, float(msg["failover_timeout_s"])))
        changed = True
    if "event_debounce_ms" in msg:
        cur["event_debounce_ms"] = max(100, min(1000, int(msg["event_debounce_ms"])))
        changed = True
    if changed:
        if not await store.save_hybrid_settings(cur):
            connection.send_error(msg["id"], "save_failed", "Failed to save hybrid settings.")
            return
        safe_fire_event(hass, f"{DOMAIN}_hybrids_updated")
    connection.send_result(msg["id"], {"success": True, "hybrid_settings": cur})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/devices/safe_turn_off",
    vol.Required("entity_id"): str,
    vol.Optional("force", default=False): bool,
})
@websocket_api.async_response
async def handle_safe_turn_off(hass, connection, msg):
    """Turn off an entity unless blocked by Watt power lock (unless `force=True`)."""
    from .power_lock import async_safe_turn_off
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    try:
        res = await async_safe_turn_off(
            hass,
            store,
            msg["entity_id"],
            force=bool(msg.get("force", False)),
        )
        connection.send_result(msg["id"], res)
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("safe_turn_off failed for %s: %s", msg.get("entity_id"), err)
        connection.send_error(msg["id"], "turn_off_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/walldisplay_config/get",
})
@websocket_api.async_response
async def handle_get_walldisplay_config(hass, connection, msg):
    """Return the centralized Flutter walldisplay configuration bundle."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    bundle = store.get_walldisplay_config()
    if not isinstance(bundle, dict) or not isinstance(bundle.get("config"), dict):
        connection.send_result(msg["id"], {
            "initialized": False,
            "version": 0,
            "updated_at": None,
            "source_device": None,
            "config": None,
        })
        return
    connection.send_result(msg["id"], {
        "initialized": True,
        "version": int(bundle.get("version", 1)),
        "updated_at": bundle.get("updated_at"),
        "source_device": bundle.get("source_device"),
        "config": bundle.get("config"),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/walldisplay_config/save",
    vol.Required("config"): dict,
    vol.Optional("source_device", default="unknown"): str,
    vol.Optional("force_master", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_walldisplay_config(hass, connection, msg):
    """Save the centralized Flutter walldisplay configuration bundle.

    Safety guard: if no master has been uploaded yet (`walldisplay_config` is None)
    and `force_master` is False, reject auto-saves so secondary/dev devices cannot
    overwrite the primary Raspberry Pi before the user explicitly promotes it.
    """
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    existing = store.get_walldisplay_config()
    is_initialized = isinstance(existing, dict) and isinstance(existing.get("config"), dict)
    force_master = bool(msg.get("force_master", False))

    if not is_initialized and not force_master:
        connection.send_result(msg["id"], {
            "saved": False,
            "initialized": False,
            "reason": "awaiting_master",
        })
        return

    next_version = int(existing.get("version", 0)) + 1 if is_initialized else 1
    now_iso = datetime.now().astimezone().isoformat()
    source_device = str(msg.get("source_device") or "unknown")[:80]
    payload = {
        "version": next_version,
        "updated_at": now_iso,
        "source_device": source_device,
        "config": msg["config"],
    }
    if not await store.save_walldisplay_config(payload):
        connection.send_error(msg["id"], "save_failed", "Failed to save walldisplay config.")
        return

    safe_fire_event(hass, f"{DOMAIN}_walldisplay_config_updated", {
        "version": next_version,
        "updated_at": now_iso,
        "source_device": source_device,
    })
    connection.send_result(msg["id"], {
        "saved": True,
        "initialized": True,
        "version": next_version,
        "updated_at": now_iso,
        "source_device": source_device,
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/config/export",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_export_config(hass, connection, msg):
    """Export full CompanionStore configuration as a portable JSON backup."""
    import copy
    from .const import VERSION

    store = _get_store(hass, connection, msg)
    if store is None:
        return
    connection.send_result(msg["id"], {
        "version": VERSION,
        "exported_at": datetime.now().astimezone().isoformat(),
        "data": copy.deepcopy(store.data),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/config/import",
    vol.Required("data"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_import_config(hass, connection, msg):
    """Import a CompanionStore backup dictionary and persist it safely."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    incoming = msg["data"]
    if not isinstance(incoming, dict):
        connection.send_error(msg["id"], "invalid_format", "Backup data must be a dict.")
        return

    allowed_keys = {
        "blinds",
        "irrigation",
        "settings",
        "devices",
        "categories",
        "dismissed_devices",
        "adaptive_light",
        "simulation",
        "notifications",
        "health_watchdog",
        "managed_automations",
        "groups",
        "hybrids",
        "hybrid_settings",
        "dismissed_hybrid_pairs",
        "dashboard",
        "walldisplay_config",
        "migrations",
    }
    merged = dict(store.data)
    for k, v in incoming.items():
        if k in allowed_keys:
            merged[k] = v

    if not await store.async_save(merged):
        connection.send_error(msg["id"], "save_failed", "Failed to persist imported config.")
        return

    safe_fire_event(hass, f"{DOMAIN}_dashboard_updated")
    safe_fire_event(hass, f"{DOMAIN}_hybrids_updated")
    alm = (hass.data.get(DOMAIN) or {}).get("adaptive_light_manager")
    if alm is not None and hasattr(alm, "reload_listeners"):
        alm.reload_listeners()

    connection.send_result(msg["id"], {
        "success": True,
        "imported_keys": sorted(k for k in incoming.keys() if k in allowed_keys),
    })


# ═══════════════════════════════════════════════
# OBSERVABILITY, NOTIFICATIONS & HEALTH WATCHDOG
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/blinds/traces",
    vol.Optional("entity_id"): vol.Any(str, None),
})
@websocket_api.async_response
async def handle_get_blinds_traces(hass, connection, msg):
    """Return in-memory action traces from BlindsManager."""
    domain_data = hass.data.get(DOMAIN) or {}
    blinds_mgr = domain_data.get("blinds_manager")
    store = domain_data.get("store")
    if blinds_mgr is None:
        connection.send_result(msg["id"], {"traces": {}})
        return
    eid = msg.get("entity_id")
    if eid:
        connection.send_result(msg["id"], {"entity_id": eid, "traces": blinds_mgr.get_traces(eid)})
        return
    all_traces = {}
    for b_id in (store.get_blinds() if store else {}):
        t = blinds_mgr.get_traces(b_id)
        if t:
            all_traces[b_id] = t
    connection.send_result(msg["id"], {"traces": all_traces})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/irrigation/status",
})
@websocket_api.async_response
async def handle_get_irrigation_status(hass, connection, msg):
    """Return runtime status from IrrigationManager."""
    domain_data = hass.data.get(DOMAIN) or {}
    irr_mgr = domain_data.get("irrigation_manager")
    store = domain_data.get("store")
    irr_cfg = (store.get_irrigation() if store else {}) or {}
    zones = irr_cfg.get("zones", []) if isinstance(irr_cfg, dict) else []
    if irr_mgr is None:
        connection.send_result(msg["id"], {
            "active": False,
            "running_zones": {},
            "zone_count": len(zones),
        })
        return
    running = {}
    for z_id, info in (getattr(irr_mgr, "running_zones", {}) or {}).items():
        running[str(z_id)] = {
            k: (v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in (info.items() if isinstance(info, dict) else [])
        } if isinstance(info, dict) else str(info)
    connection.send_result(msg["id"], {
        "active": bool(running),
        "running_zones": running,
        "heat_override_today": bool(getattr(irr_mgr, "_heat_override_active_today", False)),
        "heat_override_yesterday": bool(getattr(irr_mgr, "_heat_override_active_yesterday", False)),
        "last_forecast_temperature": getattr(irr_mgr, "_last_forecast_temperature", None),
        "zone_count": len(zones),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/simulation/status",
})
@websocket_api.async_response
async def handle_get_simulation_status(hass, connection, msg):
    """Return runtime status from SimulationManager."""
    domain_data = hass.data.get(DOMAIN) or {}
    sim_mgr = domain_data.get("simulation_manager")
    store = domain_data.get("store")
    sim_cfg = (store.data.get("simulation") if store else {}) or {}
    connection.send_result(msg["id"], {
        "enabled": bool(sim_cfg.get("enabled", False)),
        "active": bool(getattr(sim_mgr, "is_active", False)) if sim_mgr else False,
        "active_triggers": list(getattr(sim_mgr, "active_triggers", [])) if sim_mgr else [],
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/notifications/get",
})
@websocket_api.async_response
async def handle_get_notifications(hass, connection, msg):
    """Return notification dispatcher config and recent notification history."""
    domain_data = hass.data.get(DOMAIN) or {}
    dispatcher = domain_data.get("notification_dispatcher")
    store = domain_data.get("store")
    if dispatcher is None:
        connection.send_result(msg["id"], {
            "config": store.get_notification_config() if store else {},
            "recent": [],
        })
        return
    connection.send_result(msg["id"], {
        "config": dispatcher.get_config(),
        "recent": dispatcher.get_recent_notifications(50),
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/notifications/save",
    vol.Required("config"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_notifications(hass, connection, msg):
    """Save notification dispatcher config."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    if not await store.save_notification_config(msg["config"]):
        connection.send_error(msg["id"], "save_failed", "Failed to save notification config.")
        return
    dispatcher = (hass.data.get(DOMAIN) or {}).get("notification_dispatcher")
    connection.send_result(msg["id"], {
        "success": True,
        "config": dispatcher.get_config() if dispatcher else msg["config"],
    })


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/notifications/test",
    vol.Optional("title", default="SmartHome Companion Test"): str,
    vol.Optional("message", default="Benachrichtigungen funktionieren."): str,
    vol.Optional("severity", default="info"): vol.In(["info", "warning", "critical"]),
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_test_notification(hass, connection, msg):
    """Send a test notification via NotificationDispatcher (bypasses cooldown)."""
    dispatcher = (hass.data.get(DOMAIN) or {}).get("notification_dispatcher")
    if dispatcher is None:
        connection.send_error(msg["id"], "not_ready", "NotificationDispatcher is not initialized.")
        return
    sent = await dispatcher.async_send(
        key="manual_test",
        title=msg["title"],
        message=msg["message"],
        severity=msg["severity"],
        cooldown_s=0,
    )
    connection.send_result(msg["id"], {"success": True, "dispatched": sent})


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/health/status",
})
@websocket_api.async_response
async def handle_get_health_status(hass, connection, msg):
    """Return active device health issues and watchdog config."""
    watchdog = (hass.data.get(DOMAIN) or {}).get("health_watchdog")
    if watchdog is None:
        connection.send_result(msg["id"], {
            "enabled": False,
            "active_issues": {"low_battery": [], "offline": [], "safety_alarm": []},
            "counts": {"low_battery": 0, "offline": 0, "safety_alarm": 0, "total": 0},
        })
        return
    connection.send_result(msg["id"], watchdog.get_status())


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/health/config/save",
    vol.Required("config"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_health_config(hass, connection, msg):
    """Save health watchdog config and reload watchdog listeners."""
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    if not await store.save_health_watchdog_config(msg["config"]):
        connection.send_error(msg["id"], "save_failed", "Failed to save health watchdog config.")
        return
    watchdog = (hass.data.get(DOMAIN) or {}).get("health_watchdog")
    if watchdog is not None:
        await watchdog.async_reload()
    connection.send_result(msg["id"], {
        "success": True,
        "status": watchdog.get_status() if watchdog else None,
    })


# ═══════════════════════════════════════════════
# MANAGED NATIVE HA AUTOMATIONS
# ═══════════════════════════════════════════════

@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/managed_automations/learn",
    vol.Required("protocol"): vol.In(["mqtt", "zha_event", "shelly.click"]),
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_learn_signal(hass, connection, msg):
    from .routines import learn_signal
    try:
        connection.send_result(msg["id"], await learn_signal(hass, msg["protocol"]))
    except Exception as err:
        connection.send_error(msg["id"], "learn_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/managed_automations/list",
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_list_managed_automations(hass, connection, msg):
    """List managed native HA automations with live SHA-256 drift status."""
    from .managed_automations import (
        async_list_managed_automations,
        get_configured_automation_entity_sets,
    )
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    try:
        items = await async_list_managed_automations(hass, store)
        from .routines import overview
        entity_sets = get_configured_automation_entity_sets(hass, store)
        details = await overview(hass, store, items, entity_sets)
        connection.send_result(msg["id"], {
            "automations": items,
            **entity_sets,
            **details,
        })
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed listing managed automations: %s", err)
        connection.send_error(msg["id"], "list_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/managed_automations/save",
    vol.Required("automation"): dict,
    vol.Optional("force_overwrite", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_managed_automation(hass, connection, msg):
    """Create or update a managed native HA automation in automations.yaml."""
    from .managed_automations import async_upsert_managed_automation
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    try:
        res = await async_upsert_managed_automation(
            hass,
            store,
            msg["automation"],
            force_overwrite=bool(msg.get("force_overwrite", False)),
        )
        connection.send_result(msg["id"], res)
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_format", str(err))
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed saving managed automation: %s", err)
        connection.send_error(msg["id"], "save_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/managed_automations/reset",
    vol.Required("record_id"): str,
    vol.Optional("force_overwrite", default=False): bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_reset_managed_automation(hass, connection, msg):
    """Regenerate a managed HA automation from its stored spec."""
    from .managed_automations import async_reset_managed_automation
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    try:
        res = await async_reset_managed_automation(
            hass,
            store,
            msg["record_id"],
            force_overwrite=bool(msg.get("force_overwrite", False)),
        )
        connection.send_result(msg["id"], res)
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_format", str(err))
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed resetting managed automation: %s", err)
        connection.send_error(msg["id"], "reset_failed", str(err))


@websocket_api.websocket_command({
    vol.Required("type"): "smarthome_companion/managed_automations/delete",
    vol.Required("record_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_delete_managed_automation(hass, connection, msg):
    """Delete a managed HA automation from automations.yaml and store."""
    from .managed_automations import async_delete_managed_automation
    store = _get_store(hass, connection, msg)
    if store is None:
        return
    try:
        res = await async_delete_managed_automation(hass, store, msg["record_id"])
        connection.send_result(msg["id"], res)
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Failed deleting managed automation: %s", err)
        connection.send_error(msg["id"], "delete_failed", str(err))
