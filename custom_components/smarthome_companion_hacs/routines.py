"""Companion routines. Expand the supplied templates locally into native HA rules."""

import asyncio
import json
import re
from functools import lru_cache
from pathlib import Path

from .const import DOMAIN
from .device_domains import effective_id


@lru_cache(maxsize=1)
def catalog():
    return json.loads(
        (Path(__file__).parent / "frontend" / "routines.json").read_text(
            encoding="utf-8"
        )
    )


def _expand(node, values):
    if isinstance(node, list):
        return [_expand(item, values) for item in node]
    if isinstance(node, dict):
        if "$input" in node:
            return values[node["$input"]]
        return {key: _expand(val, values) for key, val in node.items()}
    return node


def _signal_trigger(signal):
    kind = signal.get("kind")
    if kind == "mqtt":
        topic = signal["topic"]
        if not topic.startswith("zigbee2mqtt/") or any(c in topic for c in "#+"):
            raise ValueError("Ungültiges Zigbee2MQTT-Gerät")
        trigger = {"platform": "mqtt", "topic": topic, "payload": signal["command"]}
        if not topic.endswith("/action"):
            trigger["value_template"] = "{{ value_json.action | default('') }}"
        return trigger
    if kind not in ("zha_event", "shelly.click"):
        raise ValueError("Bitte die Taste erneut anlernen.")
    data = signal["data"]
    if not data.get("device_id") or not (data.get("command") or data.get("click_type")):
        raise ValueError("Tastendruck unvollständig")
    return {"platform": "event", "event_type": kind, "event_data": data}


def _steps(store, bindings):
    from .managed_automations import _build_binding_actions

    steps = []
    for binding in bindings:
        result = _build_binding_actions(store, binding)
        if not result:
            raise ValueError("Wähle ein passendes Ziel für die Aktion.")
        steps.extend(result)
    return steps


