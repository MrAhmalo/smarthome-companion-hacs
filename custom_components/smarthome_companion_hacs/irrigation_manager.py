import logging
import asyncio
from datetime import timedelta
# pyrefly: ignore [missing-import]
import homeassistant.util.dt as dt_util
# pyrefly: ignore [missing-import]
from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
# pyrefly: ignore [missing-import]
from homeassistant.components.weather import ATTR_FORECAST_PRECIPITATION_PROBABILITY
from .util import safe_fire_event

_LOGGER = logging.getLogger(__name__)

class IrrigationManager:
    def __init__(self, hass, store):
        self.hass = hass
        self.store = store
        self.config = {}
        self.running_zones = {}
        self.sensor_history = {}
        self._timer_unsub = None
        self._sensor_unsub = None
        self._valve_unsub = None
        self._fast_timer_unsub = None
        self._last_checked_date = None
        self._heat_override_active_yesterday = False
        self._heat_override_active_today = False
        self._last_forecast_temperature = None
        self._cached_forecasts = []

    def is_heat_override_today(self, zone):
        if not (zone.get("enableHeatOverride") or zone.get("enable_heat_override")):
            return False
            
        time_str = zone.get("scheduled_time", "00:00")
        try:
            h = int(time_str.split(":")[0])
        except:
            h = 0
            
        if h < 12:
            return self._heat_override_active_yesterday or self._heat_override_active_today
        return self._heat_override_active_today

    def validate_config(self, config_dict):
        """Validate the irrigation configuration."""
        zones = config_dict.get("zones", [])
        simultaneous = config_dict.get("simultaneous", False)

        parsed_zones = []
        for zone in zones:
            name = zone.get("name", "Unbekannte Zone")
            valve = zone.get("valve_entity_id")
            if not valve:
                raise ValueError(f"Zone '{name}' hat keine Ventil-Entität zugewiesen.")

            if not simultaneous:
                time_str = zone.get("scheduled_time", "00:00")
                duration = zone.get("scheduled_duration_minutes", 0)
                weekdays = zone.get("weekday_schedule", [False]*7)
                
                # Wenn kein Wochentag aktiv ist, läuft die Zone ohnehin nicht nach Plan
                if not any(weekdays):
                    continue

                try:
                    parts = time_str.split(":")
                    start_minute = int(parts[0]) * 60 + int(parts[1])
                except Exception:
                    start_minute = 0
                
                end_minute = start_minute + duration
                
                parsed_zones.append({
                    "name": name,
                    "start": start_minute,
                    "end": end_minute,
                    "weekdays": weekdays
                })

        if not simultaneous:
            # Check for overlaps
            for i in range(len(parsed_zones)):
                for j in range(i + 1, len(parsed_zones)):
                    z1 = parsed_zones[i]
                    z2 = parsed_zones[j]
                    
                    # Check if they run on the same day
                    same_day = any(d1 and d2 for d1, d2 in zip(z1["weekdays"], z2["weekdays"]))
                    if same_day:
                        # Check time overlap (assuming no midnight wraparound for simplicity)
                        if z1["start"] < z2["end"] and z2["start"] < z1["end"]:
                            raise ValueError(
                                f"Zeitliche Überschneidung im Nacheinander-Modus: "
                                f"'{z1['name']}' und '{z2['name']}' überschneiden sich."
                            )

    async def async_setup(self):
        """Initial setup of the irrigation manager."""
        self.config = self.store.get_irrigation()
        
        self._timer_unsub = async_track_time_interval(
            self.hass, self._async_check_irrigation, timedelta(minutes=1)
        )
        self._fast_timer_unsub = async_track_time_interval(
            self.hass, self._async_fast_update, timedelta(seconds=15)
        )
        self._update_sensor_listeners()
        try:
            await self._fetch_daily_max_temp(dt_util.now())
            await self._async_check_irrigation(dt_util.now())
        except Exception as e:
            _LOGGER.debug(f"Initial irrigation check delayed: {e}")
        _LOGGER.info("IrrigationManager setup complete.")

    async def _async_fast_update(self, now):
        """Fast update loop for progress sensors."""
        if self.running_zones:
            safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    async def async_reload(self):
        """Reload configuration from store."""
        self.config = self.store.get_irrigation()
        self._update_sensor_listeners()
        self._last_checked_date = None
        await self._async_check_irrigation(dt_util.now())
        safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")
        _LOGGER.info("Irrigation configuration reloaded.")

    def _update_sensor_listeners(self):
        if getattr(self, '_sensor_unsub', None):
            self._sensor_unsub()
            self._sensor_unsub = None
            
        if getattr(self, '_valve_unsub', None):
            self._valve_unsub()
            self._valve_unsub = None

        sensor_ids = set()
        valve_ids = set()
        for zone in self.config.get("zones", []):
            sensor_id = zone.get("soil_sensor_entity_id")
            if sensor_id:
                sensor_ids.add(sensor_id)
            valve_id = zone.get("valve_entity_id")
            if valve_id:
                valve_ids.add(valve_id)

        if sensor_ids:
            self._sensor_unsub = async_track_state_change_event(
                self.hass, list(sensor_ids), self._async_sensor_changed
            )
            
        if valve_ids:
            self._valve_unsub = async_track_state_change_event(
                self.hass, list(valve_ids), self._async_valve_changed
            )

    def unload(self):
        for attr in ("_timer_unsub", "_fast_timer_unsub", "_sensor_unsub", "_valve_unsub"):
            unsub = getattr(self, attr, None)
            if unsub:
                unsub()
                setattr(self, attr, None)

    async def _async_valve_changed(self, event):
        """Handle valve state changes (e.g. turned on outside the app)."""
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        
        if not new_state:
            return
            
        # Consider 'on' or 'open' as running
        is_running = new_state.state in ("on", "open")
        was_running = old_state and old_state.state in ("on", "open")
        
        if is_running == was_running:
            return
            
        zones = self.config.get("zones", [])
        zone = next((z for z in zones if z.get("valve_entity_id") == entity_id), None)
        if not zone:
            return
            
        zone_id = zone.get("id")
        
        if is_running:
            # Valve was turned on. If not in running_zones, it was turned on externally.
            if zone_id not in self.running_zones:
                _LOGGER.info(f"Valve {entity_id} turned on externally. Tracking as manual run.")
                max_runtime = self.config.get("max_manual_runtime_minutes", 60)
                self.running_zones[zone_id] = {
                    "start_time": dt_util.now(),
                    "duration": timedelta(minutes=max_runtime),
                    "valve_entity": entity_id,
                    "soil_sensor_entity_id": zone.get("soil_sensor_entity_id"),
                    "target_moisture_percent": zone.get("target_moisture_percent", 100),
                    "is_manual": True,
                    "external": True
                }
                zone["last_watered_at"] = dt_util.now().isoformat()
                zone["last_skipped_at"] = None
                zone["last_skipped_reason"] = None
                await self.store.save_irrigation(self.config)
                safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")
        else:
            # Valve was turned off.
            if zone_id in self.running_zones:
                _LOGGER.info(f"Valve {entity_id} turned off externally. Removing from tracking.")
                del self.running_zones[zone_id]
                zone["last_watered_at"] = dt_util.now().isoformat()
                zone["last_skipped_at"] = None
                zone["last_skipped_reason"] = None
                await self.store.save_irrigation(self.config)
                safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    async def _async_sensor_changed(self, event):
        """Handle soil sensor state changes."""
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        
        if not new_state:
            return
            
        try:
            moisture = float(new_state.state)
        except ValueError:
            return
            
        zones_to_stop = []
        for zone_id, data in self.running_zones.items():
            # Manual AND scheduled zones both respect the soil moisture target
            if data.get("soil_sensor_entity_id") == entity_id:
                try:
                    target = float(data.get("target_moisture_percent", 100))
                except (ValueError, TypeError):
                    target = 100.0
                if moisture >= target:
                    zones_to_stop.append((zone_id, "Ziel-Feuchtigkeit erreicht"))
                    
        if zones_to_stop:
            await self._stop_zones(zones_to_stop)
            
        # Fire event so UI/sensors update with the new soil moisture immediately
        safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    async def _stop_zones(self, zones_to_stop):
        config_changed = False
        now_str = dt_util.now().isoformat()
        for zone_id, reason in zones_to_stop:
            run_data = self.running_zones.pop(zone_id, None)
            if not run_data:
                continue

            valve = run_data["valve_entity"]
            _LOGGER.info(f"Zone {zone_id} stopped. Reason: {reason}.")
            await self._turn_off_valve(valve)
            
            zone = next((z for z in self.config.get("zones", []) if z.get("id") == zone_id), None)
            if zone:
                zone["last_watered_at"] = now_str
                zone["last_skipped_at"] = None
                zone["last_skipped_reason"] = None
                config_changed = True
        
        if config_changed:
            await self.store.save_irrigation(self.config)
            
        safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")
        
    async def async_force_check(self):
        """Force an immediate check of the irrigation logic."""
        _LOGGER.info("Forcing immediate irrigation check.")
        self._last_checked_date = None
        await self._async_check_irrigation(dt_util.now())
        safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    async def async_manual_start(self, zone_id, duration_minutes=None):
        """Manually start a zone based on its configured or specified duration."""
        # Find zone
        zones = self.config.get("zones", [])
        zone = next((z for z in zones if z.get("id") == zone_id), None)
        if not zone:
            _LOGGER.warning(f"Cannot manual start, zone {zone_id} not found.")
            return

        valve_entity = zone.get("valve_entity_id")
        if duration_minutes is None:
            # If no specific duration given, default to the max global runtime
            duration_minutes = self.config.get("max_manual_runtime_minutes", 60)
            
        # Ensure valid bounded manual runtime
        max_runtime = max(1, int(self.config.get("max_manual_runtime_minutes", 60)))
        if duration_minutes <= 0:
            duration_minutes = 1
        elif duration_minutes > max_runtime:
            duration_minutes = max_runtime

        if not valve_entity:
            _LOGGER.warning(f"Zone {zone_id} has no valve entity configured.")
            return

        _LOGGER.info(f"Manually starting zone {zone_id} for {duration_minutes} minutes.")
        await self._turn_on_valve(valve_entity)
        
        # Add to running zones tracking
        self.running_zones[zone_id] = {
            "start_time": dt_util.now(),
            "duration": timedelta(minutes=duration_minutes),
            "valve_entity": valve_entity,
            "soil_sensor_entity_id": zone.get("soil_sensor_entity_id"),
            "target_moisture_percent": zone.get("target_moisture_percent", 100),
            "is_manual": True
        }
        zone["last_watered_at"] = dt_util.now().isoformat()
        zone["last_skipped_at"] = None
        zone["last_skipped_reason"] = None
        await self.store.save_irrigation(self.config)
        safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    async def async_manual_toggle(self, zone_id, state):
        """Toggle a zone indefinitely."""
        zones = self.config.get("zones", [])
        zone = next((z for z in zones if z.get("id") == zone_id), None)
        if not zone:
            return

        valve_entity = zone.get("valve_entity_id")
        if not valve_entity:
            return

        if state:
            _LOGGER.info(f"Toggling ON zone {zone_id}.")
            await self._turn_on_valve(valve_entity)
            
            # Apply global max manual runtime as timeout
            max_runtime = self.config.get("max_manual_runtime_minutes", 60)
            self.running_zones[zone_id] = {
                "start_time": dt_util.now(),
                "duration": timedelta(minutes=max_runtime),
                "valve_entity": valve_entity,
                "soil_sensor_entity_id": zone.get("soil_sensor_entity_id"),
                "target_moisture_percent": zone.get("target_moisture_percent", 100),
                "is_manual": True
            }
            zone["last_watered_at"] = dt_util.now().isoformat()
            zone["last_skipped_at"] = None
            zone["last_skipped_reason"] = None
            await self.store.save_irrigation(self.config)
            safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")
        else:
            _LOGGER.info(f"Toggling OFF zone {zone_id}.")
            await self._turn_off_valve(valve_entity)
            if zone_id in self.running_zones:
                del self.running_zones[zone_id]
            # Correctly record that the zone was watered so min_rest_days etc. work correctly
            zone["last_watered_at"] = dt_util.now().isoformat()
            zone["last_skipped_at"] = None
            zone["last_skipped_reason"] = None
            await self.store.save_irrigation(self.config)
            safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    def _is_raining(self):
        """Check the global rain sensor. Returns True if rain is detected."""
        global_rain_sensor = self.config.get("global_rain_sensor")
        if not global_rain_sensor:
            return False
        state = self.hass.states.get(global_rain_sensor)
        if not state:
            return False
        if state.domain == "binary_sensor":
            return state.state == "on"
        try:
            prob = float(state.state)
            return prob > 50
        except (ValueError, TypeError):
            pass
        # Weather entity state strings
        rainy_conditions = {"rainy", "pouring", "lightning-rainy", "snowy-rainy"}
        return state.state.lower() in rainy_conditions

    async def _fetch_daily_max_temp(self, now):
        """Fetch today's forecast max temperature. Returns float or None."""
        # 1. Check custom temp sensor
        temp_sensor = self.config.get("global_temp_sensor")
        if temp_sensor and not temp_sensor.startswith("weather."):
            state = self.hass.states.get(temp_sensor)
            if state:
                try:
                    temp = float(state.state)
                    self._last_forecast_temperature = temp
                    return temp
                except ValueError:
                    pass
            # If temp_sensor is configured but invalid, fallback to weather
            
        global_rain_sensor = self.config.get("global_rain_sensor", "")
        weather_entity = (
            temp_sensor if temp_sensor and temp_sensor.startswith("weather.")
            else global_rain_sensor if global_rain_sensor.startswith("weather.")
            else "weather.forecast_home"
        )
        
        if not self.hass.states.get(weather_entity):
            _LOGGER.debug(f"Weather entity {weather_entity} not yet available. Skipping forecast fetch.")
            return None

        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_entity, "type": "daily"},
                blocking=True,
                return_response=True,
            )
            if response and weather_entity in response:
                forecasts = response[weather_entity].get("forecast", [])
                self._cached_forecasts = forecasts
                for f in forecasts:
                    dt_str = f.get("datetime")
                    if dt_str:
                        f_dt = dt_util.parse_datetime(dt_str)
                        if f_dt and dt_util.as_local(f_dt).date() == now.date():
                            temp = float(f.get("temperature", 0))
                            self._last_forecast_temperature = temp
                            return temp
        except Exception as e:
            _LOGGER.warning(f"Could not fetch weather forecast: {e}")
        return None

    def calculate_next_run(self, zone: dict, now=None):
        """Calculate the next planned run datetime for a zone (up to 14 days in future).

        Simulates day by day, respecting:
        - Manual overrides (force_pause, force_water)
        - Minimum rest days (min_rest_days) in Smart Mode based on last_watered_at
        - Weekday schedule
        - Rain forecast & current rain status
        - Heat override threshold
        Matches the calculation logic of the SmartHome Companion Flutter app.
        """
        if not zone:
            return None

        now = dt_util.as_local(now or dt_util.now())
        today = now.date()

        # Parse scheduled time (HH:MM)
        time_str = zone.get("scheduled_time", "06:00")
        try:
            parts = time_str.split(":")
            h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        except Exception:
            h, m = 6, 0

        # Calculate simulated days since last watered
        last_watered_str = zone.get("last_watered_at")
        simulated_days_since_water = 999
        if last_watered_str:
            try:
                lw = dt_util.parse_datetime(last_watered_str)
                if lw:
                    lw_local = dt_util.as_local(lw)
                    simulated_days_since_water = (today - lw_local.date()).days
            except Exception:
                pass

        has_sensor = bool(zone.get("soil_sensor_entity_id"))
        min_rest_days = int(zone.get("min_rest_days", 2))
        enable_heat = bool(zone.get("enable_heat_override") or zone.get("enableHeatOverride"))
        heat_threshold = float(self.config.get("heat_override_threshold", 30.0))
        manual_overrides = zone.get("manual_overrides", ["auto"] * 7)
        weekday_schedule = zone.get("weekday_schedule", [True] * 7 if has_sensor else [False] * 7)
        is_currently_raining = self._is_raining()

        for days_offset in range(15):
            slot_date = today + timedelta(days=days_offset)
            weekday = slot_date.weekday()  # 0 = Monday ... 6 = Sunday

            # 1. Manual Overrides
            override_state = manual_overrides[weekday] if weekday < len(manual_overrides) else "auto"
            if override_state == "force_water":
                candidate_dt = now.replace(
                    year=slot_date.year, month=slot_date.month, day=slot_date.day,
                    hour=h, minute=m, second=0, microsecond=0
                )
                if candidate_dt > now:
                    return candidate_dt
                simulated_days_since_water = 1
                continue
            elif override_state == "force_pause":
                simulated_days_since_water += 1
                continue

            # 2. Weather forecast checks for this slot date
            rain_forecast = is_currently_raining if days_offset == 0 else False
            hot_forecast = False

            if hasattr(self, "_cached_forecasts") and self._cached_forecasts:
                for f in self._cached_forecasts:
                    dt_str = f.get("datetime")
                    if not dt_str:
                        continue
                    f_dt = dt_util.parse_datetime(dt_str)
                    if f_dt and dt_util.as_local(f_dt).date() == slot_date:
                        try:
                            temp = float(f.get("temperature", 0))
                            if temp > heat_threshold:
                                hot_forecast = True
                        except (ValueError, TypeError):
                            pass

                        cond = str(f.get("condition", "")).lower()
                        if cond in {"rainy", "pouring", "lightning-rainy", "snowy-rainy"}:
                            rain_forecast = True

                        try:
                            prob = float(f.get(ATTR_FORECAST_PRECIPITATION_PROBABILITY, f.get("precipitation_probability", 0)))
                            if prob > 60:
                                rain_forecast = True
                        except (ValueError, TypeError):
                            pass
                        break

            is_scheduled = weekday < len(weekday_schedule) and weekday_schedule[weekday]
            heat_override = hot_forecast and enable_heat

            if has_sensor:
                # ── SMART MODE ──
                if not is_scheduled and not heat_override:
                    will_water = False
                elif rain_forecast:
                    will_water = False
                elif simulated_days_since_water <= min_rest_days and not heat_override:
                    will_water = False
                else:
                    will_water = True
            else:
                # ── SCHEDULE MODE ──
                if rain_forecast:
                    will_water = False
                elif not is_scheduled and not heat_override:
                    will_water = False
                else:
                    will_water = True

            if will_water:
                candidate_dt = now.replace(
                    year=slot_date.year, month=slot_date.month, day=slot_date.day,
                    hour=h, minute=m, second=0, microsecond=0
                )
                if candidate_dt > now:
                    return candidate_dt
                simulated_days_since_water = 1
            else:
                simulated_days_since_water += 1

        return None

    async def _async_check_irrigation(self, now):
        """Main loop every minute: check timeouts, then start zones if conditions are met."""
        now = dt_util.as_local(now)

        # ── 1. Stop zones that timed out or reached target moisture ──────────
        zones_to_stop = []
        for zone_id, data in self.running_zones.items():
            if now - data["start_time"] >= data["duration"]:
                zones_to_stop.append((zone_id, "Maximale Laufzeit erreicht"))
            elif data.get("soil_sensor_entity_id"):
                # Both manual AND scheduled zones stop when target moisture is reached
                sensor_id = data.get("soil_sensor_entity_id")
                state = self.hass.states.get(sensor_id)
                if state:
                    try:
                        moisture = float(state.state)
                        try:
                            target = float(data.get("target_moisture_percent", 100.0))
                        except (ValueError, TypeError):
                            target = 100.0
                        if moisture >= target:
                            zones_to_stop.append((zone_id, "Ziel-Feuchtigkeit erreicht"))
                    except (ValueError, TypeError):
                        pass

        stopped_zone_ids = set()
        if zones_to_stop:
            stopped_zone_ids = {z[0] for z in zones_to_stop}
            await self._stop_zones(zones_to_stop)

        if not self.config.get("zones"):
            return

        # ── 2. Once-per-day: fetch heat override temperature ─────────────────
        if self._last_checked_date != now.date():
            self._heat_override_active_yesterday = self._heat_override_active_today
            self._heat_override_active_today = False
            self._last_checked_date = now.date()

            any_heat = any(
                z.get("enable_heat_override") for z in self.config.get("zones", [])
            )
            if any_heat:
                temp = await self._fetch_daily_max_temp(now)
                if temp is not None:
                    threshold = float(self.config.get("heat_override_threshold", 30.0))
                    if temp > threshold:
                        self._heat_override_active_today = True
                        _LOGGER.info(f"Heat override ACTIVE: {temp}°C > {threshold}°C")

        # ── 3. Global rain check ─────────────────────────────────────────────
        is_raining = self._is_raining()

        # ── 4. Per-zone logic ────────────────────────────────────────────────
        config_changed = False

        for zone in self.config.get("zones", []):
            zone_id = zone.get("id")
            valve_entity = zone.get("valve_entity_id")
            name = zone.get("name", zone_id)

            # Detect externally-toggled manual run
            if valve_entity and zone_id not in self.running_zones and zone_id not in stopped_zone_ids:
                valve_state = self.hass.states.get(valve_entity)
                if valve_state and valve_state.state in ("on", "open"):
                    _LOGGER.info(f"Detected external manual turn-on for '{name}'.")
                    max_runtime = self.config.get("max_manual_runtime_minutes", 60)
                    self.running_zones[zone_id] = {
                        "start_time": now,
                        "duration": timedelta(minutes=max_runtime),
                        "valve_entity": valve_entity,
                        "soil_sensor_entity_id": zone.get("soil_sensor_entity_id"),
                        "target_moisture_percent": zone.get("target_moisture_percent", 100),
                        "is_manual": True,
                    }

            if zone_id in self.running_zones:
                continue

            # If winter mode is active, do not start any automated/scheduled irrigation
            if self.config.get("winter_mode_active", False):
                continue

            # Check if it's the scheduled time
            time_str = zone.get("scheduled_time", "00:00")
            try:
                parts = time_str.split(":")
                sched_h, sched_m = int(parts[0]), int(parts[1])
            except Exception:
                continue

            # Allow a 5-minute grace window: fire if we are in the range
            # [sched_time, sched_time + 5 min]. This prevents zones from being
            # silently skipped when the 1-minute poll is slightly delayed
            # (e.g. during HA startup or a brief system hiccup).
            sched_total_minutes = sched_h * 60 + sched_m
            now_total_minutes = now.hour * 60 + now.minute
            minutes_past_sched = now_total_minutes - sched_total_minutes
            if minutes_past_sched < 0 or minutes_past_sched > 5:
                continue
            
            # Make sure we only fire ONCE per scheduled window per zone:
            # track the last time this zone was started to avoid re-firing
            # multiple times within the grace window.
            last_fired_str = zone.get("_last_auto_start_date")
            if last_fired_str == now.date().isoformat():
                continue

            manual_overrides = zone.get("manual_overrides", ["auto"] * 7)
            today_idx = now.weekday()
            override_state = manual_overrides[today_idx] if today_idx < len(manual_overrides) else "auto"
            
            duration = int(zone.get("scheduled_duration_minutes", 30))
            
            if override_state == "force_pause":
                _LOGGER.info(f"Skipping '{name}': manual override force_pause.")
                zone["last_skipped_at"] = now.isoformat()
                zone["last_skipped_reason"] = "Manuell pausiert"
                config_changed = True
                continue
                
            heat_override = False
            soil_sensor = zone.get("soil_sensor_entity_id")
            
            if override_state != "force_water":
                # ── Rain pre-check (both modes) ───────────────────────────────────
                if is_raining:
                    _LOGGER.info(f"Skipping '{name}': rain detected.")
                    zone["last_skipped_at"] = now.isoformat()
                    zone["last_skipped_reason"] = "Regen"
                    config_changed = True
                    continue
    
                # ── Determine heat override for this zone ─────────────────────────
                enable_heat = zone.get("enable_heat_override", False)
                heat_override = enable_heat and self.is_heat_override_today(zone)
                
                # ── Determine rain catch-up ───────────────────────────────────────
                rain_catchup = False
                last_skipped_str = zone.get("last_skipped_at")
                last_skipped_reason = zone.get("last_skipped_reason")
                if last_skipped_str and last_skipped_reason == "Regen":
                    try:
                        ls = dt_util.parse_datetime(last_skipped_str)
                        if ls:
                            days_since_skip = (now.date() - dt_util.as_local(ls).date()).days
                            if days_since_skip == 1:
                                rain_catchup = True
                    except Exception:
                        pass
    
                has_sensor = bool(soil_sensor)
    
                if has_sensor:
                    # ════ SMART MODE ═════════════════════════════════════════════
                    weekday_schedule = zone.get("weekday_schedule", [True]*7)
                    if now.weekday() < len(weekday_schedule) and not weekday_schedule[now.weekday()] and not heat_override and not rain_catchup:
                        _LOGGER.debug(f"Skipping '{name}': day disabled in schedule.")
                        continue
    
                    min_rest_days = int(zone.get("min_rest_days", 2))
    
                    # Check minimum rest days (heat override bypasses this)
                    last_watered_str = zone.get("last_watered_at")
                    if last_watered_str and not heat_override:
                        try:
                            lw = dt_util.parse_datetime(last_watered_str)
                            if lw:
                                days_since = (now.date() - dt_util.as_local(lw).date()).days
                                if days_since <= min_rest_days:
                                    _LOGGER.debug(
                                        f"Skipping '{name}': only {days_since}d since last water "
                                        f"(min rest: {min_rest_days}d)."
                                    )
                                    zone["last_skipped_at"] = now.isoformat()
                                    zone["last_skipped_reason"] = "Mindestpause"
                                    config_changed = True
                                    continue
                        except Exception:
                            pass
    
                    # Check soil moisture
                    start_threshold = float(zone.get("start_moisture_percent", 35))
                    moisture = None
                    s_state = self.hass.states.get(soil_sensor)
                    if s_state:
                        try:
                            moisture = float(s_state.state)
                        except (ValueError, TypeError):
                            pass
    
                    if moisture is not None and moisture >= start_threshold:
                        _LOGGER.info(f"Skipping '{name}': moisture {moisture}% >= threshold {start_threshold}%.")
                        zone["last_skipped_at"] = now.isoformat()
                        zone["last_skipped_reason"] = "Noch feucht"
                        config_changed = True
                        continue
    
                else:
                    # ════ SCHEDULE MODE ══════════════════════════════════════════
                    weekdays = zone.get("weekday_schedule", [False] * 7)
                    is_scheduled_today = (
                        today_idx < len(weekdays) and weekdays[today_idx]
                    )
                    if not is_scheduled_today and not heat_override and not rain_catchup:
                        continue

            # ── Start the zone ────────────────────────────────────────────────
            if valve_entity:
                _LOGGER.info(
                    f"Starting zone '{name}' for {duration} min"
                    f"{' [heat override]' if heat_override else ''}."
                )
                await self._turn_on_valve(valve_entity)
                self.running_zones[zone_id] = {
                    "start_time": now,
                    "duration": timedelta(minutes=duration),
                    "valve_entity": valve_entity,
                    "soil_sensor_entity_id": soil_sensor,
                    "target_moisture_percent": float(zone.get("target_moisture_percent", 100)),
                    "is_manual": False,
                }
                zone["last_watered_at"] = now.isoformat()
                zone["last_skipped_at"] = None
                zone["last_skipped_reason"] = None
                zone["_last_auto_start_date"] = now.date().isoformat()  # dedup within grace window
                config_changed = True

        if config_changed:
            await self.store.save_irrigation(self.config)

        if self.running_zones:
            safe_fire_event(self.hass, "smarthome_companion_irrigation_updated")

    async def _turn_on_valve(self, entity_id):
        domain = entity_id.split(".")[0]
        service = "open_valve" if domain == "valve" else "turn_on"
        try:
            await self.hass.services.async_call(
                domain, service, {"entity_id": entity_id}, blocking=False
            )
        except Exception as e:
            _LOGGER.error(f"Failed to turn on {entity_id}: {e}")

    async def _turn_off_valve(self, entity_id):
        domain = entity_id.split(".")[0]
        service = "close_valve" if domain == "valve" else "turn_off"
        try:
            await self.hass.services.async_call(
                domain, service, {"entity_id": entity_id}, blocking=False
            )
        except Exception as e:
            _LOGGER.error(f"Failed to turn off {entity_id}: {e}")



