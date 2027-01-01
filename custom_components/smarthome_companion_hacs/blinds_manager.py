import asyncio
import logging
import re
from datetime import timedelta, datetime, time
# pyrefly: ignore [missing-import]
from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
# pyrefly: ignore [missing-import]
from homeassistant.core import Context, callback
# pyrefly: ignore [missing-import]
import homeassistant.util.dt as dt_util
from .const import DOMAIN
from .util import safe_fire_event

_LOGGER = logging.getLogger(__name__)

class BlindsManager:
    def __init__(self, hass, store, sun_manager):
        self.hass = hass
        self.store = store
        self.sun_manager = sun_manager
        self._watchdog_unsub = None
        self._regular_unsub = None
        self._state_change_unsub = None
        self._calendar_unsub = None
        self._traces = {}
        self._started_at = dt_util.now()
        self._last_holiday_update_hour = -1
        self._holiday_update_lock = asyncio.Lock()
        self._today_max_temp = None
        self._today_max_temp_date = None
        self._last_weather_update_hour = -1
        
        if "states" not in self.store.data:
            self.store.data["states"] = {}
        self._states = self.store.data["states"]

    def get_traces(self, entity_id):
        return self._traces.get(entity_id, [])

    def _add_trace(self, entity_id, reason, target_position, state="Aktion ausgeführt"):
        if entity_id not in self._traces:
            self._traces[entity_id] = []
        now_str = dt_util.now().isoformat()
        self._traces[entity_id].insert(0, {
            "timestamp": now_str,
            "reason": reason,
            "target": target_position,
            "state": state
        })
        # Keep last 20
        self._traces[entity_id] = self._traces[entity_id][:20]

    async def _log_to_logbook(self, entity_id, message):
        try:
            await self.hass.services.async_call(
                "logbook",
                "log",
                {
                    "name": "SmartHome Companion",
                    "message": message,
                    "entity_id": entity_id,
                    "domain": "cover"
                },
                blocking=False
            )
        except Exception as e:
            _LOGGER.warning("Failed to call logbook service for %s: %s", entity_id, e)

    async def _log_action(self, entity_id, action_type, target_position, is_watchdog_check):
        suffix = " (durch Watchdog korrigiert)" if is_watchdog_check else ""
        mem = self._states.get(entity_id, {})
        now = dt_util.now()

        sim_prefix = ""
        simulation_mgr = self.hass.data.get(DOMAIN, {}).get("simulation_manager")
        if simulation_mgr and simulation_mgr.is_active and simulation_mgr.get_blind_config(entity_id):
            sim_prefix = "Anwesenheitssimulation: "

        if action_type == "open":
            msg = f"{sim_prefix}geöffnet von der Integration um der Öffnungszeit nachzugehen{suffix}."
        elif action_type == "close":
            msg = f"{sim_prefix}geschlossen von der Integration um der Schließzeit nachzugehen{suffix}."
        elif action_type == "shading":
            details = mem.get("shading_log_details", {})
            if details:
                mx = details.get("Temperatur Max Heute", "?")
                intensity = details.get("Sonnenintensität", "?")
                msg = f"{sim_prefix}Hitzeschutz aktiviert gemäß Tagesplan: Fährt auf {target_position}% (Heutiges Maximum: {mx}, Sonne: {intensity}){suffix}."
            else:
                msg = f"{sim_prefix}von der Integration auf Beschattungsposition ({target_position}%) gefahren{suffix}."
        elif action_type == "ventilation":
            if mem.get("ventilation_logged_today") == now.date().isoformat():
                return
            mem["ventilation_logged_today"] = now.date().isoformat()
            msg = f"{sim_prefix}Der Rollladen wird zum Lüften auf {target_position}% gefahren."
        elif action_type == "cloud_pause":
            msg = f"{sim_prefix}Hitzeschutz aufgrund von Bewölkung pausiert. Fährt auf {target_position}%{suffix}."
        else:
            msg = f"{sim_prefix}von der Integration gesteuert auf {target_position}%{suffix}."
        
        await self._log_to_logbook(entity_id, msg)

    def _parse_time(self, t_str, default):
        if not t_str:
            return default
        try:
            parts = str(t_str).split(':')
            return time(int(parts[0]), int(parts[1]))
        except Exception:
            return default

    def _get_effective_config(self, entity_id, base_config):
        simulation_mgr = self.hass.data.get(DOMAIN, {}).get("simulation_manager")
        if not simulation_mgr or not simulation_mgr.is_active:
            return base_config

        sim_config = simulation_mgr.get_blind_config(entity_id)
        if not sim_config:
            return base_config

        config = dict(base_config)
        action_type = sim_config.get("blindsActionType", "both")
        time_offset = int(sim_config.get("timeOffset", 0))

        # Handle opening schedule override
        if action_type in ["both", "open"]:
            open_sched_mode = sim_config.get("openScheduleMode", "fixed")
            config["use_fixed_open_time"] = open_sched_mode in ["fixed", "combined"]
            config["use_sunrise"] = open_sched_mode in ["sunrise", "combined"]
            
            raw_open_time = sim_config.get("openTime", "07:00")
            if time_offset != 0 and open_sched_mode == "fixed":
                t = self._parse_time(raw_open_time, time(7, 0))
                shifted = (datetime.combine(datetime.today(), t) + timedelta(minutes=time_offset)).time()
                config["fixed_open_time"] = shifted.strftime("%H:%M")
            else:
                config["fixed_open_time"] = raw_open_time
                
            config["sunrise_offset"] = int(sim_config.get("sunriseOffsetMin", 0)) + time_offset

        # Handle closing schedule override
        if action_type in ["both", "close"]:
            close_sched_mode = sim_config.get("closeScheduleMode", "fixed")
            config["use_fixed_close_time"] = close_sched_mode in ["fixed", "combined"]
            config["use_sunset"] = close_sched_mode in ["sunset", "combined"]
            
            raw_close_time = sim_config.get("closeTime", "22:00")
            if time_offset != 0 and close_sched_mode == "fixed":
                t = self._parse_time(raw_close_time, time(22, 0))
                shifted = (datetime.combine(datetime.today(), t) + timedelta(minutes=time_offset)).time()
                config["fixed_close_time"] = shifted.strftime("%H:%M")
            else:
                config["fixed_close_time"] = raw_close_time
                
            config["sunset_offset"] = int(sim_config.get("sunsetOffsetMin", 0)) + time_offset

        config["enable_random_delay"] = True
        config["random_delay_prev"] = int(sim_config.get("randomDelay", 15))
        config["random_delay_post"] = int(sim_config.get("randomDelay", 15))

        config["enable_weekend_open"] = False
        config["enable_weekend_close"] = False
        config["enable_vacation_weekend_mode"] = False

        return config

    def calculate_times(self, entity_id, config, date_val=None):
        config = self._get_effective_config(entity_id, config)
        import random
        now = dt_util.now()
        if date_val is None:
            date_val = now.date()
        date_str = date_val.isoformat()
        
        def get_dt(t):
            return datetime.combine(date_val, t, now.tzinfo)

        settings = self.store.data.get("settings", {})
        eot = self._parse_time(settings.get("earliest_open_time"), time(6, 0))
        ect = self._parse_time(settings.get("earliest_close_time"), time(18, 0))

        def clamp_earliest_time(dt_val, e_t):
            if e_t:
                edt = get_dt(e_t)
                if dt_val < edt: dt_val = edt
            return dt_val

        # 1. Basis-Öffnungszeit kalkulieren
        base_open_time_dt = None
        sunrise_time_dt = None
        fixed_open_dt = None

        use_fixed_open = config.get("use_fixed_open_time", False)
        use_sunrise = config.get("use_sunrise", False)
        open_enabled = bool(use_fixed_open or use_sunrise)

        if use_fixed_open:
            fixed_open_dt = get_dt(self._parse_time(config.get("fixed_open_time"), time(7, 0)))
            
        if use_sunrise:
            sun_sun = self.hass.states.get("sun.sun")
            sun_next_rising = sun_sun.attributes.get("next_rising") if sun_sun else None
            if sun_next_rising:
                rt = dt_util.parse_datetime(sun_next_rising)
                if rt:
                    rt_local = dt_util.as_local(rt)
                    sunrise_time_dt = datetime.combine(date_val, rt_local.time(), now.tzinfo)
                    sunrise_time_dt += timedelta(minutes=config.get("sunrise_offset", 0))
                    sunrise_time_dt = clamp_earliest_time(sunrise_time_dt, eot)

        if fixed_open_dt and sunrise_time_dt:
            base_open_time_dt = max(fixed_open_dt, sunrise_time_dt)
        elif fixed_open_dt:
            base_open_time_dt = fixed_open_dt
        elif sunrise_time_dt:
            base_open_time_dt = sunrise_time_dt

        # Manual overrides (Sleep-in or Wake-early)
        wake_early_date_str = config.get("wake_early_date")
        sleep_in_date_str = config.get("sleep_in_date")
        is_forced_early = (wake_early_date_str == date_val.isoformat())
        is_forced_sleep_in = (sleep_in_date_str == date_val.isoformat())

        # Weekend override
        is_kinderzimmer = config.get("enable_vacation_weekend_mode", False)
        is_weekend_or_holiday = False
        
        if is_forced_early:
            is_weekend_or_holiday = False
        elif is_forced_sleep_in:
            is_weekend_or_holiday = True
        elif date_val.weekday() >= 5:
            is_weekend_or_holiday = True
        else:
            has_holiday = False
            has_vacation = False
            has_urlaub = False
            
            if date_val == now.date():
                has_holiday = bool(self.store.data.get("today_is_holiday"))
                has_vacation = bool(self.store.data.get("today_is_vacation"))
                has_urlaub = bool(self.store.data.get("today_is_urlaub"))
            elif date_val == (now.date() + timedelta(days=1)):
                has_holiday = bool(self.store.data.get("tomorrow_is_holiday"))
                has_vacation = bool(self.store.data.get("tomorrow_is_vacation"))
                has_urlaub = bool(self.store.data.get("tomorrow_is_urlaub"))
            
            # Legacy fallback only for TODAY (never leak today's workday_sensor into tomorrow!)
            if date_val == now.date() and not has_holiday and not has_vacation and not has_urlaub:
                settings = self.store.data.get("settings", {})
                holiday_sensor_id = settings.get("holiday_sensor", "binary_sensor.workday_sensor")
                if holiday_sensor_id and not holiday_sensor_id.startswith("calendar."):
                    sensor_state = self.hass.states.get(holiday_sensor_id)
                    if sensor_state:
                        state_val = sensor_state.state.lower()
                        if "workday" in holiday_sensor_id.lower() and state_val == "off":
                            has_holiday = True
                        elif "workday" not in holiday_sensor_id.lower() and state_val == "on":
                            has_holiday = True

            if has_holiday:
                is_weekend_or_holiday = True
            elif is_kinderzimmer:
                # Kinderzimmer schlafen an Schulferientagen aus, ignorieren aber reinen Elternurlaub
                if has_vacation:
                    is_weekend_or_holiday = True
            else:
                # Alle anderen Räume (Eltern, Wohnbereich etc.) schlafen an Urlaubstagen aus
                if has_urlaub:
                    is_weekend_or_holiday = True

        if open_enabled:
            if config.get("enable_weekend_open", False) and is_weekend_or_holiday:
                weekend_dt = get_dt(self._parse_time(config.get("weekend_open_time"), time(9, 0)))
                if base_open_time_dt:
                    base_open_time_dt = max(base_open_time_dt, weekend_dt)
                else:
                    base_open_time_dt = weekend_dt

        # 2. Basis-Schließzeit kalkulieren
        base_close_time_dt = None
        sunset_time_dt = None
        fixed_close_dt = None

        use_fixed_close = config.get("use_fixed_close_time", False)
        use_sunset = config.get("use_sunset", False)
        close_enabled = bool(use_fixed_close or use_sunset)

        if use_fixed_close:
            fixed_close_dt = get_dt(self._parse_time(config.get("fixed_close_time"), time(22, 0)))

        if use_sunset:
            sun_sun = self.hass.states.get("sun.sun")
            sun_next_setting = sun_sun.attributes.get("next_setting") if sun_sun else None
            if sun_next_setting:
                st = dt_util.parse_datetime(sun_next_setting)
                if st:
                    st_local = dt_util.as_local(st)
                    sunset_time_dt = datetime.combine(date_val, st_local.time(), now.tzinfo)
                    sunset_time_dt += timedelta(minutes=config.get("sunset_offset", 0))
                    sunset_time_dt = clamp_earliest_time(sunset_time_dt, ect)

        if fixed_close_dt and sunset_time_dt:
            base_close_time_dt = min(fixed_close_dt, sunset_time_dt)
        elif fixed_close_dt:
            base_close_time_dt = fixed_close_dt
        elif sunset_time_dt:
            base_close_time_dt = sunset_time_dt

        if close_enabled:
            if config.get("enable_weekend_close", False) and is_weekend_or_holiday:
                weekend_close_dt = get_dt(self._parse_time(config.get("weekend_close_time"), time(23, 0)))
                if base_close_time_dt:
                    base_close_time_dt = max(base_close_time_dt, weekend_close_dt)
                else:
                    base_close_time_dt = weekend_close_dt

        # 3. Zufall anwenden (standardmäßig aktiviert!)
        enable_random_delay = config.get("enable_random_delay", True)
        if enable_random_delay is None:
            enable_random_delay = True
            
        random_delay_prev = config.get("random_delay_prev", 10)
        random_delay_post = config.get("random_delay_post", 10)
        
        try:
            random_delay_prev = max(0, int(random_delay_prev))
        except Exception:
            random_delay_prev = 10
            
        try:
            random_delay_post = max(0, int(random_delay_post))
        except Exception:
            random_delay_post = 10

        actual_open_time_dt = base_open_time_dt
        actual_close_time_dt = base_close_time_dt
        open_offset = 0
        close_offset = 0

        if enable_random_delay:
            # Deterministic seed for today to keep it stable
            open_seed = f"{entity_id}-{date_str}-open"
            close_seed = f"{entity_id}-{date_str}-close"
            
            if base_open_time_dt is not None:
                r_open = random.Random(open_seed)
                open_offset = r_open.randint(-random_delay_prev, random_delay_post)
                actual_open_time_dt = base_open_time_dt + timedelta(minutes=open_offset)
            
            if base_close_time_dt is not None:
                r_close = random.Random(close_seed)
                close_offset = r_close.randint(-random_delay_prev, random_delay_post)
                actual_close_time_dt = base_close_time_dt + timedelta(minutes=close_offset)

        return {
            "open_enabled": open_enabled,
            "close_enabled": close_enabled,
            "open_time": actual_open_time_dt,
            "close_time": actual_close_time_dt,
            "sunrise_time": sunrise_time_dt,
            "sunset_time": sunset_time_dt,
            "base_open_time": base_open_time_dt,
            "base_close_time": base_close_time_dt,
            "open_offset": open_offset,
            "close_offset": close_offset,
        }

    async def async_setup(self):
        await self._async_setup_schedulers()

    async def async_reload(self):
        _LOGGER.info("Blinds Manager reloading config...")
        
        # Re-sync _states reference in case store.data was replaced
        if "states" not in self.store.data:
            self.store.data["states"] = {}
        self._states = self.store.data["states"]
        
        await self._async_setup_schedulers()
        
        # Trigger immediate sun manager update in case cloud sensor updated
        try:
            await self.sun_manager._update_calculations()
        except Exception as e:
            _LOGGER.warning("Could not instantly recalculate sun intensities: %s", e)
            
        await self._update_holidays()
        await self._update_weather_forecast()
        
        # Will be called when new config comes from UI
        safe_fire_event(self.hass, "smarthome_companion_blinds_updated")
        await self._evaluate_all(is_watchdog_check=False)

    async def _async_setup_schedulers(self):
        settings = self.store.data.get("settings", {})
        interval_min = int(settings.get("watchdog_interval", 15))
        if interval_min < 1:
            interval_min = 1
            
        if self._watchdog_unsub:
            self._watchdog_unsub()
            self._watchdog_unsub = None
            
        if self._regular_unsub:
            self._regular_unsub()
            self._regular_unsub = None
            
        if self._state_change_unsub:
            self._state_change_unsub()
            self._state_change_unsub = None
            
        if self._calendar_unsub:
            self._calendar_unsub()
            self._calendar_unsub = None
            
        # Register a 1-minute regular ticker for precise scheduled automation runs
        self._regular_unsub = async_track_time_interval(
            self.hass, self._regular_loop, timedelta(minutes=1)
        )
        
        # Register watchdog based on the configured watchdog interval (fallback check)
        self._watchdog_unsub = async_track_time_interval(
            self.hass, self._watchdog_loop, timedelta(minutes=interval_min)
        )
        
        # Subscribe to immediate state changes of all configured cover entities
        cover_ids = [entity_id for entity_id in self.store.get_blinds().keys() if entity_id.startswith("cover.")]
        if cover_ids:
            self._state_change_unsub = async_track_state_change_event(
                self.hass, cover_ids, self._async_state_changed
            )

        # Subscribe to immediate state changes of all calendar entities so new appointments trigger immediate updates
        cal_states = self.hass.states.async_all("calendar")
        calendar_ids = [s.entity_id for s in cal_states]
        if calendar_ids:
            @callback
            def _on_calendar_change(event):
                new_state = event.data.get("new_state")
                if new_state is None or new_state.state in ("unavailable", "unknown"):
                    return
                self.hass.async_create_task(self._update_holidays())

            self._calendar_unsub = async_track_state_change_event(
                self.hass, calendar_ids, _on_calendar_change
            )

        # Initial call for holiday evaluation
        self.hass.async_create_task(self._update_holidays())

    def unload(self):
        for attr in ("_regular_unsub", "_watchdog_unsub", "_state_change_unsub", "_calendar_unsub"):
            unsub = getattr(self, attr, None)
            if unsub:
                unsub()
                setattr(self, attr, None)

    async def _update_holidays(self):
        async with self._holiday_update_lock:
            now = dt_util.now()
            today_iso = now.date().isoformat()
            prev_flags_date = self.store.data.get("holiday_flags_date")
            local_tz = dt_util.get_default_time_zone()
            changed = False

            all_cal_states = self.hass.states.async_all("calendar")
            settings = self.store.data.get("settings", {})
            holiday_cal_id = settings.get("globalHolidayCalendarId", "")

            for day_offset in (0, 1):
                target_date = now.date() + timedelta(days=day_offset)
                target_iso = target_date.isoformat()
                is_holiday = False
                is_vacation = False
                is_urlaub = False
                had_incomplete_data = False

                if target_date.weekday() >= 5:
                    is_holiday = True
                    is_vacation = True
                    is_urlaub = True
                else:
                    start = datetime.combine(target_date, time(0, 0), tzinfo=local_tz)
                    end = datetime.combine(target_date + timedelta(days=1), time(0, 0), tzinfo=local_tz)

                    for state_obj in all_cal_states:
                        cal_id = state_obj.entity_id
                        if state_obj.state in ("unavailable", "unknown"):
                            had_incomplete_data = True
                            continue
                        try:
                            response = await self.hass.services.async_call(
                                "calendar",
                                "get_events",
                                {
                                    "entity_id": cal_id,
                                    "start_date_time": start.isoformat(),
                                    "end_date_time": end.isoformat(),
                                },
                                blocking=True,
                                return_response=True,
                            )
                            if response and cal_id in response:
                                events = response[cal_id].get("events", [])
                                for ev in events:
                                    ev_end = ev.get("end", "")
                                    if isinstance(ev_end, dict):
                                        ev_end = ev_end.get("date", ev_end.get("dateTime", ""))
                                    ev_end_str = str(ev_end).strip()

                                    # Skip events that end exactly at local midnight of target_date
                                    if len(ev_end_str) == 10 and ev_end_str == target_iso:
                                        continue
                                    if "T" in ev_end_str or "t" in ev_end_str:
                                        parsed_end = dt_util.parse_datetime(ev_end_str)
                                        if parsed_end is not None:
                                            local_end = dt_util.as_local(parsed_end)
                                            if local_end <= start:
                                                continue

                                    summary = ev.get("summary", ev.get("message", "")) or ""
                                    desc = ev.get("description", "") or ""
                                    loc = ev.get("location", "") or ""
                                    msg = f"{summary} {desc} {loc}".lower()

                                    # Word-boundary matching prevents false positives like "ferienwohnung"
                                    has_urlaub_kw = bool(re.search(r"\burlaub\b", msg))
                                    has_ferien_kw = bool(re.search(r"\b\w*ferien\b", msg))
                                    has_feiertag_kw = bool(re.search(r"\b\w*feiertag\b", msg))

                                    if has_urlaub_kw:
                                        is_urlaub = True
                                        _LOGGER.info("BlindsManager: Urlaub erkannt am %s in '%s' (%s)", target_date, cal_id, summary)
                                    if has_ferien_kw:
                                        is_vacation = True
                                        _LOGGER.info("BlindsManager: Ferien erkannt am %s in '%s' (%s)", target_date, cal_id, summary)
                                    if (cal_id == holiday_cal_id or has_feiertag_kw) and not (has_ferien_kw or has_urlaub_kw):
                                        is_holiday = True
                                        _LOGGER.info("BlindsManager: Feiertag erkannt am %s in '%s' (%s)", target_date, cal_id, summary)
                        except Exception as e:
                            had_incomplete_data = True
                            _LOGGER.warning("BlindsManager: Fehler beim Abrufen von Kalender %s: %s", cal_id, e)

                    # Non-calendar sensors fallback (only for today)
                    holiday_sensor_id = settings.get("holiday_sensor", "")
                    if holiday_sensor_id and not holiday_sensor_id.startswith("calendar.") and target_date == now.date():
                        sensor_state = self.hass.states.get(holiday_sensor_id)
                        if sensor_state:
                            if "workday" in holiday_sensor_id.lower() and sensor_state.state.lower() == "off":
                                is_holiday = True
                            elif "workday" not in holiday_sensor_id.lower() and sensor_state.state.lower() == "on":
                                is_holiday = True

                prefix = "today" if day_offset == 0 else "tomorrow"
                # Fail-safe: if a calendar was unavailable or errored while re-checking the SAME day,
                # never clear previously verified True flags.
                if had_incomplete_data and prev_flags_date == today_iso:
                    is_holiday = is_holiday or bool(self.store.data.get(f"{prefix}_is_holiday"))
                    is_vacation = is_vacation or bool(self.store.data.get(f"{prefix}_is_vacation"))
                    is_urlaub = is_urlaub or bool(self.store.data.get(f"{prefix}_is_urlaub"))

                for suffix, new_val in (
                    ("is_holiday", is_holiday),
                    ("is_vacation", is_vacation),
                    ("is_urlaub", is_urlaub),
                ):
                    key = f"{prefix}_{suffix}"
                    if self.store.data.get(key) != new_val:
                        self.store.data[key] = new_val
                        changed = True

            if prev_flags_date != today_iso:
                self.store.data["holiday_flags_date"] = today_iso
                changed = True

            if changed:
                self.hass.async_create_task(self.store.async_save())
            safe_fire_event(self.hass, "smarthome_companion_blinds_updated")

    async def _update_weather_forecast(self):
        settings = self.store.data.get("settings", {})
        weather_entity = settings.get("irrigation_weather_entity", "weather.forecast_home")
        now = dt_util.now()
        
        if getattr(self, "_last_weather_update_hour", None) == now.hour:
            return
            
        if not self.hass.states.get(weather_entity):
            _LOGGER.debug(f"Weather entity {weather_entity} not yet available. Skipping forecast fetch.")
            return

        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_entity, "type": "hourly"},
                blocking=True,
                return_response=True,
            )

            if response and weather_entity in response:
                forecasts = response[weather_entity].get("forecast", [])
                if forecasts:
                    today_temps = []
                    today_hourly = []
                    for f in forecasts:
                        dt_str = f.get("datetime")
                        if dt_str:
                            try:
                                f_dt = dt_util.parse_datetime(dt_str)
                                if f_dt:
                                    f_dt = dt_util.as_local(f_dt)
                                    f_date = f_dt.date()
                                    # Always set cloud_cov per entry to avoid using stale value from previous iteration
                                    cloud_cov = float(f.get("cloud_coverage", 0))
                                    for t_key in ["temperature", "max_temp", "native_temperature"]:
                                        if t_key in f and f[t_key] is not None:
                                            val = float(f[t_key])
                                            today_hourly.append({"time": f_dt, "temp": val, "cloud": cloud_cov})
                                            if f_date == now.date():
                                                today_temps.append(val)
                                            break
                            except Exception:
                                pass
                    
                    if today_temps:
                        self._today_max_temp = max(today_temps)
                        self._today_max_temp_date = now.date()
                    if today_hourly:
                        self._today_hourly_forecast = today_hourly
                        self._today_hourly_forecast_date = now.date()
                        
                    self._last_weather_update_hour = now.hour
        except Exception as e:
            _LOGGER.warning("Could not fetch weather forecast for blinds heat protection: %s", e)

    async def _regular_loop(self, now):
        now = dt_util.as_local(now)
        # Aktualisiere die Wochenend-/Feiertagslogik zuverlässig während der Stunden 0 und 12
        # Nutze Datum+Stunde als Key, damit es jeden Tag erneut ausgeführt wird
        holiday_update_key = f"{now.date().isoformat()}-{now.hour}"
        if now.hour in (0, 12) and self._last_holiday_update_hour != holiday_update_key:
            self._last_holiday_update_hour = holiday_update_key
            await self._update_holidays()
        await self._update_weather_forecast()
        await self._generate_daily_plan(now)
        await self._evaluate_all(is_watchdog_check=False)

    async def _generate_daily_plan(self, now):
        if "blinds_daily_plan" not in self.store.data:
            self.store.data["blinds_daily_plan"] = {}
            
        plan_date = now.date().isoformat()
        if self.store.data.get("blinds_daily_plan_date") == plan_date and not getattr(self, "_force_plan_regeneration", False):
            return
            
        _LOGGER.info("Generating daily shading plan for %s", plan_date)
        
        self.store.data["blinds_daily_plan_date"] = plan_date
        self.store.data["blinds_daily_plan"] = {}
        
        blinds = self.store.get_blinds()
        today_max = getattr(self, "_today_max_temp", None)
        today_hourly = getattr(self, "_today_hourly_forecast", [])
        
        for entity_id, config in blinds.items():
            if not entity_id.startswith("cover.") or not config.get("enable_shading", False):
                continue
                
            plan = self._generate_shading_plan(entity_id, config, now.date())
            self.store.data["blinds_daily_plan"][entity_id] = plan
                
        self._force_plan_regeneration = False
        self.hass.async_create_task(self.store.async_save())
        safe_fire_event(self.hass, "smarthome_companion_blinds_updated")

    def _generate_shading_plan(self, entity_id, config, plan_date):
        today_hourly = getattr(self, "_today_hourly_forecast", [])
        
        plan_max = None
        plan_hourly = []
        for h in today_hourly:
            if h["time"].date() == plan_date:
                plan_hourly.append(h)
                if plan_max is None or h["temp"] > plan_max:
                    plan_max = h["temp"]
                    
        shading_start_temp = float(self.store.get_blinds().get("_global_shading_start_temp", 24.0))
        shading_max_temp = float(self.store.get_blinds().get("_global_shading_max_temp", 30.0))
        
        trigger_temp = shading_start_temp
        if plan_max is not None and plan_max > shading_start_temp:
            trigger_temp = shading_start_temp - (plan_max - shading_start_temp) * 0.5
            trigger_temp = max(shading_start_temp - 5.0, trigger_temp)
            
        time_temp_exceeds = None
        if plan_hourly:
            for i in range(len(plan_hourly) - 1):
                t1, temp1 = plan_hourly[i]["time"], plan_hourly[i]["temp"]
                t2, temp2 = plan_hourly[i+1]["time"], plan_hourly[i+1]["temp"]
                if temp1 < trigger_temp and temp2 >= trigger_temp:
                    if temp1 == temp2:
                        time_temp_exceeds = t1
                    else:
                        factor = (trigger_temp - temp1) / (max(0.1, temp2 - temp1))
                        diff = t2 - t1
                        time_temp_exceeds = t1 + timedelta(seconds=diff.total_seconds() * factor)
                    break
                elif temp1 >= trigger_temp:
                    time_temp_exceeds = t1
                    break
                    
        cloud_ok = True
        avg_cloud = None
        if plan_hourly:
            cloud_sum = 0.0
            cloud_count = 0
            for hour_data in plan_hourly:
                dt = hour_data["time"]
                if 8 <= dt.hour <= 18:
                    cloud_sum += hour_data["cloud"]
                    cloud_count += 1
            if cloud_count > 0:
                avg_cloud = cloud_sum / cloud_count

        if self.store.get_blinds().get("_global_enable_cloud_check", False) and avg_cloud is not None:
            max_cloud = float(self.store.get_blinds().get("_global_max_cloud_coverage", 70.0))
            if avg_cloud > max_cloud:
                cloud_ok = False
                    
        card_dir = config.get("cardinal_direction", config.get("direction", "sueden")).lower()
        direction_map = {
            "norden": "nord", "osten": "ost", "sueden": "sued", "westen": "west",
            "süden": "sued", "ost": "ost", "süd": "sued", "west": "west", "nord": "nord"
        }
        direction = direction_map.get(card_dir, "sued")
        
        sun_intensity = self.sun_manager.forecast_max_intensities.get(direction, 0.0)
        shading_int = config.get("shading_intensity_threshold")
        if shading_int is None:
            shading_int = float(self.store.get_blinds().get(f"_global_shading_intensity_{card_dir}", 600.0))
        else:
            shading_int = float(shading_int)
            
        enters = self.sun_manager.facade_times.get("today", {}).get(direction, {}).get("enters")
        leaves = self.sun_manager.facade_times.get("today", {}).get(direction, {}).get("leaves")
        
        if enters and plan_date > enters.date():
            day_shift = (plan_date - enters.date()).days
            enters = enters + timedelta(days=day_shift)
            if leaves is not None:
                leaves = leaves + timedelta(days=(plan_date - leaves.date()).days)
            
        is_shading = False
        target_position = None
        start_time = None
        end_time = None
        
        if plan_max is not None and plan_max >= shading_start_temp and time_temp_exceeds and enters and leaves and cloud_ok:
            if not self.store.get_blinds().get("_global_enable_solar_intensity_check", False) or sun_intensity >= shading_int:
                start_time = max(enters, time_temp_exceeds)
                if start_time < leaves:
                    is_shading = True
                    end_time = leaves
                    
                    t_factor = (plan_max - shading_start_temp) / max(0.1, shading_max_temp - shading_start_temp)
                    t_factor = max(0.0, min(1.0, t_factor))
                    
                    start_pos = float(config.get("shading_start_position", 40.0))
                    target_pos = float(config.get("shading_target_position", 0.0))
                    target_position = int(start_pos + t_factor * (target_pos - start_pos))
                    
        if is_shading:
            return {
                "shading_active": True,
                "target_position": target_position,
                "start_time": start_time.isoformat(),
                "end_time": end_time.isoformat(),
                "trigger_temp": trigger_temp,
                "today_max": plan_max,
                "max_intensity": sun_intensity,
                "avg_cloud": avg_cloud if 'avg_cloud' in locals() else None
            }
        else:
            return {
                "shading_active": False,
                "today_max": plan_max,
                "max_intensity": sun_intensity,
                "avg_cloud": avg_cloud if 'avg_cloud' in locals() else None
            }

    async def _watchdog_loop(self, now):
        now = dt_util.as_local(now)
        await self._evaluate_all(is_watchdog_check=True)

    async def _async_state_changed(self, event):
        if hasattr(event, "data"):
            data = event.data
        else:
            data = event
            
        entity_id = data.get("entity_id")
        new_state = data.get("new_state")
        if not entity_id or not new_state:
            return
            
        blinds = self.store.get_blinds()
        if entity_id in blinds:
            # We evaluate on cover state changes to instantly intercept ventilation positioning
            await self._evaluate_blind(entity_id, blinds[entity_id], is_watchdog_check=False, is_state_change=True)
            try:
                await self.store.async_save()
            except Exception as e:
                _LOGGER.error("Error saving store after state change for %s: %s", entity_id, e)

    async def _evaluate_all(self, is_watchdog_check=False, force_correction=False):
        blinds = self.store.get_blinds()
        for entity_id, config in blinds.items():
            if not entity_id.startswith("cover."):
                continue
            await self._evaluate_blind(entity_id, config, is_watchdog_check, force_correction=force_correction)
        
        # Save states once after evaluating all blinds (not per-blind)
        try:
            await self.store.async_save()
        except Exception as e:
            _LOGGER.error("Error saving store data after evaluate_all: %s", e)

    async def _clear_all_overrides(self):
        for state in self._states.values():
            state["manual_override_today"] = None
        safe_fire_event(self.hass, "smarthome_companion_blinds_updated")

    async def _evaluate_blind(self, entity_id, config, is_watchdog_check=False, is_state_change=False, force_correction=False):
        """
        Gleiche die konfigurierten UI-Parameter mit dem aktuellen Stand ab und 
        sende Service-Calls an die Rolladen-Aktorik.
        Enthält:
        - Feste / Sonnen-basierte Zeiten
        - Hitzeschutz/Beschattung
        - Lüftungsposition am Morgen
        - Manueller-Überschreibungs-Watchdog
        """
        config = self._get_effective_config(entity_id, config)
        
        if entity_id not in self._states:
            self._states[entity_id] = {
                "last_managed_position": None,
                "last_target_position": None,
                "last_known_position": None,
                "ventilation_stopped_today": None,
                "ventilation_initiated_today": None,
                "automatic_transit": False,
                "manual_override_today": None,
                "last_command_time": None,
                "was_offline": False
            }
            
        mem = self._states[entity_id]

        state_obj = self.hass.states.get(entity_id)
        if not state_obj or state_obj.state in ["unavailable", "unknown"]:
            mem["was_offline"] = True
            return
            
        current_position = state_obj.attributes.get("current_position")
        if current_position is None:
            mem["was_offline"] = True
            return
        
        try:
            current_position = int(current_position)
        except ValueError:
            mem["was_offline"] = True
            return
            
        if mem.get("last_known_position") is None:
            mem["last_known_position"] = current_position
        if mem.get("last_managed_position") is None:
            mem["last_managed_position"] = current_position
            
        shutter_was_offline = mem.get("was_offline", False)
        mem["was_offline"] = False
        
        ha_recovering = (dt_util.now() - self._started_at) < timedelta(minutes=15)
        if is_watchdog_check and not (ha_recovering or shutter_was_offline or force_correction):
            return

        now = dt_util.now()
        cover_state = state_obj.state
        
        # Reset manual override if the day has changed
        if mem.get("manual_override_today") and mem.get("manual_override_today") != now.date().isoformat():
            mem["manual_override_today"] = None
            _LOGGER.info("Resetting daily manual override for %s", entity_id)

        # Retrieve manual override configurations (enable_manual_pause is removed and always True)
        enable_manual_pause = True

        override_allow_scheduled = config.get("manual_override_allow_scheduled")
        if override_allow_scheduled is None:
            override_allow_scheduled = self.store.get_blinds().get("_global_manual_override_allow_scheduled", True)
        override_allow_scheduled = bool(override_allow_scheduled)

        override_allow_shading = config.get("manual_override_allow_shading")
        if override_allow_shading is None:
            override_allow_shading = self.store.get_blinds().get("_global_manual_override_allow_shading", True)
        override_allow_shading = bool(override_allow_shading)

        override_allow_watchdog = config.get("manual_override_allow_watchdog")
        if override_allow_watchdog is None:
            override_allow_watchdog = self.store.get_blinds().get("_global_manual_override_allow_watchdog", True)
        override_allow_watchdog = bool(override_allow_watchdog)

        # Handle automatic transit timeout
        last_cmd_time_str = mem.get("last_command_time")
        if last_cmd_time_str and mem.get("automatic_transit", False):
            try:
                last_cmd_time = dt_util.parse_datetime(last_cmd_time_str)
                if last_cmd_time and now - last_cmd_time > timedelta(minutes=3):
                    mem["automatic_transit"] = False
                    _LOGGER.info("Automatic transit timeout for %s, reset transit flag", entity_id)
            except Exception:
                mem["automatic_transit"] = False

        # Idle state position and manual action tracking
        if cover_state not in ["opening", "closing"]:
            if mem.get("automatic_transit", False):
                last_managed = mem.get("last_managed_position", current_position)
                if abs(current_position - last_managed) <= 5:
                    mem["automatic_transit"] = False
                    mem["last_known_position"] = current_position
            else:
                last_known = mem.get("last_known_position")
                if last_known is None:
                    last_known = current_position
                    mem["last_known_position"] = current_position
                
                if abs(current_position - last_known) > 5:
                    if enable_manual_pause:
                        is_opening = current_position > last_known
                        is_manual_ventilation_shading_trigger = False
                        
                        # Custom Logic: If manually opening and shading plan is active and position is 0%
                        plan = self.store.data.get("blinds_daily_plan", {}).get(entity_id, {})
                        if plan.get("shading_active"):
                            s_time_str = plan.get("start_time")
                            if s_time_str:
                                s_time = dt_util.parse_datetime(s_time_str)
                                if s_time and now >= s_time and plan.get("target_position") == 0:
                                    if is_opening and mem.get("ventilation_stopped_today") != now.date().isoformat():
                                        _LOGGER.info("Manual opening during 0%% heat protection detected for %s. Executing ventilation instead of manual override.", entity_id)
                                        is_manual_ventilation_shading_trigger = True
                                        mem["ventilation_initiated_today"] = now.date().isoformat()
                                        ventilation_position = int(config.get("ventilation_position", 59))
                                        # REGEL: Lüftung fährt NIE runter - nur hoch bis zur Lüftungsposition.
                                        if current_position < ventilation_position:
                                            self._add_trace(entity_id, "Lüftungsposition gesendet (Manuell)", ventilation_position)
                                            mem["last_managed_position"] = ventilation_position
                                            mem["automatic_transit"] = True
                                            mem["last_command_time"] = now.isoformat()
                                            await self.hass.services.async_call("cover", "set_cover_position", {"entity_id": entity_id, "position": ventilation_position}, blocking=False, context=Context())
                                        else:
                                            # Bereits höher - nichts tun, direkt als fertig markieren
                                            mem["ventilation_stopped_today"] = now.date().isoformat()
                        
                        if not is_manual_ventilation_shading_trigger:
                            times_check = self.calculate_times(entity_id, config)
                            open_time_check = times_check.get("open_time")
                            is_morning_ventilation = (
                                config.get("enable_ventilation", False)
                                and now.time() <= self._parse_time(config.get("ventilation_until"), time(10, 0))
                                and (open_time_check is None or now < open_time_check)
                            )
                            
                            if is_morning_ventilation and is_opening and mem.get("ventilation_stopped_today") != now.date().isoformat():
                                _LOGGER.info("Manual opening during morning ventilation timeframe detected for %s. Not setting manual override.", entity_id)
                            else:
                                mem["manual_override_today"] = now.date().isoformat()
                                _LOGGER.info("Manual override detected for %s. Active for the rest of today", entity_id)
                    mem["last_known_position"] = current_position
        
        last_known_pos = mem.get("last_known_position", current_position)

        # 1. Lüftungsstopp bei manueller oder automatischer Fahrt am Morgen (beim ersten Mal heute)
        vent_until = self._parse_time(config.get("ventilation_until"), time(10, 0))
        ventilation_position = int(config.get("ventilation_position", 59))

        # Lüftungszeit ist nur morgens gültig: zwischen Mitternacht und vent_until UND
        # solange die Öffnungszeit des Tages noch nicht erreicht wurde.
        # WICHTIG: Prüft ob es wirklich früh morgens ist, NICHT abends.
        times_today = self.calculate_times(entity_id, config)
        open_time_today = times_today.get("open_time")
        is_morning_ventilation_time = (
            config.get("enable_ventilation", False)
            and now.time() <= vent_until
            and (open_time_today is None or now < open_time_today)
        )

        # Backup-Sicherheit: Wenn zum ersten Mal am Morgen ein Öffnungsversuch erkannt wird,
        # senden wir direkt den Befehl, gezielt auf die Lüftungsposition zu fahren.
        # REGEL: Lüftung fährt NIE runter – nur hoch bis zur Lüftungsposition.
        if is_morning_ventilation_time and mem.get("ventilation_initiated_today") != now.date().isoformat():
            is_opening_detected = False
            if cover_state == "opening":
                is_opening_detected = True
            elif last_known_pos is not None and current_position > last_known_pos:
                is_opening_detected = True

            # Nur hochfahren zur Lüftungsposition, niemals runterfahren!
            if is_opening_detected and current_position < ventilation_position:
                mem["ventilation_initiated_today"] = now.date().isoformat()
                self._add_trace(entity_id, "Lüftungsposition gesendet (Präventiv)", ventilation_position)
                if mem.get("ventilation_logged_today") != now.date().isoformat():
                    await self._log_to_logbook(entity_id, "Der Rollladen wird gelüftet.")
                    mem["ventilation_logged_today"] = now.date().isoformat()
                mem["last_managed_position"] = ventilation_position
                mem["automatic_transit"] = True
                mem["last_command_time"] = now.isoformat()
                await self.hass.services.async_call("cover", "set_cover_position", {"entity_id": entity_id, "position": ventilation_position}, blocking=False, context=Context())
            elif is_opening_detected and current_position >= ventilation_position:
                # Bereits höher als Lüftungsposition - als abgeschlossen markieren, nichts tun
                mem["ventilation_initiated_today"] = now.date().isoformat()
                mem["ventilation_stopped_today"] = now.date().isoformat()
                _LOGGER.info("Ventilation skipped for %s: blind already at or above ventilation position (%s >= %s)", entity_id, current_position, ventilation_position)

        if is_morning_ventilation_time and mem.get("ventilation_stopped_today") != now.date().isoformat():
            is_crossing = False
            # Kreuzung nur bei Aufwärtsfahrt aus dem Bereich UNTERHALB der Lüftungsposition
            if cover_state == "opening" and current_position >= (ventilation_position - 3) and (last_known_pos is None or last_known_pos < ventilation_position):
                is_crossing = True
            elif last_known_pos is not None and last_known_pos < ventilation_position and current_position >= ventilation_position:
                is_crossing = True

            if is_crossing:
                is_manual = cover_state != "opening" and abs(mem.get("last_managed_position", current_position) - current_position) > 5
                reason = "Lüftungsstopp (manuell)" if is_manual else "Lüftungsstopp"

                self._add_trace(entity_id, reason, ventilation_position)
                mem["last_managed_position"] = ventilation_position
                mem["ventilation_stopped_today"] = now.date().isoformat()

                if mem.get("ventilation_logged_today") != now.date().isoformat():
                    await self._log_to_logbook(entity_id, "Der Rollladen wird gelüftet.")
                    mem["ventilation_logged_today"] = now.date().isoformat()
                mem["automatic_transit"] = False
                mem["last_known_position"] = current_position
                await self.hass.services.async_call("cover", "stop_cover", {"entity_id": entity_id}, blocking=False, context=Context())
                return

        has_active_override = mem.get("manual_override_today") == now.date().isoformat()

        # Reuse times_today already calculated above (avoid double computation)
        open_time_dt = open_time_today
        close_time_dt = times_today.get("close_time")
        open_enabled = times_today.get("open_enabled", False)
        close_enabled = times_today.get("close_enabled", False)

        is_night = False
        if open_time_dt and close_time_dt:
            if open_time_dt <= close_time_dt:
                if now < open_time_dt or now >= close_time_dt:
                    is_night = True
            else:
                if now >= close_time_dt and now < open_time_dt:
                    is_night = True
        elif close_time_dt and not open_time_dt:
            if now >= close_time_dt:
                is_night = True
        elif open_time_dt and not close_time_dt:
            if now < open_time_dt:
                is_night = True

        target_position = None
        action_type = None

        if is_night and close_enabled:
            target_position = 0
            action_type = "close"
        else:
            # Daytime Logic
            plan = self.store.data.get("blinds_daily_plan", {}).get(entity_id, {})
            is_shading = plan.get("shading_active", False)
            shading_target = plan.get("target_position", 0)
            shading_start = None
            shading_end = None
            if is_shading:
                start_raw = plan.get("start_time")
                end_raw = plan.get("end_time")
                shading_start = dt_util.parse_datetime(start_raw) if isinstance(start_raw, str) and start_raw else None
                shading_end = dt_util.parse_datetime(end_raw) if isinstance(end_raw, str) and end_raw else None
            
            is_shading_time = is_shading and shading_start and shading_end and shading_start <= now < shading_end
            
            # Lüftung Morgens (gleiche Bedingung wie in Abschnitt 1 oben)
            is_morning_ventilation = (
                config.get("enable_ventilation", False)
                and now.time() <= self._parse_time(config.get("ventilation_until"), time(10, 0))
                and (open_time_today is None or now < open_time_today)
            )

            if is_morning_ventilation:
                ventilation_pos = int(config.get("ventilation_position", 59))
                # REGEL: Lüftung fährt NIE runter - nur hoch bis zur Lüftungsposition.
                effective_ventilation_pos = max(ventilation_pos, current_position)
                if is_shading_time:
                    if ventilation_pos < shading_target:
                        target_position = effective_ventilation_pos
                        action_type = "ventilation"
                    else:
                        target_position = shading_target
                        action_type = "shading"
                        mem["shading_log_details"] = {
                            "Temperatur Max Heute": f"{plan.get('today_max')} °C",
                            "Sonnenintensität": f"{float(plan.get('max_intensity') or 0.0):.0f} W/m²"
                        }
                else:
                    target_position = effective_ventilation_pos
                    action_type = "ventilation"
            else:
                if is_shading_time:
                    target_position = shading_target
                    action_type = "shading"
                    mem["shading_log_details"] = {
                        "Temperatur Max Heute": f"{plan.get('today_max')} °C",
                        "Sonnenintensität": f"{float(plan.get('max_intensity') or 0.0):.0f} W/m²"
                    }
                elif open_enabled and not is_night:
                    target_position = 100
                    action_type = "open"
                elif is_shading and shading_end and now >= shading_end and (close_time_dt is None or now < close_time_dt):
                    if mem.get("last_target_position") == shading_target:
                        target_position = 100
                        action_type = "open"

        last_target_pos = mem.get("last_target_position")
        mem["last_target_position"] = target_position

        if target_position is None:
            return

        is_transition = last_target_pos is not None and last_target_pos != target_position
        
        # Evaluate manual override exceptions
        if has_active_override:
            allow_bypass = False
            
            # Exception 1: Scheduled closing times
            if is_transition and action_type in ["open", "close", "ventilation", "heat_protection_close"]:
                if override_allow_scheduled:
                    # Only bypass manual overrides when the schedule says to close (night time or heat protection close).
                    if action_type in ["close", "heat_protection_close"]:
                        allow_bypass = True
                        mem["manual_override_today"] = None
                        _LOGGER.info("Bypassing manual override for scheduled close action on %s", entity_id)
                    
            # Exception 2: Shading activated or deactivated (transition to or from shading)
            elif is_transition and (action_type == "shading" or last_target_pos == int(config.get("shading_target_position", 0))):
                if override_allow_shading:
                    allow_bypass = True
                    mem["manual_override_today"] = None
                    _LOGGER.info("Bypassing manual override for shading action on %s", entity_id)
                    
            # Exception 3: Watchdog error correction (when offline/recovering etc.)
            elif is_watchdog_check and override_allow_watchdog:
                # ha_recovering already computed at line 734 - reuse it
                if ha_recovering or shutter_was_offline or force_correction:
                    allow_bypass = True
                    _LOGGER.info(
                        "Bypassing manual override for watchdog error correction on %s (HA recovering: %s, shutter was offline: %s, forced: %s)",
                        entity_id, ha_recovering, shutter_was_offline, force_correction
                    )

            if not allow_bypass:
                # Manual override blocks automation changes
                return


        # Automatisierung und Watchdog
        settings = self.store.data.get("settings", {})
        if action_type in ["open", "close"]:
            position_threshold = 0
        else:
            position_threshold = int(settings.get("position_threshold", 5))

        if abs(current_position - target_position) > position_threshold:
            # Wenn es eine reguläre scheduled Automation Transition ist
            if is_transition:
                simulation_mgr = self.hass.data.get(DOMAIN, {}).get("simulation_manager")
                is_sim = simulation_mgr and simulation_mgr.is_active and simulation_mgr.get_blind_config(entity_id)
                trace_label = "Automation (Simulation)" if is_sim else "Automation"
                self._add_trace(entity_id, trace_label, target_position)
                mem["last_managed_position"] = target_position
                mem["automatic_transit"] = True
                mem["last_command_time"] = now.isoformat()
                await self._log_action(entity_id, action_type, target_position, is_watchdog_check=False)
                await self.hass.services.async_call("cover", "set_cover_position", {"entity_id": entity_id, "position": target_position}, blocking=False, context=Context())
            # Wenn es ein Watchdog-Check ist, wird die Position als Fallback korrigiert
            elif is_watchdog_check:
                self._add_trace(entity_id, "Watchdog: Position korrigiert", target_position)
                mem["last_managed_position"] = target_position
                mem["automatic_transit"] = True
                mem["last_command_time"] = now.isoformat()
                await self._log_action(entity_id, action_type, target_position, is_watchdog_check=True)
                await self.hass.services.async_call("cover", "set_cover_position", {"entity_id": entity_id, "position": target_position}, blocking=False, context=Context())
        elif is_watchdog_check:
            # Watchdog successfully verifying correct state (no log trace)
            pass

        # States are saved once in _evaluate_all after all blinds are processed
