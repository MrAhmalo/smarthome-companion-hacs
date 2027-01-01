"""Shared Notification & Escalation Dispatcher for SmartHome Companion."""
from __future__ import annotations

from collections import deque
from datetime import datetime, time as dtime
import logging
import time
from typing import Any

# pyrefly: ignore [missing-import]
import homeassistant.util.dt as dt_util

from .const import DOMAIN
from .util import safe_fire_event

_LOGGER = logging.getLogger(__name__)

VALID_SEVERITIES = ("info", "warning", "critical")
_DEFAULT_HISTORY_SIZE = 50


def _parse_hhmm(raw: str | None, fallback: dtime) -> dtime:
    if not raw or not isinstance(raw, str):
        return fallback
    parts = raw.strip().split(":")
    if len(parts) < 2:
        return fallback
    try:
        h = int(parts[0])
        m = int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return dtime(h, m)
    except (TypeError, ValueError):
        pass
    return fallback


def is_in_quiet_hours(now_time: dtime, start: dtime, end: dtime) -> bool:
    """Return True if `now_time` falls within `[start, end)` handling overnight wraparound."""
    if start == end:
        return False
    if start < end:
        return start <= now_time < end
    # Overnight window (e.g. 22:00 -> 07:00)
    return now_time >= start or now_time < end


def _normalize_notify_service(raw_target: str) -> str:
    target = str(raw_target or "").strip()
    if target.startswith("notify."):
        return target[len("notify.") :]
    return target


class NotificationDispatcher:
    """Central notification routing with per-key cooldown, quiet hours, and history."""

    def __init__(self, hass, store) -> None:
        self.hass = hass
        self.store = store
        self._last_sent: dict[str, float] = {}
        self._history: deque[dict[str, Any]] = deque(maxlen=_DEFAULT_HISTORY_SIZE)

    def get_config(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "enabled": True,
            "targets": [],
            "quiet_hours_enabled": True,
            "quiet_start": "22:00",
            "quiet_end": "07:00",
            "default_cooldown_s": 900,
        }
        raw = self.store.get_notification_config() if hasattr(self.store, "get_notification_config") else {}
        if isinstance(raw, dict):
            defaults.update(raw)
        if not isinstance(defaults.get("targets"), list):
            defaults["targets"] = []
        return defaults

    def get_recent_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._history)
        items.reverse()
        return items[: max(0, int(limit))]

    def clear_cooldown(self, key: str | None = None) -> None:
        if key is None:
            self._last_sent.clear()
        else:
            self._last_sent.pop(key, None)

    def _is_quiet_now(self, cfg: dict[str, Any]) -> bool:
        if not cfg.get("quiet_hours_enabled", True):
            return False
        now = dt_util.now()
        start = _parse_hhmm(cfg.get("quiet_start"), dtime(22, 0))
        end = _parse_hhmm(cfg.get("quiet_end"), dtime(7, 0))
        return is_in_quiet_hours(now.time(), start, end)

    async def async_send(
        self,
        key: str,
        title: str,
        message: str,
        *,
        severity: str = "info",
        cooldown_s: int | None = None,
        targets: list[str] | None = None,
        data: dict[str, Any] | None = None,
    ) -> bool:
        """Dispatch a notification respecting cooldown & quiet hours.

        `critical` severity always bypasses quiet hours.
        Returns True if the notification was dispatched (event + available notify services).
        """
        cfg = self.get_config()
        if not cfg.get("enabled", True):
            return False

        sev = severity.lower().strip() if isinstance(severity, str) else "info"
        if sev not in VALID_SEVERITIES:
            sev = "info"

        effective_cooldown = (
            max(0, int(cooldown_s))
            if cooldown_s is not None
            else max(0, int(cfg.get("default_cooldown_s", 900) or 0))
        )

        now_mono = time.monotonic()
        last = self._last_sent.get(key)
        if last is not None and effective_cooldown > 0 and (now_mono - last) < effective_cooldown:
            return False

        # Quiet hours suppress info/warning, NEVER critical
        if sev != "critical" and self._is_quiet_now(cfg):
            _LOGGER.debug(
                "Notification '%s' (%s) suppressed during quiet hours.", key, sev
            )
            return False

        self._last_sent[key] = now_mono
        now_iso = dt_util.now().isoformat()
        record: dict[str, Any] = {
            "key": key,
            "title": str(title),
            "message": str(message),
            "severity": sev,
            "timestamp": now_iso,
        }
        if data:
            record["data"] = dict(data)

        self._history.append(record)
        safe_fire_event(self.hass, f"{DOMAIN}_notification", record)

        resolved_targets = targets if targets is not None else cfg.get("targets", [])
        payload: dict[str, Any] = {"title": str(title), "message": str(message)}
        if data:
            payload["data"] = dict(data)

        for raw_target in resolved_targets or ():
            svc_name = _normalize_notify_service(str(raw_target))
            if not svc_name:
                continue
            if self.hass is None or not hasattr(self.hass, "services"):
                continue
            if not self.hass.services.has_service("notify", svc_name):
                _LOGGER.warning(
                    "Notification target 'notify.%s' not available; skipping.", svc_name
                )
                continue
            try:
                await self.hass.services.async_call(
                    "notify",
                    svc_name,
                    payload,
                    blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed sending notification to notify.%s: %s", svc_name, err)

        return True
