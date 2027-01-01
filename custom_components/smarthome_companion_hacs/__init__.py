import logging
# pyrefly: ignore [missing-import]
import voluptuous as vol
# pyrefly: ignore [missing-import]
from homeassistant import config_entries
# pyrefly: ignore [missing-import]
from homeassistant.core import HomeAssistant, callback
# pyrefly: ignore [missing-import]
from homeassistant.config_entries import ConfigEntry
# pyrefly: ignore [missing-import]
from homeassistant.helpers.typing import ConfigType
try:
    # pyrefly: ignore [missing-import]
    from homeassistant.helpers import config_validation as cv
    _SET_SLEEP_IN_SCHEMA = vol.Schema({
        vol.Required("entity_ids"): cv.entity_ids,
        vol.Optional("active", default=True): cv.boolean,
    })
except ImportError:
    _SET_SLEEP_IN_SCHEMA = vol.Schema({
        vol.Required("entity_ids"): vol.Any([str], str),
        vol.Optional("active", default=True): bool,
    })

from .const import DOMAIN
from .device_helpers import (
    MODULE_PLATFORMS,
    async_organize_and_cleanup_devices,
)
from .store import CompanionStore
from .entity_sync import async_sync_renamed_entities
from .ws_api import async_register_websockets
from .migrations import (
    MIGRATION_ENERGY_SENSORS_V1,
    MIGRATION_FRIENDLY_NAMES_V1,
    MIGRATION_SUB_ENTITY_NAMES_V1,
    async_migrate_energy_sensors,
    async_migrate_friendly_names,
    async_migrate_sub_entity_names,
)
from .blinds_manager import BlindsManager
from .sun_manager import SunManager
from .irrigation_manager import IrrigationManager
from .adaptive_light_manager import AdaptiveLightManager
from .simulation_manager import SimulationManager
from .hybrid_manager import HybridManager
from .notification_dispatcher import NotificationDispatcher
from .health_watchdog import HealthWatchdog
from .dashboard import (
    async_register_dashboard_panel,
    async_register_dashboard_websockets,
    async_remove_dashboard_panel,
)

_LOGGER = logging.getLogger(__name__)

