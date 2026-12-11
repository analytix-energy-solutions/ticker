"""Tests for notify-entity delivery (notify_dispatch).

Home Assistant is replacing legacy ``notify.<name>`` services with notify
entities; nfandroidtv's legacy actions raise deprecation repairs and are
removed in HA 2027.5. These tests cover how a stored ``notify.*`` target is
resolved to the action that delivers to it.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.ticker.notify_dispatch import (
    list_notify_entity_targets,
    resolve_notify_call,
)
from custom_components.ticker.recipient_notify import _async_send_push

_ER = "custom_components.ticker.notify_dispatch.er"


def _make_hass(
    services: set[tuple[str, str]],
    entities: dict[str, str] | None = None,
    friendly_names: dict[str, str] | None = None,
) -> tuple[MagicMock, MagicMock]:
    """Return (hass, entity_registry) mocks.

    services: registered (domain, service) pairs.
    entities: notify entity_id -> integration platform.
    """
    entities = entities or {}
    friendly_names = friendly_names or {}
    hass = MagicMock()
    hass.services.has_service.side_effect = lambda d, s: (d, s) in services
    hass.services.async_call = AsyncMock()

    def _state(entity_id):
        if entity_id not in entities:
            return None
        return SimpleNamespace(
            attributes={"friendly_name": friendly_names.get(entity_id)}
        )

    hass.states.get.side_effect = _state
    hass.states.async_entity_ids.side_effect = lambda domain: [
        e for e in entities if e.startswith(f"{domain}.")
    ]

    registry = MagicMock()
    registry.async_get.side_effect = lambda eid: (
        SimpleNamespace(platform=entities[eid]) if eid in entities else None
    )
    return hass, registry


def _tv_payload(data: dict | None = None) -> dict:
    payload = {"title": "Freezer", "message": "Too warm"}
    if data is not None:
        payload["data"] = data
    return payload


class TestResolveNotifyCall:
    """Routing between legacy services, adapters and notify.send_message."""

    def test_legacy_service_without_entity_is_unchanged(self):
        hass, reg = _make_hass({("notify", "mobile_app_pixel")})
        payload = _tv_payload({"actions": [{"action": "X"}]})
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = resolve_notify_call(hass, "notify.mobile_app_pixel", payload)
        assert result == ("notify", "mobile_app_pixel", payload)

    def test_nfandroidtv_entity_uses_entity_action(self):
        hass, reg = _make_hass(
            {("notify", "living_room_tv"), ("nfandroidtv", "send_message")},
            {"notify.living_room_tv": "nfandroidtv"},
        )
        payload = _tv_payload({
            "fontsize": "large",
            "position": "top-right",
            "transparency": "25%",
            "color": "red",
            "interrupt": 1,
            "duration": 16,
            # Mobile-app extras Ticker injects; the strict schema rejects them.
            "clickAction": "/ticker#history",
            "url": "/ticker#history",
            "channel": "ticker_critical",
            "priority": "high",
            "actions": [{"action": "SNOOZE"}],
        })
        with patch(_ER) as er:
            er.async_get.return_value = reg
            domain, service, data = resolve_notify_call(
                hass, "notify.living_room_tv", payload,
            )
        assert (domain, service) == ("nfandroidtv", "send_message")
        assert data == {
            "entity_id": "notify.living_room_tv",
            "title": "Freezer",
            "message": "Too warm",
            "fontsize": "large",
            "position": "top-right",
            "transparency": "25%",
            "background_color": "red",
            "interactive": True,
            "duration": 16,
        }

    def test_nfandroidtv_invalid_values_and_legacy_images_dropped(self):
        hass, reg = _make_hass(
            {("nfandroidtv", "send_message")},
            {"notify.tv": "nfandroidtv"},
        )
        payload = _tv_payload({
            "fontsize": "huge",
            "duration": 0,
            "image": {"url": "http://cam/snapshot.jpg"},
            "icon": {"media_content_id": "media-source://image/x", "media_content_type": "image/png"},
        })
        with patch(_ER) as er:
            er.async_get.return_value = reg
            _, _, data = resolve_notify_call(hass, "notify.tv", payload)
        assert "fontsize" not in data
        assert "duration" not in data
        assert "image" not in data
        assert data["icon"]["media_content_id"] == "media-source://image/x"

    def test_nfandroidtv_interactive_string_false(self):
        hass, reg = _make_hass(
            {("nfandroidtv", "send_message")},
            {"notify.tv": "nfandroidtv"},
        )
        with patch(_ER) as er:
            er.async_get.return_value = reg
            _, _, data = resolve_notify_call(
                hass, "notify.tv", _tv_payload({"interrupt": "false"}),
            )
        assert data["interactive"] is False

    def test_nfandroidtv_without_entity_action_falls_back_to_legacy(self):
        """Older HA: entity exists but nfandroidtv.send_message does not."""
        hass, reg = _make_hass(
            {("notify", "tv")},
            {"notify.tv": "nfandroidtv"},
        )
        payload = _tv_payload({"fontsize": "large"})
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = resolve_notify_call(hass, "notify.tv", payload)
        assert result == ("notify", "tv", payload)

    def test_entity_without_adapter_or_legacy_uses_send_message(self):
        """After HA removes the legacy service: generic notify.send_message."""
        hass, reg = _make_hass(set(), {"notify.kitchen_display": "other"})
        payload = _tv_payload({"anything": 1})
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = resolve_notify_call(hass, "notify.kitchen_display", payload)
        assert result == (
            "notify", "send_message",
            {"entity_id": "notify.kitchen_display", "title": "Freezer", "message": "Too warm"},
        )

    def test_entity_without_adapter_prefers_existing_legacy_service(self):
        hass, reg = _make_hass(
            {("notify", "kitchen_display")}, {"notify.kitchen_display": "other"},
        )
        payload = _tv_payload({"anything": 1})
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = resolve_notify_call(hass, "notify.kitchen_display", payload)
        assert result == ("notify", "kitchen_display", payload)

    def test_unknown_target_returns_legacy_call_for_caller_error_handling(self):
        hass, reg = _make_hass(set())
        payload = _tv_payload()
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = resolve_notify_call(hass, "notify.gone", payload)
        assert result == ("notify", "gone", payload)

    def test_non_notify_domain_passes_through(self):
        hass, reg = _make_hass(set())
        payload = {"message": "x"}
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = resolve_notify_call(hass, "persistent_notification.create", payload)
        assert result == ("persistent_notification", "create", payload)


class TestListNotifyEntityTargets:
    def test_lists_unknown_entities_and_skips_excluded_platforms(self):
        hass, reg = _make_hass(
            set(),
            {
                "notify.media_room_tv": "nfandroidtv",
                "notify.bedroom_tv": "nfandroidtv",
                "notify.ticker": "ticker",
                "notify.pixel": "mobile_app",
            },
            {"notify.bedroom_tv": "Bedroom TV"},
        )
        with patch(_ER) as er:
            er.async_get.return_value = reg
            targets = list_notify_entity_targets(hass, {"notify.media_room_tv"})
        assert targets == [{"service": "notify.bedroom_tv", "name": "Bedroom TV"}]


class TestSendPushToEntity:
    @pytest.mark.asyncio
    async def test_recipient_push_calls_nfandroidtv_action(self):
        hass, reg = _make_hass(
            {("notify", "tv"), ("nfandroidtv", "send_message")},
            {"notify.tv": "nfandroidtv"},
        )
        store = MagicMock()
        store.async_add_log = AsyncMock()
        store.get_category.return_value = None
        recipient = {
            "recipient_id": "tv",
            "name": "TV",
            "device_type": "push",
            "notify_services": [{"service": "notify.tv", "name": "TV"}],
            "delivery_format": "rich",
        }
        with patch(_ER) as er:
            er.async_get.return_value = reg
            result = await _async_send_push(
                hass, store, recipient, "cat", "Title", "Body",
                {"fontsize": "max"}, notification_id="n1",
            )
        assert result["delivered"] == ["notify.tv"]
        hass.services.async_call.assert_awaited_once()
        args = hass.services.async_call.await_args
        assert args.args[:2] == ("nfandroidtv", "send_message")
        sent = args.args[2]
        assert sent["entity_id"] == "notify.tv"
        assert sent["fontsize"] == "max"
        assert "clickAction" not in sent and "data" not in sent
