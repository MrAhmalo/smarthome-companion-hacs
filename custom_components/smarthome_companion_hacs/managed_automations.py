"""Managed native Home Assistant automations for switches & buttons.

Generates clean, UI-editable YAML automations in Home Assistant's
`automations.yaml` strictly referencing Companion-configured entities
(with hybrid transport entities resolved to their master entity_id and
`turn_off` calls routed through `smarthome_companion_hacs.safe_turn_off`
for Watt power-off lock protection).

Tracks a canonical SHA-256 hash of each generated automation so manual edits
made directly in Home Assistant are detected (`drift_status == "modified"`).
Overwriting or resetting a modified automation requires explicit confirmation
(`force_overwrite=True`).
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import tempfile
from datetime import datetime
from typing import Any
from uuid import uuid4

from .const import DOMAIN
from .entity_resolver import (
    filter_visible_entities,
    get_configured_entity_ids,
    get_hidden_hybrid_ids,
    resolve_to_master,
)
from .routines import build_routine, catalog

_LOGGER = logging.getLogger(__name__)

VALID_PRESS_TYPES = (
    "single_press",
    "double_press",
    "triple_press",
    "long_press",
    "long_release",
)

VALID_ACTION_TYPES = (
    "toggle",
    "turn_on",
    "turn_off",
    "cover_open",
    "cover_close",
    "cover_stop",
    "cover_toggle",
    "scene",
    "script",
)

VALID_MODES = ("single", "restart", "queued", "parallel")

_PRESS_LABELS = {
    "single_press": "Einfachdruck",
    "double_press": "Doppeldruck",
    "triple_press": "Dreifachdruck",
    "long_press": "Langdruck",
    "long_release": "Langdruck Loslassen",
}

_COVER_SERVICE_MAP = {
    "cover_open": "open_cover",
    "cover_close": "close_cover",
    "cover_stop": "stop_cover",
    "cover_toggle": "toggle",
}


def _slugify_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    return cleaned or "automation"


def compute_automation_hash(auto_dict: dict[str, Any] | None) -> str:
    """Compute canonical SHA-256 hex digest for an HA automation dictionary."""
    if not isinstance(auto_dict, dict):
        return ""
    canonical = json.dumps(auto_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_targets(store, raw_targets: Any) -> list[str]:
    if isinstance(raw_targets, str):
        items = [raw_targets]
    elif isinstance(raw_targets, list):
        items = [str(t).strip() for t in raw_targets if t and str(t).strip()]
    else:
        items = []
    return filter_visible_entities(store, items)


def _build_binding_actions(store, binding: dict[str, Any]) -> list[dict[str, Any]]:
    action_type = str(binding.get("action") or "toggle").strip().lower()
    if action_type not in VALID_ACTION_TYPES:
        raise ValueError(f"Unsupported action type: {action_type}")

    targets = _normalize_targets(store, binding.get("targets") or binding.get("target_entity_ids"))
    if not targets:
        return []

    steps: list[dict[str, Any]] = []

    if action_type == "turn_off":
        safe_targets = [eid for eid in targets if eid.split(".", 1)[0] in ("switch", "light")]
        cover_targets = [eid for eid in targets if eid.startswith("cover.")]
        other_targets = [
            eid for eid in targets
            if eid not in safe_targets and eid not in cover_targets
        ]
        for eid in safe_targets:
            steps.append({
                "action": f"{DOMAIN}.safe_turn_off",
                "data": {"entity_id": eid},
            })
        if cover_targets:
            steps.append({
                "action": "cover.close_cover",
                "target": {"entity_id": cover_targets if len(cover_targets) > 1 else cover_targets[0]},
            })
        if other_targets:
            steps.append({
                "action": "homeassistant.turn_off",
                "target": {"entity_id": other_targets if len(other_targets) > 1 else other_targets[0]},
            })
        return steps

    if action_type == "turn_on":
        brightness_pct = binding.get("brightness_pct")
        has_brightness = False
        b_val = None
        if brightness_pct is not None:
            try:
                parsed = int(round(float(brightness_pct)))
                if 1 <= parsed <= 100:
                    has_brightness = True
                    b_val = parsed
            except (TypeError, ValueError):
                has_brightness = False

        if has_brightness:
            light_targets = [eid for eid in targets if eid.startswith("light.")]
            other_targets = [eid for eid in targets if not eid.startswith("light.")]
            if light_targets:
                steps.append({
                    "action": "light.turn_on",
                    "target": {"entity_id": light_targets if len(light_targets) > 1 else light_targets[0]},
                    "data": {"brightness_pct": b_val},
                })
            if other_targets:
                steps.append({
                    "action": "homeassistant.turn_on",
                    "target": {"entity_id": other_targets if len(other_targets) > 1 else other_targets[0]},
                })
            return steps

        steps.append({
            "action": "homeassistant.turn_on",
            "target": {"entity_id": targets if len(targets) > 1 else targets[0]},
        })
        return steps

    if action_type == "toggle":
        steps.append({
            "action": "homeassistant.toggle",
            "target": {"entity_id": targets if len(targets) > 1 else targets[0]},
        })
        return steps

    if action_type in _COVER_SERVICE_MAP:
        cover_targets = [eid for eid in targets if eid.startswith("cover.")]
        if not cover_targets:
            return []
        steps.append({
            "action": f"cover.{_COVER_SERVICE_MAP[action_type]}",
            "target": {"entity_id": cover_targets if len(cover_targets) > 1 else cover_targets[0]},
        })
        return steps

    if action_type == "scene":
        scene_targets = [eid for eid in targets if eid.startswith("scene.")]
        if not scene_targets:
            return []
        steps.append({
            "action": "scene.turn_on",
            "target": {"entity_id": scene_targets if len(scene_targets) > 1 else scene_targets[0]},
        })
        return steps

    if action_type == "script":
        script_targets = [eid for eid in targets if eid.startswith("script.")]
        if not script_targets:
            return []
        steps.append({
            "action": "script.turn_on",
            "target": {"entity_id": script_targets if len(script_targets) > 1 else script_targets[0]},
        })
        return steps

    return steps


def build_ha_automation_dict(store, record: dict[str, Any]) -> dict[str, Any]:
    """Build a clean, UI-editable native Home Assistant automation dict."""
    if not isinstance(record, dict):
        raise ValueError("Automation record must be a dict.")

    if record.get("kind"):
        return build_routine(store, record)

    rec_id = _slugify_id(record.get("id") or "")
    ha_id = str(record.get("ha_id") or f"smc_managed_{rec_id}").strip()
    name = str(record.get("name") or rec_id).strip()
    raw_trigger = str(record.get("trigger_entity") or "").strip()
    if not raw_trigger or "." not in raw_trigger:
        raise ValueError("A valid trigger_entity is required.")

    trigger_entity = resolve_to_master(store, raw_trigger)
    trigger_domain = trigger_entity.split(".", 1)[0].lower()
    if trigger_domain not in ("event", "binary_sensor", "button", "input_button"):
        raise ValueError(
            f"Unsupported trigger domain '{trigger_domain}'. "
            "Allowed: event, binary_sensor, button, input_button."
        )

    mode = str(record.get("mode") or "single").strip().lower()
    if mode not in VALID_MODES:
        mode = "single"

    raw_bindings = record.get("bindings") or []
    if not isinstance(raw_bindings, list) or not raw_bindings:
        raise ValueError("At least one press binding is required.")

    conditions: list[dict[str, Any]] = []
    if trigger_domain == "event":
        triggers = [{"trigger": "state", "entity_id": trigger_entity}]
        conditions.append({
            "condition": "template",
            "value_template": (
                "{{ trigger.to_state is not none "
                "and trigger.to_state.state not in ['unavailable', 'unknown', ''] "
                "and (trigger.from_state is none or trigger.from_state.state != trigger.to_state.state) }}"
            ),
        })
        grouped_sequences: dict[str, list[dict[str, Any]]] = {}
        for binding in raw_bindings:
            if not isinstance(binding, dict):
                continue
            press_type = str(binding.get("press_type") or "single_press").strip().lower()
            if press_type not in VALID_PRESS_TYPES:
                raise ValueError(f"Unsupported press_type: {press_type}")
            steps = _build_binding_actions(store, binding)
            if not steps:
                continue
            grouped_sequences.setdefault(press_type, []).extend(steps)

        if not grouped_sequences:
            raise ValueError("No valid actions could be built for the provided bindings.")

        choices: list[dict[str, Any]] = []
        for press_type, seq in grouped_sequences.items():
            choices.append({
                "alias": _PRESS_LABELS.get(press_type, press_type),
                "conditions": [
                    {
                        "condition": "template",
                        "value_template": (
                            f"{{{{ trigger.to_state.attributes.event_type == '{press_type}' }}}}"
                        ),
                    }
                ],
                "sequence": seq,
            })
        actions: list[dict[str, Any]] = [{"choose": choices}]
    elif trigger_domain == "binary_sensor":
        triggers = [{"trigger": "state", "entity_id": trigger_entity, "to": "on"}]
        actions = []
        for binding in raw_bindings:
            if isinstance(binding, dict):
                actions.extend(_build_binding_actions(store, binding))
        if not actions:
            raise ValueError("No valid actions could be built for the provided bindings.")
    else:
        # button / input_button
        triggers = [{"trigger": "state", "entity_id": trigger_entity}]
        conditions.append({
            "condition": "template",
            "value_template": (
                "{{ trigger.to_state is not none "
                "and trigger.to_state.state not in ['unavailable', 'unknown', ''] "
                "and (trigger.from_state is none or trigger.from_state.state != trigger.to_state.state) }}"
            ),
        })
        actions = []
        for binding in raw_bindings:
            if isinstance(binding, dict):
                actions.extend(_build_binding_actions(store, binding))
        if not actions:
            raise ValueError("No valid actions could be built for the provided bindings.")

    return {
        "id": ha_id,
        "alias": name,
        "description": f"[SmartHome Companion] Verwaltet durch Schalter & Taster ({rec_id})",
        "triggers": triggers,
        "conditions": conditions,
        "actions": actions,
        "mode": mode,
    }


TRIGGER_DOMAINS = frozenset({"event", "binary_sensor", "button", "input_button"})
TARGET_DOMAINS = frozenset({"light", "switch", "cover", "fan", "media_player", "scene", "script"})


def get_configured_automation_entity_sets(hass, store) -> dict[str, list[str]]:
    """Return deduplicated, sorted SSOT trigger & target entity ID lists.

    Strictly excludes hidden underlying hybrid transport devices/entities.
    Additionally includes enabled `event.*` and `button.*` entities belonging
    to configured Companion devices or hybrid masters from the HA entity registry.
    """
    if store is None:
        return {"configured_trigger_ids": [], "configured_target_ids": []}

    hidden_dev_ids, hidden_ent_ids = get_hidden_hybrid_ids(store)
    trigger_ids: set[str] = set(
        get_configured_entity_ids(
            store,
            domains=set(TRIGGER_DOMAINS),
            include_groups=True,
            exclude_hidden_hybrids=True,
        )
    )
    target_ids: set[str] = set(
        get_configured_entity_ids(
            store,
            domains=set(TARGET_DOMAINS),
            include_groups=True,
            exclude_hidden_hybrids=True,
        )
    )

    configured_device_ids: set[str] = set()
    devices = (store.get_devices() if hasattr(store, "get_devices") else None) or {}
    for dev_id in devices.keys():
        d_str = str(dev_id or "").strip()
        if d_str and d_str not in hidden_dev_ids and not d_str.startswith("entity:"):
            configured_device_ids.add(d_str)

    hybrids = (store.get_hybrids() if hasattr(store, "get_hybrids") else None) or {}
    for h_cfg in hybrids.values():
        if not isinstance(h_cfg, dict):
            continue
        master_did = str(h_cfg.get("master_device_id") or "").strip()
        if master_did and master_did not in hidden_dev_ids:
            configured_device_ids.add(master_did)

    if hass is not None and configured_device_ids:
        try:
            # pyrefly: ignore [missing-import]
            from homeassistant.helpers import entity_registry as er

            ent_reg = er.async_get(hass)
            entries = getattr(ent_reg, "entities", None)
            if hasattr(entries, "values"):
                for entry in entries.values():
                    if getattr(entry, "disabled_by", None):
                        continue
                    eid = str(getattr(entry, "entity_id", "") or "").strip()
                    if not eid or "." not in eid or eid in hidden_ent_ids:
                        continue
                    dev_id = str(getattr(entry, "device_id", "") or "").strip()
                    if dev_id not in configured_device_ids:
                        continue
                    dom = eid.split(".", 1)[0].lower()
                    if dom in ("event", "button"):
                        trigger_ids.add(eid)
        except Exception:  # noqa: BLE001
            pass

    trigger_ids.difference_update(hidden_ent_ids)
    target_ids.difference_update(hidden_ent_ids)

    return {
        "configured_trigger_ids": sorted(trigger_ids),
        "configured_target_ids": sorted(target_ids),
    }


def _get_automations_yaml_path(hass) -> str:
    return hass.config.path("automations.yaml")


def _read_yaml_sync(path: str) -> list[dict[str, Any]]:
    import yaml  # Lazy import: always installed inside Home Assistant runtime

    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"Expected list in {path}, got {type(raw).__name__}")
    if any(not isinstance(item, dict) for item in raw):
        raise ValueError("Unbekanntes Format in automations.yaml")
    return _Snapshot(raw)


class _Snapshot(list):
    """Keep the original list to detect concurrent HA edits before replacement."""

    def __init__(self, rows):
        super().__init__(rows)
        self.original = copy.deepcopy(rows)


def _patch_text(text, before, after):
    """Splice exactly one managed entry, retaining all unrelated YAML bytes."""
    import yaml
    def dump(rows):
        return yaml.safe_dump(rows, allow_unicode=True, sort_keys=False)

    if not before:
        if text.strip() and yaml.safe_load(text) == []:
            text = text[:yaml.compose(text).start_mark.index]
        result = text + ("\n" if text and not text.endswith("\n") else "") + dump(after)
    else:
        index = next((i for i, pair in enumerate(zip(before, after)) if pair[0] != pair[1]), min(len(before), len(after)))
        if before == after:
            return text
        node = yaml.compose(text)
        if node.flow_style:
            raise ValueError("Bitte automations.yaml als YAML-Blockliste speichern.")
        entries = [t.start_mark.index for t in yaml.scan(text)
                   if isinstance(t, yaml.tokens.BlockEntryToken) and t.start_mark.column == node.start_mark.column]
        if len(entries) != len(before):
            raise ValueError("Einträge in automations.yaml sind nicht eindeutig.")
        start = entries[index] if index < len(entries) else len(text)
        end = entries[index+1] if index+1 < len(entries) else len(text)
        # Keep blank lines and comments introducing the next rule.
        while end > start:
            line = text.rfind("\n", start, end-1)+1
            if line <= start or text[line:end].strip() and not text[line:end].lstrip().startswith("#"):
                break
            end = line
        replace = "" if len(after)<len(before) else dump([after[index]])
        result = text[:start] + ("\n" if start and text[start-1] != "\n" else "") + replace + text[end:]
    if (yaml.safe_load(result) or []) != after:
        raise ValueError("Änderung nicht eindeutig. Datei unverändert.")
    return result


def _write_yaml_sync(path: str, automations: list[dict[str, Any]]) -> None:
    import yaml  # Lazy import: always installed inside Home Assistant runtime

    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    from pathlib import Path
    old = Path(path).read_bytes() if os.path.exists(path) else b""
    text = old.decode("utf-8")
    before = getattr(automations, "original", [])
    if (yaml.safe_load(text) or []) != before:
        raise ValueError("Automationen wurden zwischenzeitlich geändert. Bitte neu laden.")
    rendered = _patch_text(text, before, automations)
    fd, tmp_path = tempfile.mkstemp(prefix=".automations_", suffix=".yaml", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        if (Path(path).read_bytes() if os.path.exists(path) else b"") != old:
            raise ValueError("Datei geändert. Bitte neu laden.")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


async def async_read_ha_automations(hass) -> list[dict[str, Any]]:
    path = _get_automations_yaml_path(hass)
    return await hass.async_add_executor_job(_read_yaml_sync, path)


async def async_write_ha_automations(hass, automations: list[dict[str, Any]]) -> None:
    path = _get_automations_yaml_path(hass)
    await hass.async_add_executor_job(_write_yaml_sync, path, automations)


async def async_reload_ha_automations(hass) -> None:
    if hass.services.has_service("automation", "reload"):
        await hass.services.async_call("automation", "reload", {}, blocking=True)


def _find_by_id(automations: list[dict[str, Any]], ha_id: str) -> tuple[int, dict[str, Any] | None]:
    target = str(ha_id)
    for idx, item in enumerate(automations):
        if isinstance(item, dict) and str(item.get("id") or "") == target:
            return idx, item
    return -1, None


async def async_check_drift(
    hass,
    store,
    record: dict[str, Any],
    ha_automations: list[dict[str, Any]] | None = None,
) -> str:
    """Return `'clean'`, `'modified'`, or `'missing'` for a managed automation record."""
    if not isinstance(record, dict):
        return "missing"
    ha_id = str(record.get("ha_id") or "")
    expected_hash = str(record.get("generated_hash") or "")
    if not ha_id:
        return "missing"
    if ha_automations is None:
        ha_automations = await async_read_ha_automations(hass)
    _, current = _find_by_id(ha_automations, ha_id)
    if current is None:
        return "missing"
    actual_hash = compute_automation_hash(current)
    if not expected_hash:
        return "modified"
    return "clean" if actual_hash == expected_hash else "modified"


async def async_list_managed_automations(hass, store) -> list[dict[str, Any]]:
    """Return all managed automation records enriched with live `drift_status`."""
    records = store.get_managed_automations() or {}
    if not records:
        return []
    try:
        ha_automations = await async_read_ha_automations(hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Could not read automations.yaml for drift check: %s", err)
        ha_automations = []

    out: list[dict[str, Any]] = []
    for rec_id, rec in records.items():
        if not isinstance(rec, dict):
            continue
        item = copy.deepcopy(rec)
        item["id"] = str(item.get("id") or rec_id)
        item["drift_status"] = await async_check_drift(hass, store, item, ha_automations=ha_automations)
        out.append(item)
    out.sort(key=lambda r: str(r.get("name") or r.get("id") or "").lower())
    return out


def _serialized(fn):
    async def run(hass, store, *args, **kwargs):
        if not hasattr(store, "_routine_lock"):
            store._routine_lock = asyncio.Lock()
        async with store._routine_lock:
            return await fn(hass, store, *args, **kwargs)
    return run


@_serialized
async def async_upsert_managed_automation(
    hass,
    store,
    payload: dict[str, Any],
    *,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    """Create or update a managed automation, guarding against clobbering manual HA edits."""
    if not isinstance(payload, dict):
        raise ValueError("Automation payload must be a dict.")

    if payload.get("kind") == "button":
        btn_inputs = payload.get("inputs")
        if not isinstance(btn_inputs, dict):
            raise ValueError("Angaben zur Taster-Automatisierung fehlen.")
        payload = {
            **payload,
            **{k: btn_inputs.get(k) for k in ("trigger_entity", "bindings")},
            "kind": None,
        }
    records = dict(store.get_managed_automations() or {})
    raw_id = payload.get("id")
    if raw_id and str(raw_id).strip():
        rec_id = _slugify_id(str(raw_id))
    else:
        rec_id = _slugify_id(f"{payload.get('name', 'btn')}_{uuid4().hex}")

    existing = records.get(rec_id)
    ha_automations = await async_read_ha_automations(hass)

    if isinstance(existing, dict):
        drift = await async_check_drift(hass, store, existing, ha_automations=ha_automations)
        if drift == "modified" and not force_overwrite:
            return {
                "saved": False,
                "requires_confirmation": True,
                "drift_status": "modified",
                "id": rec_id,
                "ha_id": existing.get("ha_id"),
            }

    ha_id = (
        str(existing.get("ha_id"))
        if isinstance(existing, dict) and existing.get("ha_id")
        else f"smc_managed_{rec_id}"
    )

    if not existing and _find_by_id(ha_automations, ha_id)[0] >= 0:
        raise ValueError("Diese ID ist bereits vergeben.")
    if payload.get("kind"):
        template = (await hass.async_add_executor_job(catalog)).get(payload["kind"])
        if not template or template.get("native"):
            raise ValueError("Unbekannte Automatisierung")
        if not isinstance(payload.get("inputs"), dict):
            raise ValueError("Angaben zur Automatisierung fehlen.")
    clean_bindings: list[dict[str, Any]] = []
    for b in payload.get("bindings") or []:
        if not isinstance(b, dict):
            continue
        targets = _normalize_targets(store, b.get("targets") or b.get("target_entity_ids"))
        entry: dict[str, Any] = {
            "press_type": str(b.get("press_type") or "single_press").strip().lower(),
            "action": str(b.get("action") or "toggle").strip().lower(),
            "targets": targets,
        }
        if b.get("brightness_pct") is not None:
            try:
                b_val = int(round(float(b["brightness_pct"])))
                if 1 <= b_val <= 100:
                    entry["brightness_pct"] = b_val
            except (TypeError, ValueError):
                pass
        clean_bindings.append(entry)

    record_spec: dict[str, Any] = {
        "id": rec_id,
        "ha_id": ha_id,
        "name": str(payload.get("name") or rec_id).strip(),
        "trigger_entity": resolve_to_master(store, str(payload.get("trigger_entity") or "").strip()),
        "mode": str(payload.get("mode") or "single").strip().lower(),
        "bindings": clean_bindings,
        "updated_at": datetime.now().astimezone().isoformat(),
    }
    if payload.get("kind"):
        record_spec.update(kind=payload["kind"], inputs=copy.deepcopy(payload["inputs"]))
    if record_spec["mode"] not in VALID_MODES:
        record_spec["mode"] = "single"

    ha_auto = build_ha_automation_dict(store, record_spec)
    gen_hash = compute_automation_hash(ha_auto)
    record_spec["generated_hash"] = gen_hash

    idx, _ = _find_by_id(ha_automations, ha_id)
    if idx >= 0:
        ha_automations[idx] = ha_auto
    else:
        ha_automations.append(ha_auto)

    prev_records = copy.deepcopy(records)
    records[rec_id] = record_spec
    if not await store.save_managed_automations(records):
        raise RuntimeError("Failed to save managed_automations store.")
    try:
        await async_write_ha_automations(hass, ha_automations)
    except Exception:
        await store.save_managed_automations(prev_records)
        raise
    await async_reload_ha_automations(hass)

    result_record = copy.deepcopy(record_spec)
    result_record["drift_status"] = "clean"
    return {"saved": True, "drift_status": "clean", "record": result_record}


@_serialized
async def async_reset_managed_automation(
    hass,
    store,
    rec_id: str,
    *,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    """Regenerate a managed automation from its stored spec and restore it in HA YAML."""
    records = dict(store.get_managed_automations() or {})
    existing = records.get(rec_id)
    if not isinstance(existing, dict):
        return {"reset": False, "error": "not_found", "id": rec_id}

    ha_automations = await async_read_ha_automations(hass)
    drift = await async_check_drift(hass, store, existing, ha_automations=ha_automations)
    if drift == "modified" and not force_overwrite:
        return {
            "reset": False,
            "requires_confirmation": True,
            "drift_status": "modified",
            "id": rec_id,
            "ha_id": existing.get("ha_id"),
        }

    if existing.get("kind"):
        await hass.async_add_executor_job(catalog)
    ha_auto = build_ha_automation_dict(store, existing)
    gen_hash = compute_automation_hash(ha_auto)

    idx, _ = _find_by_id(ha_automations, ha_auto["id"])
    if idx >= 0:
        ha_automations[idx] = ha_auto
    else:
        ha_automations.append(ha_auto)

    updated = copy.deepcopy(existing)
    updated["ha_id"] = ha_auto["id"]
    updated["generated_hash"] = gen_hash
    updated["updated_at"] = datetime.now().astimezone().isoformat()
    prev_records = copy.deepcopy(records)
    records[rec_id] = updated
    if not await store.save_managed_automations(records):
        raise RuntimeError("Failed to persist reset managed automation.")
    try:
        await async_write_ha_automations(hass, ha_automations)
    except Exception:
        await store.save_managed_automations(prev_records)
        raise
    await async_reload_ha_automations(hass)

    result_record = copy.deepcopy(updated)
    result_record["drift_status"] = "clean"
    return {"reset": True, "drift_status": "clean", "record": result_record}


@_serialized
async def async_delete_managed_automation(hass, store, rec_id: str) -> dict[str, Any]:
    """Delete a managed automation from both `automations.yaml` and CompanionStore."""
    prev_records = copy.deepcopy(store.get_managed_automations() or {})
    records = dict(prev_records)
    existing = records.pop(rec_id, None)
    if existing is None:
        return {"deleted": False, "error": "not_found", "id": rec_id}

    if not await store.save_managed_automations(records):
        raise RuntimeError("Die Änderung konnte nicht gespeichert werden.")

    ha_id = str(existing.get("ha_id") or "")
    if ha_id:
        ha_automations = await async_read_ha_automations(hass)
        idx, _ = _find_by_id(ha_automations, ha_id)
        if idx >= 0:
            ha_automations.pop(idx)
            try:
                await async_write_ha_automations(hass, ha_automations)
            except Exception:
                await store.save_managed_automations(prev_records)
                raise
            await async_reload_ha_automations(hass)

    return {"deleted": True, "id": rec_id, "ha_id": ha_id}
