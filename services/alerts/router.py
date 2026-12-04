"""Turning order events into alerts, and alerts into deliveries.

Both steps are run by ``subscribers/alert_subscriber.py`` on the event bus:

1. ``alert_for`` reads an order event and, if it belongs to an alert group,
   returns the ``AlertRaisedEvent`` to publish.
2. ``receivers`` names the channels that group is routed to, switched on, so
   the alert is published only when somebody wants it and handed only to
   those channels.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

from events.alert_events import AlertRaisedEvent
from events.base import OrderEvent
from services.alerts.categories import CATEGORY_BY_TOPIC
from services.alerts.channels.base import AlertChannel
from services.alerts.settings import settings_for

_rejection_lock = threading.Lock()
_seen_rejections: dict[tuple[str, str, str, str, str], None] = {}


def alert_for(event: OrderEvent) -> AlertRaisedEvent | None:
    """The alert an order event raises, or None when it raises none."""
    if event.topic == "order.update":
        status = event.order_status.strip().lower()
        if status not in {"rejected", "failed", "error", "expired"}:
            return None
        identity = (
            event.mode,
            event.broker,
            event.request_data.get("user_id", ""),
            event.orderid,
            "expired" if status == "expired" else "failed",
        )
        if event.orderid:
            with _rejection_lock:
                if identity in _seen_rejections:
                    return None
                _seen_rejections[identity] = None
                if len(_seen_rejections) > 10000:
                    _seen_rejections.pop(next(iter(_seen_rejections)))
        request_data = {
            "user_id": event.request_data.get("user_id", ""),
            "symbol": event.symbol,
            "action": event.action,
            "exchange": event.exchange,
            "quantity": event.quantity,
            "pricetype": event.pricetype,
            "product": event.product,
        }
        response_data = {
            "status": "error",
            "orderid": event.orderid,
            "message": event.rejection_reason or status.title(),
            "mode": event.mode,
        }
        return AlertRaisedEvent(
            mode=event.mode,
            api_type="placeorder",
            request_data=request_data,
            response_data=response_data,
            api_key=event.api_key,
            category="orders_failed",
            source_topic=event.topic,
        )
    category = CATEGORY_BY_TOPIC.get(event.topic)
    if category is None:
        return None
    return AlertRaisedEvent(
        mode=event.mode,
        api_type=event.api_type,
        request_data=event.request_data,
        response_data=event.response_data,
        api_key=event.api_key,
        category=category,
        source_topic=event.topic,
    )


def receivers(category: str, channels: Iterable[AlertChannel]) -> list[AlertChannel]:
    """The channels that are on and receive ``category``, in registry order.

    A channel may still decline an alert it is given, by its own rules: a
    stopped Telegram bot, an unpaired WhatsApp device.
    """
    return [channel for channel in channels if settings_for(channel).receives(category)]


def deliver(channel: AlertChannel, alert: AlertRaisedEvent) -> bool:
    """Hand ``alert`` to ``channel`` if the trader routed its group there.

    Returns:
        Whether the channel was given the alert.
    """
    if not receivers(alert.category, (channel,)):
        return False
    channel.deliver(alert)
    return True
