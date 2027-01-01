"""Central Single-Source-of-Truth entity & hybrid resolver for SmartHome Companion."""
from __future__ import annotations

from collections.abc import Iterable


def get_hidden_hybrid_ids(store) -> tuple[set[str], set[str]]:
    """Return `(hidden_device_ids, hidden_entity_ids)` for underlying hybrid transports."""
    if store is None or not hasattr(store, "get_hidden_hybrid_ids"):
        return set(), set()
    raw = store.get_hidden_hybrid_ids()
    if isinstance(raw, tuple) and len(raw) == 2:
        dev_ids, ent_ids = raw
        return (
            set(str(d) for d in dev_ids if d),
            set(str(e) for e in ent_ids if e),
        )
    return set(), set()


def _matches_domain(entity_id: str, domains: set[str] | None) -> bool:
    if not entity_id or "." not in entity_id:
        return False
    if domains is None:
        return True
    return entity_id.split(".", 1)[0].lower() in domains


def _matches_category(category: str | None, categories: set[str] | None) -> bool:
    if categories is None:
        return True
    if not category:
        return False
    return str(category).strip().lower() in categories


def _build_underlying_to_master_map(store) -> dict[str, str]:
    """Map every underlying hybrid transport entity_id to its hybrid master_entity_id."""
    mapping: dict[str, str] = {}
    if store is None or not hasattr(store, "get_hybrids"):
        return mapping
    hybrids = store.get_hybrids() or {}
    for h_cfg in hybrids.values():
        if not isinstance(h_cfg, dict):
            continue
        for key in ("channels", "sensors"):
            for item in h_cfg.get(key) or []:
                if not isinstance(item, dict):
                    continue
                master_eid = item.get("master_entity_id")
                if not master_eid:
                    continue
                master_str = str(master_eid)
                for src in (item.get("sources") or {}).values():
                    if isinstance(src, dict) and src.get("entity_id"):
                        mapping[str(src["entity_id"])] = master_str
        for ev in h_cfg.get("events") or []:
            if not isinstance(ev, dict):
                continue
            master_eid = ev.get("master_entity_id")
            if not master_eid:
                continue
            master_str = str(master_eid)
            for src in ev.get("sources") or []:
                if isinstance(src, dict) and src.get("entity_id"):
                    mapping[str(src["entity_id"])] = master_str
    return mapping


def resolve_to_master(store, entity_id: str) -> str:
    """Resolve an underlying hybrid entity_id to its master entity_id if paired."""
    if not entity_id:
        return entity_id
    eid = str(entity_id)
    mapping = _build_underlying_to_master_map(store)
    return mapping.get(eid, eid)


def filter_visible_entities(store, entity_ids: Iterable[str]) -> list[str]:
    """Map underlying hybrid IDs to masters, drop hidden transport IDs, preserve order."""
    _, hidden_ent_ids = get_hidden_hybrid_ids(store)
    mapping = _build_underlying_to_master_map(store)
    seen: set[str] = set()
    result: list[str] = []
    for raw_eid in entity_ids or ():
        if not raw_eid:
            continue
        eid = str(raw_eid)
        resolved = mapping.get(eid, eid)
        if resolved in hidden_ent_ids and resolved not in mapping.values():
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(resolved)
    return result


def get_configured_entity_ids(
    store,
    *,
    domains: set[str] | None = None,
    categories: set[str] | None = None,
    include_groups: bool = True,
    exclude_hidden_hybrids: bool = True,
) -> list[str]:
    """Return deduplicated Companion-configured entity IDs matching optional filters.

    Includes:
    - `entities.primary`, enabled `entities.sub_entities`, and `entities.room_sensors`
      from `store.get_devices()`
    - Hybrid master entities (`channels`, `sensors`, `events`) from `store.get_hybrids()`
    - Group master entities from `store.get_groups()` when `include_groups=True`

    When `exclude_hidden_hybrids=True`, underlying transport entity IDs belonging to
    paired hybrids are excluded so only master entities are returned.
    """
    if store is None:
        return []

    norm_domains = {d.strip().lower() for d in domains} if domains else None
    norm_cats = {c.strip().lower() for c in categories} if categories else None
    _, hidden_ent_ids = get_hidden_hybrid_ids(store) if exclude_hidden_hybrids else (set(), set())

    seen: set[str] = set()
    result: list[str] = []

    def _add(eid: object, cat: str | None) -> None:
        if not eid:
            return
        eid_str = str(eid).strip()
        if not eid_str:
            return
        if exclude_hidden_hybrids and eid_str in hidden_ent_ids:
            return
        if not _matches_domain(eid_str, norm_domains):
            return
        if not _matches_category(cat, norm_cats):
            return
        if eid_str in seen:
            return
        seen.add(eid_str)
        result.append(eid_str)

    devices = (store.get_devices() if hasattr(store, "get_devices") else None) or {}
    for cfg in devices.values():
        if not isinstance(cfg, dict):
            continue
        dev_cat = cfg.get("category")
        ents = cfg.get("entities") or {}
        if not isinstance(ents, dict):
            continue

        _add(ents.get("primary"), dev_cat)

        subs = ents.get("sub_entities")
        if isinstance(subs, dict):
            for sub_eid, sub_cfg in subs.items():
                if isinstance(sub_cfg, dict) and not sub_cfg.get("enabled", True):
                    continue
                sub_cat = sub_cfg.get("category") if isinstance(sub_cfg, dict) else None
                _add(sub_eid, sub_cat or dev_cat)

        room_sensors = ents.get("room_sensors")
        if isinstance(room_sensors, dict):
            for s_eid, s_cfg in room_sensors.items():
                s_cat = s_cfg.get("category") if isinstance(s_cfg, dict) else None
                _add(s_eid, s_cat or dev_cat)

    hybrids = (store.get_hybrids() if hasattr(store, "get_hybrids") else None) or {}
    for h_cfg in hybrids.values():
        if not isinstance(h_cfg, dict):
            continue
        h_cat = h_cfg.get("category")
        for key in ("channels", "sensors", "events"):
            for item in h_cfg.get(key) or []:
                if not isinstance(item, dict):
                    continue
                _add(item.get("master_entity_id"), item.get("category") or h_cat)

    if include_groups:
        groups = (store.get_groups() if hasattr(store, "get_groups") else None) or {}
        for g_cfg in groups.values():
            if not isinstance(g_cfg, dict):
                continue
            g_cat = g_cfg.get("category")
            for key in ("entity_id", "master_entity_id", "group_entity_id"):
                if g_cfg.get(key):
                    _add(g_cfg.get(key), g_cat)

    return result
