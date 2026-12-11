"""Resolve a stored ``notify.*`` target to the action that delivers to it.

Ticker stores push targets as ``notify.<name>`` strings. Historically these
were always legacy notify *services*. Home Assistant is migrating
integrations to notify *entities* and deprecating their legacy services
(e.g. Notifications for Android TV / Fire TV raises
``deprecated_notify_action_*`` repairs; the legacy actions are removed in
HA 2027.5). A notify entity usually shares the ``notify.<name>`` id of the
legacy service it replaces, so existing recipient configs keep working:

1. The target is a notify entity whose integration provides its own
   entity action with richer options (see ``_ENTITY_ADAPTERS``): call that
   action, mapping the legacy ``data`` options onto its schema.
2. A legacy notify service with that name exists: call it unchanged
   (mobile_app and every other integration behave exactly as before).
3. The target is a notify entity without an adapter: call the generic
   ``notify.send_message`` (title + message only; ``data`` is dropped).
4. Otherwise fall through to the legacy call so the caller's existing
   ServiceNotFound / HomeAssistantError handling reports the failure.

Pure resolution only: this module never calls a service itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)

NOTIFY_DOMAIN = "notify"

# --- Notifications for Android TV / Fire TV (nfandroidtv) -----------------
# Allowed values mirror notifications_android_tv.Notifications, which the
# nfandroidtv.send_message schema validates against. Invalid values are
# dropped (the legacy service only logged a warning for them) so that one
# bad option does not make HA reject the whole notification.
_NFA_POSITIONS = ("bottom-right", "bottom-left", "top-right", "top-left", "center")
_NFA_FONTSIZES = ("small", "medium", "large", "max")
_NFA_TRANSPARENCIES = ("0%", "25%", "50%", "75%", "100%")
_NFA_BKG_COLORS = (
    "grey", "black", "indigo", "green", "red", "cyan", "teal", "amber", "pink",
)


def _nfa_media(value: Any) -> dict[str, Any] | None:
    """Return a media-selector value, or None if *value* is not one.

    nfandroidtv.send_message only accepts media-source references
    (``{"media_content_id": ..., "media_content_type": ...}``). The legacy
    ``{"url": ...}`` / ``{"path": ...}`` forms have no equivalent and are
    dropped.
    """
    if isinstance(value, dict) and value.get("media_content_id"):
        return value
    return None


def _nfa_duration(value: Any) -> Any:
    """Return a positive duration accepted by cv.positive_time_period."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        seconds = int(value.strip())
        return seconds if seconds > 0 else None
    if isinstance(value, dict):  # e.g. {"seconds": 16} from the UI selector
        return value
    return None