async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the component (YAML)."""
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the SmartHome Companion HACS component from a config entry."""
    _LOGGER.info("Setting up SmartHome Companion Backend: %s", entry.title)

    hass.data.setdefault(DOMAIN, {})

    if "store" not in hass.data[DOMAIN]:
        store = CompanionStore(hass)
        await store.async_load()
        sun_manager = SunManager(hass, store)
        hybrid_manager = HybridManager(hass, store)
        await hybrid_manager.async_setup()

        hass.data[DOMAIN]["store"] = store
        hass.data[DOMAIN]["sun_manager"] = sun_manager
        hass.data[DOMAIN]["hybrid_manager"] = hybrid_manager
        
        async_register_websockets(hass)
        async_register_dashboard_websockets(hass)

        @callback
        def _on_entity_registry_updated(event):
            data = event.data or {}
            if data.get("action") != "update":
                return
            changes = data.get("changes") or {}
            old_eid = data.get("old_entity_id") or changes.get("entity_id")
            new_eid = data.get("entity_id")
            if isinstance(old_eid, str) and isinstance(new_eid, str) and old_eid != new_eid:
                internal_renames = hass.data.get(DOMAIN, {}).get("_internal_renames")
                if internal_renames and (old_eid, new_eid) in internal_renames:
                    internal_renames.discard((old_eid, new_eid))
                    return
                hass.async_create_task(async_sync_renamed_entities(hass, store, {old_eid: new_eid}))

        hass.data[DOMAIN]["_unsub_er_listener"] = hass.bus.async_listen("entity_registry_updated", _on_entity_registry_updated)
        from .power_lock import async_safe_turn_off, register_power_lock_guard
        register_power_lock_guard(hass, store)

        async def _svc_safe_turn_off(call):
            eid = call.data.get("entity_id")
            force = bool(call.data.get("force", False))
            if isinstance(eid, str) and eid:
                await async_safe_turn_off(hass, store, eid, force=force)

        if not hass.services.has_service(DOMAIN, "safe_turn_off"):
            hass.services.async_register(DOMAIN, "safe_turn_off", _svc_safe_turn_off)

        await sun_manager.async_setup()
        try:
            await async_register_dashboard_panel(hass)
        except Exception as err:  # noqa: BLE001 - never block the backend because of the UI
            _LOGGER.error("Could not register Companion dashboard panel: %s", err)

        async def _run_startup_migrations(_event=None):
            await async_migrate_energy_sensors(hass, store)
            await async_migrate_sub_entity_names(hass, store)
            await async_migrate_friendly_names(hass, store)

        migs = store.get_migrations()
        if (
            not migs.get(MIGRATION_ENERGY_SENSORS_V1)
            or not migs.get(MIGRATION_SUB_ENTITY_NAMES_V1)
            or not migs.get(MIGRATION_FRIENDLY_NAMES_V1)
        ):
            if getattr(hass, "is_running", False):
                await _run_startup_migrations()
            elif not hass.data[DOMAIN].get("_startup_migrations_scheduled"):
                hass.data[DOMAIN]["_startup_migrations_scheduled"] = True
                # pyrefly: ignore [missing-import]
                from homeassistant.const import EVENT_HOMEASSISTANT_STARTED

                hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _run_startup_migrations)

        async def handle_set_sleep_in(call):
            entity_ids = call.data.get("entity_ids", [])
            if isinstance(entity_ids, str):
                entity_ids = [s.strip() for s in entity_ids.split(",") if s.strip()]
            active = bool(call.data.get("active", True))
            
            # pyrefly: ignore [missing-import]
            import homeassistant.util.dt as dt_util
            from datetime import timedelta
            
            now = dt_util.now()
            target_date = now.date()
            if now.hour >= 12:
                target_date = target_date + timedelta(days=1)
                
            target_date_str = target_date.isoformat() if active else None
            
            s = hass.data[DOMAIN]["store"]
            blinds = s.get_blinds()
            updated = False
            
            for eid in entity_ids:
                if eid in blinds:
                    if blinds[eid].get("sleep_in_date") != target_date_str:
                        blinds[eid]["sleep_in_date"] = target_date_str
                        updated = True
                        
            if updated:
                await s.async_save(s.data)
                blinds_mgr = hass.data.get(DOMAIN, {}).get("blinds_manager")
                if blinds_mgr is not None:
                    await blinds_mgr.async_reload()

        hass.services.async_register(
            DOMAIN,
            "set_sleep_in",
            handle_set_sleep_in,
            schema=_SET_SLEEP_IN_SCHEMA,
        )

    store = hass.data[DOMAIN]["store"]
    sun_manager = hass.data[DOMAIN]["sun_manager"]

    module = entry.data.get("module", "legacy")

    if module in ("blinds", "legacy"):
        if "blinds_manager" not in hass.data[DOMAIN]:
            blinds_manager = BlindsManager(hass, store, sun_manager)
            hass.data[DOMAIN]["blinds_manager"] = blinds_manager
            await blinds_manager.async_setup()

    if module in ("irrigation", "legacy"):
        if "irrigation_manager" not in hass.data[DOMAIN]:
            irrigation_manager = IrrigationManager(hass, store)
            hass.data[DOMAIN]["irrigation_manager"] = irrigation_manager
            await irrigation_manager.async_setup()

    # ── Adaptive Light Manager ──
    if "adaptive_light_manager" not in hass.data[DOMAIN]:
        adaptive_light_mgr = AdaptiveLightManager(hass, store)
        hass.data[DOMAIN]["adaptive_light_manager"] = adaptive_light_mgr
        cfg = store.get_adaptive_light_config()
        if cfg.get("enabled", False):
            await adaptive_light_mgr.start()

    # ── Simulation Manager ──
    if "simulation_manager" not in hass.data[DOMAIN]:
        simulation_manager = SimulationManager(hass, store)
        hass.data[DOMAIN]["simulation_manager"] = simulation_manager
        await simulation_manager.async_setup()

    # ── Notification Dispatcher & Health Watchdog ──
    if "notification_dispatcher" not in hass.data[DOMAIN]:
        hass.data[DOMAIN]["notification_dispatcher"] = NotificationDispatcher(hass, store)
    if "health_watchdog" not in hass.data[DOMAIN]:
        health_watchdog = HealthWatchdog(
            hass,
            store,
            hass.data[DOMAIN]["notification_dispatcher"],
        )
        hass.data[DOMAIN]["health_watchdog"] = health_watchdog
        await health_watchdog.async_setup()

    platforms = MODULE_PLATFORMS.get(module, MODULE_PLATFORMS["legacy"])
    hass.data[DOMAIN].setdefault("entry_platforms", {})[entry.entry_id] = list(platforms)
    await hass.config_entries.async_forward_entry_setups(entry, platforms)

    # Auto-create split category entries ('hub', 'groups') for existing installs so devices
    # in Settings -> Devices & Services are cleanly separated from Blinds & Irrigation.
    if module != "legacy" and not hass.data[DOMAIN].get("_split_entries_checked"):
        hass.data[DOMAIN]["_split_entries_checked"] = True
        existing_modules = {
            e.data.get("module")
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.data.get("module")
        }
        flow_mgr = getattr(hass.config_entries, "flow", None)
        if flow_mgr is not None and "legacy" not in existing_modules:
            for auto_mod in ("groups", "hub", "hybrids"):
                if auto_mod not in existing_modules:
                    hass.async_create_task(
                        flow_mgr.async_init(
                            DOMAIN,
                            context={"source": config_entries.SOURCE_IMPORT},
                            data={"module": auto_mod},
                        )
                    )

    async def _run_device_organization(_event=None):
        await async_organize_and_cleanup_devices(hass, store)

    if getattr(hass, "is_running", False):
        hass.async_create_task(_run_device_organization())
    elif not hass.data[DOMAIN].get("_device_org_scheduled"):
        hass.data[DOMAIN]["_device_org_scheduled"] = True
        # pyrefly: ignore [missing-import]
        from homeassistant.const import EVENT_HOMEASSISTANT_STARTED

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _run_device_organization)

    # Clean up obsolete entities from the registry
    # pyrefly: ignore [missing-import]
    from homeassistant.helpers import entity_registry as er
    ent_reg = er.async_get(hass)
    obsolete_unique_ids = [
        "smarthome_companion_global_shading_block_open_intensity_norden",
        "smarthome_companion_global_shading_block_open_intensity_osten",
        "smarthome_companion_global_shading_block_open_intensity_sueden",
        "smarthome_companion_global_shading_block_open_intensity_westen",
        "smarthome_companion_global_heat_protection_max_temp_threshold",
        "smarthome_companion_global_shading_intensity_norden",
        "smarthome_companion_global_shading_intensity_osten",
        "smarthome_companion_global_shading_intensity_sueden",
        "smarthome_companion_global_shading_intensity_westen",
    ]
    for entity in list(ent_reg.entities.values()):
        if entity.platform == DOMAIN:
            is_invalid_id = (
                "[" in entity.entity_id
                or "]" in entity.entity_id
                or "#" in entity.entity_id
                or "[" in entity.unique_id
                or "]" in entity.unique_id
                or "#" in entity.unique_id
            )
            if (
                entity.unique_id in obsolete_unique_ids
                or entity.unique_id.startswith("smarthome_companion_number_shading_intensity_threshold_")
                or is_invalid_id
            ):
                try:
                    ent_reg.async_remove(entity.entity_id)
                    _LOGGER.info(f"Removed obsolete/invalid entity from registry: {entity.entity_id}")
                except Exception as e:
                    _LOGGER.error(f"Failed to remove entity {entity.entity_id}: {e}")

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    domain_data = hass.data.get(DOMAIN, {})
    entry_platforms = domain_data.get("entry_platforms", {})
    platforms = entry_platforms.get(
        entry.entry_id,
        MODULE_PLATFORMS.get(entry.data.get("module", "legacy"), MODULE_PLATFORMS["legacy"]),
    )
    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unload_ok:
        entry_platforms.pop(entry.entry_id, None)
        if not entry_platforms:
            unsub_er = domain_data.pop("_unsub_er_listener", None)
            if callable(unsub_er):
                unsub_er()
            unsub_pl = domain_data.pop("_power_lock_guard_unsub", None)
            if callable(unsub_pl):
                unsub_pl()
            for mgr_key in ("sun_manager", "blinds_manager", "irrigation_manager", "simulation_manager", "hybrid_manager", "health_watchdog"):
                mgr = domain_data.get(mgr_key)
                if mgr and hasattr(mgr, "unload"):
                    mgr.unload()
            alm = domain_data.get("adaptive_light_manager")
            if alm and hasattr(alm, "stop"):
                await alm.stop()
            if hass.services.has_service(DOMAIN, "set_sleep_in"):
                hass.services.async_remove(DOMAIN, "set_sleep_in")
            if hass.services.has_service(DOMAIN, "safe_turn_off"):
                hass.services.async_remove(DOMAIN, "safe_turn_off")
            async_remove_dashboard_panel(hass)
            hass.data.pop(DOMAIN, None)
    return unload_ok

