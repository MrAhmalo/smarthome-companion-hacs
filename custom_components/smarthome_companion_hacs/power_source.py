"""Common lifecycle for HA entities backed by configurable on/off channels."""
import asyncio

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN
from .device_domains import RELAY_PREFIX, configured_relays


class PowerSource:
    """Forward only power operations supported by the underlying actuator."""

    _attr_should_poll = False

    def __init__(self, key, spec):
        super().__init__()
        self._attr_unique_id = key
        self._unsub_source = None
        self._configure(spec)
        self._attr_suggested_object_id = self._source_id.split(".", 1)[1]

    def _configure(self, spec):
        self.spec = spec
        self._source_id, self._attr_name, self.area = spec

    @callback
    def refresh(self, spec):
        self._configure(spec)
        if self._unsub_source:
            self._unsub_source()
            self._subscribe()
            self.async_write_ha_state()

    @property
    def available(self):
        state = self.hass.states.get(self._source_id)
        return bool(state and state.state in ("on", "off"))

    @property
    def is_on(self):
        return self.hass.states.is_state(self._source_id, "on")

    async def async_turn_on(self, **kwargs):
        await self._set("turn_on")

    async def async_turn_off(self, **kwargs):
        await self._set("turn_off")

    async def _set(self, service):
        await self.hass.services.async_call(
            self._source_id.partition(".")[0], service, {"entity_id": self._source_id}, blocking=True, context=self._context
        )

    async def async_added_to_hass(self):
        await super().async_added_to_hass()

        self._subscribe()
        self.async_on_remove(lambda: self._unsub_source())
        # Coalesce registrations during startup into a single dashboard refresh.
        data = self.hass.data[DOMAIN]
        if not data.get("_power_refresh_pending"):
            data["_power_refresh_pending"] = True

            def refresh_dashboard():
                data.pop("_power_refresh_pending", None)
                self.hass.bus.async_fire(f"{DOMAIN}_dashboard_updated")

            asyncio.get_running_loop().call_soon(refresh_dashboard)

    @callback
    def _subscribe(self):
        @callback
        def changed(event):
            self.async_write_ha_state()

        self._unsub_source = async_track_state_change_event(self.hass, [self._source_id], changed)
        registry = er.async_get(self.hass)
        row = registry.async_get(self.entity_id)
        if row and self.area and row.area_id != self.area:
            registry.async_update_entity(self.entity_id, area_id=self.area)


def setup_power_entities(hass, entry, store, async_add_entities, target, entity_class):
    registry = er.async_get(hass)
    active = {}

    @callback
    def sync(event=None):
        wanted = dict(configured_relays(store, registry, target))
        for key, entity in list(active.items()):
            if key not in wanted:
                active.pop(key)
            elif wanted[key] != entity.spec:
                entity.refresh(wanted[key])
        for row in list(registry.entities.values()):
            if (row.domain == target and row.platform == DOMAIN and row.config_entry_id == entry.entry_id
                    and row.unique_id.startswith(RELAY_PREFIX) and row.unique_id not in wanted):
                registry.async_remove(row.entity_id)
        new = []
        for key, spec in wanted.items():
            if key not in active:
                active[key] = entity_class(key, spec)
                new.append(active[key])
        if new:
            async_add_entities(new)

    @callback
    def renamed(event):
        old = event.data.get("old_entity_id", "")
        if old and old.partition(".")[0] in ("light", "switch", "fan", "input_boolean", "cover", "valve", "media_player"):
            hass.bus.async_fire(f"{DOMAIN}_dashboard_updated")

    entry.async_on_unload(hass.bus.async_listen("entity_registry_updated", renamed))
    sync()
    for event in (EVENT_HOMEASSISTANT_STARTED, f"{DOMAIN}_dashboard_updated"):
        entry.async_on_unload(hass.bus.async_listen(event, sync))
