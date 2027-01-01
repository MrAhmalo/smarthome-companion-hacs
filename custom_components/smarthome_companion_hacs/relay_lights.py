"""Resolve configured relay channels without changing hardware registry IDs."""


RELAY_PREFIX = "companion_relay_light_"


def relay_key(source, row):
    return RELAY_PREFIX + (row.id if row else source)


def light_for_switch(registry, source, platform):
    if not source.startswith("switch."):
        return source
    key = relay_key(source, registry.async_get(source))
    entity_id = registry.async_get_entity_id("light", platform, key)
    row = registry.async_get(entity_id) if entity_id else None
    return entity_id if row and not row.disabled_by else source


def configured_relays(store, registry):
    hidden_devices, hidden_entities = store.get_hidden_hybrid_ids()
    switches = {
        e.unique_id: e for e in registry.entities.values()
        if e.entity_id.startswith("switch.") and e.unique_id
    }
    for device_id, cfg in store.get_devices().items():
        if device_id in hidden_devices:
            continue
        entities = cfg.get("entities") or {}
        channels = entities.get("sub_entities") or {}
        if not channels:
            primary = entities.get("primary") or device_id.removeprefix("entity:")
            channels = {primary: {"unique_id": entities.get("primary_unique_id")}}
        for source, channel in channels.items():
            if not isinstance(channel, dict) or not channel.get("enabled", True):
                continue
            category = channel.get("category") or cfg.get("category")
            if not isinstance(source, str) or category not in ("leuchte", "light") or not source.startswith("switch."):
                continue
            row = registry.async_get(source)
            uid = channel.get("unique_id")
            if uid and (not row or row.unique_id != uid):
                row = switches.get(uid)
                if not row:
                    continue
            if row:
                source = row.entity_id
            if source in hidden_entities:
                continue
            key = relay_key(source, row)
            name = channel.get("custom_name") or cfg.get("custom_name") or channel.get("name")
            area = channel.get("area_id") or cfg.get("area_id") or (row.area_id if row else None)
            yield key, (source, name or source.split(".", 1)[1], area)
