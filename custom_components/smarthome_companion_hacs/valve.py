"""Companion valve platform for configured power channels."""
from homeassistant.components.valve import ValveEntity, ValveEntityFeature

from .power_source import PowerSource, setup_power_entities
from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    store = hass.data[DOMAIN].get("store")
    module = entry.data.get("module", "legacy")
    if store and module in ("hub", "legacy"):
        setup_power_entities(hass, entry, store, async_add_entities, "valve", CompanionPowerValveEntity)


class CompanionPowerValveEntity(PowerSource, ValveEntity):
    _attr_reports_position = False
    _attr_supported_features = ValveEntityFeature.OPEN | ValveEntityFeature.CLOSE
    _attr_assumed_state = True

    @property
    def is_closed(self):
        return not self.is_on

    async def async_open_valve(self):
        await self.async_turn_on()

    async def async_close_valve(self):
        await self.async_turn_off()