def _build_nfandroidtv(entity_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Map a legacy notify payload onto nfandroidtv.send_message."""
    service_data: dict[str, Any] = {
        "entity_id": entity_id,
        "message": payload.get("message", ""),
    }
    if payload.get("title"):
        service_data["title"] = payload["title"]

    data = payload.get("data")
    if not isinstance(data, dict):
        return service_data

    dropped: list[str] = []

    def _choice(key: str, allowed: tuple[str, ...], *sources: str) -> None:
        for src in sources:
            if src in data:
                if data[src] in allowed:
                    service_data[key] = data[src]
                else:
                    dropped.append(src)
                return

    _choice("position", _NFA_POSITIONS, "position")
    _choice("fontsize", _NFA_FONTSIZES, "fontsize")
    _choice("transparency", _NFA_TRANSPARENCIES, "transparency")
    _choice("background_color", _NFA_BKG_COLORS, "background_color", "color")

    if "duration" in data:
        duration = _nfa_duration(data["duration"])
        if duration is None:
            dropped.append("duration")
        else:
            service_data["duration"] = duration

    for src in ("interactive", "interrupt"):
        if src in data:
            value = data[src]
            if isinstance(value, str):
                value = value.strip().lower() in ("1", "true", "yes", "on")
            service_data["interactive"] = bool(value)
            break

    for key in ("image", "icon"):
        if key in data:
            media = _nfa_media(data[key])
            if media is None:
                dropped.append(key)
            else:
                service_data[key] = media

    if dropped:
        _LOGGER.debug(
            "Dropped unsupported nfandroidtv options for %s: %s",
            entity_id, ", ".join(dropped),
        )
    return service_data


# platform -> (domain, service, payload builder)
_ENTITY_ADAPTERS: dict[
    str, tuple[str, str, Callable[[str, dict[str, Any]], dict[str, Any]]]
] = {
    "nfandroidtv": ("nfandroidtv", "send_message", _build_nfandroidtv),
}


def _notify_entity_platform(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return the integration behind a notify entity, or None if not one."""
    entry = er.async_get(hass).async_get(entity_id)
    platform = getattr(entry, "platform", None) if entry else None
    return platform if isinstance(platform, str) else None


def is_notify_entity(hass: HomeAssistant, entity_id: str) -> bool:
    """Return True if *entity_id* is a notify entity known to HA."""
    if not entity_id.startswith(f"{NOTIFY_DOMAIN}."):
        return False
    if _notify_entity_platform(hass, entity_id):
        return True
    return hass.states.get(entity_id) is not None


# Platforms whose notify entities are not offered as recipient targets:
# Ticker's own entity (would loop back into Ticker), and mobile_app, whose
# legacy notify.mobile_app_* services remain the full-featured path
# (actions, channels, critical alerts) and are already listed.
_PICKER_EXCLUDED_PLATFORMS = frozenset({"ticker", "mobile_app"})


def list_notify_entity_targets(
    hass: HomeAssistant, known: set[str],
) -> list[dict[str, str]]:
    """Return notify entities usable as push targets that are not in *known*.

    Each item is ``{"service": entity_id, "name": friendly name}``. Entities
    whose id is already in *known* (a legacy service of the same name, or
    an already-assigned target) are skipped.
    """
    targets: list[dict[str, str]] = []
    for entity_id in sorted(hass.states.async_entity_ids(NOTIFY_DOMAIN)):
        if entity_id in known:
            continue
        if _notify_entity_platform(hass, entity_id) in _PICKER_EXCLUDED_PLATFORMS:
            continue
        state = hass.states.get(entity_id)
        name = (state.attributes.get("friendly_name") if state else None) or entity_id
        targets.append({"service": entity_id, "name": str(name)})
    return targets


def resolve_notify_call(
    hass: HomeAssistant,
    service_id: str,
    payload: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    """Return ``(domain, service, service_data)`` for delivering *payload*.

    Args:
        hass: Home Assistant instance.
        service_id: Stored target, e.g. ``notify.mobile_app_pixel`` or
            ``notify.living_room_tv``.
        payload: Legacy-style notify payload (``message``, ``title``,
            optional ``data``) as built by the formatting helpers.

    Returns:
        The action to call and its service data.
    """
    domain, _, name = service_id.partition(".")
    if domain != NOTIFY_DOMAIN or not name:
        return domain, name, payload

    platform = _notify_entity_platform(hass, service_id)
    adapter = _ENTITY_ADAPTERS.get(platform) if platform else None
    if adapter and hass.services.has_service(adapter[0], adapter[1]):
        adapter_domain, adapter_service, build = adapter
        return adapter_domain, adapter_service, build(service_id, payload)

    if hass.services.has_service(NOTIFY_DOMAIN, name):
        return NOTIFY_DOMAIN, name, payload

    if platform or hass.states.get(service_id) is not None:
        service_data: dict[str, Any] = {
            "entity_id": service_id,
            "message": payload.get("message", ""),
        }
        if payload.get("title"):
            service_data["title"] = payload["title"]
        return NOTIFY_DOMAIN, "send_message", service_data

    return NOTIFY_DOMAIN, name, payload
