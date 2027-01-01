"""Companion media_player platform for configured power channels."""
from homeassistant.components.media_player import MediaPlayerEntity, MediaPlayerEntityFeature, MediaPlayerState

from .power_source import PowerSource, setup_power_entities
from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    store = hass.data[DOMAIN].get("store")
    module = entry.data.get("module", "legacy")
    if store and module in ("hub", "legacy"):
        setup_power_entities(hass, entry, store, async_add_entities, "media_player", CompanionPowerMediaPlayerEntity)


class CompanionPowerMediaPlayerEntity(PowerSource, MediaPlayerEntity):
    _attr_supported_features = MediaPlayerEntityFeature.TURN_ON | MediaPlayerEntityFeature.TURN_OFF
    _attr_assumed_state = True

    @property
    def state(self):
        return MediaPlayerState.ON if self.is_on else MediaPlayerState.OFF
