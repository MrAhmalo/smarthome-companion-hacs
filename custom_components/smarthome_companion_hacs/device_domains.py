"""Resolve configured relay channels without changing hardware registry IDs."""


RELAY_PREFIX = "companion_relay_"
CATEGORY_DOMAINS = {
    "leuchte": "light", "steckdose": "switch", "outlet": "switch",
    "schalter": "switch", "pumpe": "switch", "jalousie": "cover",
    "wasserventil": "valve", "fernseher": "media_player", "medien": "media_player",
    "klima": "climate", "bewegungsmelder": "binary_sensor", "rauchmelder": "binary_sensor",
    "bodenmessgeraet": "sensor", "raummessgeraet": "sensor", "solar": "sensor",
    "kamera": "camera", "alarmanlage": "alarm_control_panel", "wetter": "weather",
    "kalender": "calendar", "szene": "scene",
}
POWER_DOMAINS = {"switch", "light", "input_boolean", "fan"}
TARGETS = {"light", "switch", "valve", "cover", "media_player"}


def target_domain(category, source, categories=None):
    domain = source.partition(".")[0]
    if category == "szene" and domain == "script":
        return domain
    custom = (categories or {}).get(category) or {}
    return custom.get("domain") or CATEGORY_DOMAINS.get(category, category or domain)


def incompatible_channel(entities, category, categories):
    """Report unsupported conversions before writing the configuration."""
    channels = entities.get("sub_entities") or {entities.get("primary"): {}}
    for source, channel in channels.items():
        if not source or not isinstance(channel, dict) or not channel.get("enabled", True):
            continue
        target = target_domain(channel.get("category") or category, source, categories)
        domain = source.partition(".")[0]
        if target == domain or (domain in POWER_DOMAINS and target in TARGETS):
            continue
        if target in CATEGORY_DOMAINS.values() or target == "script":
            return source, target
    return None


def relay_key(source, row, target):
    return f"{RELAY_PREFIX}{target}_" + (row.id if row else source)


def effective_id(registry, source, category, platform, categories=None):
    domain = source.partition(".")[0]
    target = target_domain(category, source, categories)
    if domain == target or domain not in POWER_DOMAINS or target not in TARGETS:
        return source
    key = relay_key(source, registry.async_get(source), target)
    entity_id = registry.async_get_entity_id(target, platform, key)
    row = registry.async_get(entity_id) if entity_id else None
    return entity_id if row and not row.disabled_by else source


def configured_relays(store, registry, target):
    hidden_devices, hidden_entities = store.get_hidden_hybrid_ids()
    categories = store.get_categories()
    sources = {
        (e.domain, e.unique_id): e for e in registry.entities.values()
        if e.domain in POWER_DOMAINS and e.unique_id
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
            if not isinstance(source, str) or target_domain(category, source, categories) != target:
                continue
            domain = source.partition(".")[0]
            if domain not in POWER_DOMAINS or domain == target:
                continue
            row = registry.async_get(source)
            uid = channel.get("unique_id")
            if uid and (not row or row.unique_id != uid):
                row = sources.get((domain, uid))
                if not row:
                    continue
            if row and row.unique_id and row.platform == "smarthome_companion_hacs" and row.unique_id.startswith(RELAY_PREFIX):
                continue
            if row:
                source = row.entity_id
            if source in hidden_entities:
                continue
            key = relay_key(source, row, target)
            name = channel.get("custom_name") or cfg.get("custom_name") or channel.get("name")
            area = channel.get("area_id") or cfg.get("area_id") or (row.area_id if row else None)
            yield key, (source, name or source.split(".", 1)[1], area)