def build_routine(store, record):
    kind = record["kind"]
    definition = catalog()[kind]
    values = {}
    for field in definition["fields"]:
        key, typ = field["key"], field["type"]
        value = record["inputs"].get(key, field.get("default"))
        if kind == "shelly" and "_" in key:
            side = key.partition("_")[0]
            if side in ("left", "right"):
                source = values.get("shelly_input_" + side)
                if values["inputs"] not in (side, "both") or (
                    source
                    and not source.startswith("event.")
                    and key.endswith(("_double", "_long"))
                ):
                    value = field.get("default")
        if (field.get("required") and not value) or (
            typ in ("time", "number")
            and field.get("default") is not None
            and value is None
        ):
            raise ValueError(f"Bitte „{field['label']}“ ausfüllen.")
        if field.get("multiple") and not isinstance(value, list):
            raise ValueError(f"Bitte für „{field['label']}“ eine Liste auswählen.")
        if typ == "select":
            choices = value if field.get("multiple") else [value]
            if any(choice not in field["options"] for choice in choices):
                raise ValueError(f"Ungültige Auswahl für „{field['label']}“.")
        if typ == "time" and value is not None:
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", value):
                raise ValueError("Ungültige Uhrzeit")
            if len(value) == 5:
                value += ":00"
        if typ == "number" and value is not None:
            if (
                isinstance(value, bool)
                or not isinstance(value, (float, int))
                or not field["min"] <= value <= field["max"]
            ):
                raise ValueError(f"Wert außerhalb des Bereichs für „{field['label']}“.")
            if key.endswith("_offset") or key == "manual_override_duration":
                minutes = int(value)
                if kind == "light":
                    value = (
                        "-" if minutes < 0 else ""
                    ) + f"{abs(minutes) // 60:02}:{abs(minutes) % 60:02}:00"
                else:
                    value = {"hours": 0, "minutes": minutes, "seconds": 0}
        if typ == "target":
            value = {"entity_id": value or []}
        if typ == "action":
            value = _steps(store, value or [])
        if typ == "condition":
            for condition in value or []:
                if not isinstance(condition, dict) or not condition.get("entity"):
                    raise ValueError("Für jede Bedingung ein Gerät auswählen.")
                domain = condition["entity"].partition(".")[0]
                states = {"on", "off"}
                if domain in ("person", "device_tracker"):
                    states = {"home", "not_home"}
                elif domain == "sun":
                    states = {"above_horizon", "below_horizon"}
                if condition.get("state") not in states:
                    raise ValueError("Der Zustand passt nicht zur gewählten Bedingung.")
            value = [
                {"condition": "state", "entity_id": c["entity"], "state": c["state"]}
                for c in value or []
            ]
        values[key] = value

    body = _expand(definition.get("body"), values)
    if kind == "button":
        raise ValueError("Taster-Automatisierungen werden über build_ha_automation_dict erzeugt.")
    if kind == "learn":
        body = {
            "mode": "restart",
            "trigger": [_signal_trigger(values["signal"])],
            "action": values["actions"],
        }
    elif kind == "shelly":
        sides = ["left", "right"] if values["inputs"] == "both" else [values["inputs"]]
        body["triggers"] = [t for t in body["triggers"] if t["id"] in sides]
        if (
            len(sides) == 2
            and values["shelly_input_left"]
            and values["shelly_input_left"] == values["shelly_input_right"]
        ):
            raise ValueError("Für beide Eingänge verschiedene Taster auswählen.")
        for trigger in body["triggers"]:
            side = trigger["id"]
            entity = trigger["entity_id"]
            if not entity:
                raise ValueError("Für jeden Eingang einen Taster auswählen.")
            presses = ["single", "double", "long"]
            if not entity.startswith("event."):
                # State inputs only report an edge, not a double or long click.
                push = values[side + "_click_type"] == "push"
                trigger.pop("not_from")
                trigger["from"] = "off" if push else "on"
                trigger["to"] = "on" if push else "off"
                presses = ["single"]
            modes = {values[side + "_mode_" + k] for k in presses}
            if (
                modes & {"cycle_dim", "hold_dim"}
                and not values[side + "_lights"]["entity_id"]
            ):
                raise ValueError("Zum Dimmen mindestens eine Lampe auswählen.")
            for press in presses:
                if (
                    values[side + "_mode_" + press] == "custom"
                    and not values[side + "_custom_action_" + press]
                ):
                    raise ValueError("Für die eigene Belegung eine Aktion hinzufügen.")
            if "room_kill" in modes and not values[side + "_area"]:
                raise ValueError(
                    "Zum Ausschalten eines Raums bitte den Raum auswählen."
                )
            if "label_toggle" in modes and not values[side + "_label"]:
                raise ValueError("Zum Umschalten bitte ein Label auswählen.")
            if "smart_toggle" in modes and not any(
                values[side + k]["entity_id"] for k in ("_lights", "_switches")
            ):
                raise ValueError("Bitte Lichter oder Schalter auswählen.")
    elif kind == "aqara" and not any(
        v for k, v in values.items() if k.startswith("button_")
    ):
        raise ValueError("Bitte mindestens eine Taste belegen.")
    elif kind == "night" and not (
        values["target_entities"]["entity_id"]
        or values["target_areas"]
        or values["target_floors"]
    ):
        raise ValueError("Bitte Etage, Raum oder Geräte auswählen.")
    elif kind == "blinds":
        if not values["solar_intensity_sensor"]:
            body["trigger"] = [t for t in body["trigger"] if t["id"] != "solar_change"]
        if (
            values["heat_protection_enabled"]
            and values["heat_protection_only_when_away"]
            and not values["heat_presence_entity"]
        ):
            raise ValueError(
                "Für den Hitzeschutz bei Abwesenheit einen Anwesenheitssensor auswählen."
            )
        if (
            values["simulation_enabled"]
            and values["random_min_minutes"] > values["random_max_minutes"]
        ):
            raise ValueError("Der kleinste Zeitversatz ist größer als der größte.")
    elif kind == "light":
        if (
            not any(values[k] for k in values if k.startswith("enable_fixed"))
            and values["sunrise_state"] == values["sunset_state"] == "none"
        ):
            raise ValueError("Bitte eine Schaltzeit oder einen Sonnenstand aktivieren.")
        for slot, suffix in [(1, ""), (2, "_2")]:
            enabled = any(
                values["enable_fixed_" + action + suffix] for action in ("on", "off")
            )
            if enabled and not values[f"days_slot_{slot}"]:
                raise ValueError(
                    f"Für Zeitplan {slot} mindestens einen Wochentag auswählen."
                )
        if (values["brightness"] or values["color"]) and not any(
            eid.startswith("light.") for eid in values["target_entity"]
        ):
            raise ValueError("Für Helligkeit oder Farbe eine Lampe auswählen.")
        for branch in body["action"][-1]["choose"]:
            seq = branch["sequence"]
            seq[0] = {"condition": "and", "conditions": seq[0]["condition"]}
            on = seq[1]["service"].endswith("turn_on")
            action = {
                "action": "turn_on" if on else "turn_off",
                "targets": values["target_entity"],
            }
            if on and values["brightness"]:
                action["brightness_pct"] = values["brightness"]
            steps = _steps(store, [action])
            if on and values["color"]:
                raw_hex = values["color"]
                if not isinstance(raw_hex, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", raw_hex.strip()):
                    raise ValueError("Ungültige Lichtfarbe (Format #RRGGBB erwartet).")
                color = bytes.fromhex(raw_hex.strip().lstrip("#"))
                lights = [e for e in values["target_entity"] if e.startswith("light.")]
                if len(color) != 3 or not lights:
                    raise ValueError("Für die Lichtfarbe bitte eine Farblampe wählen.")
                data = {"rgb_color": list(color)}
                if values["brightness"]:
                    data["brightness_pct"] = values["brightness"]
                steps = [
                    {
                        "action": "light.turn_on",
                        "target": {"entity_id": lights},
                        "data": data,
                    }
                ]
                others = [e for e in values["target_entity"] if e not in lights]
                if others:
                    steps.extend(_steps(store, [dict(action, targets=others)]))
            seq[1:2] = steps
    return {"id": record["ha_id"], "alias": record["name"], **body}


async def learn_signal(hass, protocol):
    """Observe one button event only. Always release listeners, including on timeout."""
    from homeassistant.core import callback

    result = asyncio.get_running_loop().create_future()
    if protocol == "mqtt":
        from homeassistant.components import mqtt

        @callback
        def receive(msg):
            if msg.retain or result.done():
                return
            try:
                raw_payload = msg.payload.decode("utf-8") if isinstance(msg.payload, (bytes, bytearray)) else msg.payload
                cmd = (
                    raw_payload
                    if msg.topic.endswith("/action")
                    else json.loads(raw_payload).get("action")
                )
            except (ValueError, AttributeError, UnicodeDecodeError):
                return
            if cmd and isinstance(cmd, str):
                result.set_result({"kind": "mqtt", "topic": msg.topic, "command": cmd})

        unsubscribe = await mqtt.async_subscribe(hass, "zigbee2mqtt/#", receive)
    else:
        if protocol not in ("zha_event", "shelly.click"):
            raise ValueError("Unbekannter Funkstandard")

        @callback
        def receive(event):
            data = {
                k: event.data[k]
                for k in (
                    "device_id",
                    "endpoint_id",
                    "cluster_id",
                    "command",
                    "channel",
                    "click_type",
                )
                if k in event.data
            }
            if (
                result.done()
                or not data.get("device_id")
                or not (data.get("command") or data.get("click_type"))
            ):
                return
            if protocol == "shelly.click" and data.get("click_type") in (
                "btn_up",
                "btn_down",
            ):
                return
            if data.get("command") in (
                "attribute_updated",
                "checkin",
                "report_attributes",
            ):
                return
            result.set_result({"kind": protocol, "data": data})

        unsubscribe = hass.bus.async_listen(protocol, receive)
    try:
        return await asyncio.wait_for(result, 15)
    except TimeoutError:
        raise ValueError("Keine Taste erkannt. Bitte erneut versuchen.") from None
    finally:
        unsubscribe()


def native_settings(store):
    """Project existing manager settings without duplicating them in automations.yaml."""
    records = []
    adaptive = store.get_adaptive_light_config()
    if adaptive:
        records.append(
            {
                "id": "native:adaptive",
                "kind": "native_adaptive",
                "name": "Adaptives Licht",
                "inputs": adaptive,
            }
        )
    for eid, cfg in store.get_blinds().items():
        if eid.startswith("cover.") and isinstance(cfg, dict):
            records.append(
                {
                    "id": "native:" + eid,
                    "kind": "native_blinds",
                    "subject": eid,
                    "inputs": cfg,
                }
            )
    return records


async def overview(hass, store, items, entity_sets):
    from homeassistant.helpers import (
        area_registry,
        device_registry,
        entity_registry,
        floor_registry,
        label_registry,
    )

    definitions = await hass.async_add_executor_job(catalog)
    areas = area_registry.async_get(hass)
    devices = device_registry.async_get(hass)
    entities = entity_registry.async_get(hass)
    hidden_devices, hidden_entities = store.get_hidden_hybrid_ids()
    choices = {
        "area": {a.id: a.name for a in areas.async_list_areas()},
        "floor": {
            f.floor_id: f.name
            for f in floor_registry.async_get(hass).async_list_floors()
        },
        "label": {
            l.label_id: l.name
            for l in label_registry.async_get(hass).async_list_labels()
        },
        "device": {
            d.id: d.name_by_user or d.name or d.id
            for d in devices.devices.values()
            if d.id not in hidden_devices
            and any(dom == "zha" for dom, _ in d.identifiers)
        },
    }
    active = {
        str(s.attributes.get("id")): s for s in hass.states.async_all("automation")
    }
    related = {}
    targets = set(entity_sets["configured_target_ids"])
    categories = store.get_categories()
    for device_id, cfg in store.get_devices().items():
        e = cfg.get("entities") or {}
        channels = e.get("sub_entities") or {}
        for eid in [e.get("primary"), *channels]:
            if not eid or eid in hidden_entities or device_id in hidden_devices:
                continue
            channel = channels.get(eid) or {}
            if not channel.get("enabled", True):
                targets.discard(eid)
                continue
            category = channel.get("category") or cfg.get("category")
            target = effective_id(entities, eid, category, DOMAIN, categories)
            related[target] = related[eid] = device_id
            if target != eid:
                targets.discard(eid)
                targets.add(target)
    for group_id in store.get_groups():
        for domain in ("cover", "light", "switch"):
            uid = f"smarthome_companion_group_{domain}_{group_id}"
            eid = entities.async_get_entity_id(domain, DOMAIN, uid)
            entry = entities.async_get(eid) if eid else None
            if eid and entry is not None and not entry.disabled_by:
                targets.add(eid)
    entity_sets["configured_target_ids"] = sorted(targets - hidden_entities)

    def strings(value):
        if isinstance(value, dict):
            for part in value.values():
                yield from strings(part)
        elif isinstance(value, list):
            for part in value:
                yield from strings(part)
        elif isinstance(value, str):
            yield value

    # Resolve rooms and labels once per list request, including inherited areas.
    by_label, by_area, entity_devices, entity_areas = {}, {}, {}, {}
    for entry in entities.entities.values():
        if entry.entity_id in hidden_entities or (entry.device_id and entry.device_id in hidden_devices):
            continue
        dev = devices.async_get(entry.device_id) if entry.device_id else None
        area = entry.area_id or (dev.area_id if dev else None)
        if entry.device_id:
            entity_devices[entry.entity_id] = entry.device_id
        if area:
            entity_areas[entry.entity_id] = area
            if entry.domain in ("switch", "light"):
                by_area.setdefault(area, set()).add(entry.entity_id)
        for label in entry.labels or []:
            by_label.setdefault(label, set()).add(entry.entity_id)

    native = native_settings(store)
    for item in items:
        if not item.get("kind"):
            item.update(
                kind="button",
                inputs={
                    "trigger_entity": item.get("trigger_entity"),
                    "bindings": item.get("bindings", []),
                },
            )
    for item in items + native:
        state = active.get(item.get("ha_id"))
        if state and item.get("ha_id"):
            item.update(automation_entity=state.entity_id, enabled=state.state == "on")
        values = item.get("inputs") or {}
        if item.get("kind") == "shelly":
            side = values.get("inputs")
            if side in ("left", "right"):
                other = "left" if side == "right" else "right"
                values = {
                    k: v
                    for k, v in values.items()
                    if not k.startswith(other + "_") and k != "shelly_input_" + other
                }
        refs = set(
            strings(
                [
                    values,
                    item.get("bindings"),
                    item.get("trigger_entity"),
                    item.get("subject"),
                ]
            )
        )
        if item.get("subject"):
            cover = hass.states.get(item["subject"])
            item["name"] = cover.name if cover else item["subject"]
        if item.get("kind") == "native_adaptive":
            refs.clear()
            manager = (hass.data.get(DOMAIN) or {}).get("adaptive_light_manager")
            if manager:
                refs.update(manager._get_adaptive_entities(values))
        labels = {
            values.get("target_label"),
            values.get("left_label"),
            values.get("right_label"),
        } - {None, ""}
        excluded = set(values.get("exclude_entities") or [])
        zone_ids = set(values.get("target_areas") or [])
        zone_ids.update(
            a.id
            for a in areas.async_list_areas()
            if a.floor_id in (values.get("target_floors") or [])
        )
        zone_ids.update(
            a for a in (values.get("left_area"), values.get("right_area")) if a
        )
        device_ids = {d for d in refs if d in devices.devices}
        signal = values.get("signal") or {}
        if signal.get("kind") == "mqtt":
            name = signal["topic"].removeprefix("zigbee2mqtt/").removesuffix("/action")
            matches = [
                d.id
                for d in devices.devices.values()
                if name in (d.name, d.name_by_user)
                and any(dom == "mqtt" for dom, _ in d.identifiers)
            ]
            if len(matches) == 1:
                device_ids.add(matches[0])
        room_ids = set(zone_ids)
        for did in device_ids:
            if devices.devices[did].area_id:
                room_ids.add(devices.devices[did].area_id)
        for label in labels:
            refs.update(by_label.get(label, ()))
        for zone in zone_ids:
            refs.update(by_area.get(zone, ()))
        refs.difference_update(excluded)
        for eid in refs:
            if eid in entity_devices:
                device_ids.add(entity_devices[eid])
            if eid in entity_areas:
                room_ids.add(entity_areas[eid])
        device_ids.update(related[eid] for eid in refs if eid in related)
        item.update(
            device_ids=sorted(device_ids),
            area_ids=sorted(room_ids),
            entity_ids=sorted(e for e in refs if "." in e and hass.states.get(e)),
        )
    return {
        "templates": {
            k: {p: v for p, v in t.items() if p not in ("body", "source")}
            for k, t in definitions.items()
        },
        "choices": choices,
        "native": native,
        "device_names": {
            d.id: d.name_by_user or d.name
            for d in devices.devices.values()
            if d.id not in hidden_devices
        },
    }
