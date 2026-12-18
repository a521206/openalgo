"""Strategy-attributed positions built from durable broker trade evidence."""

from datetime import UTC, datetime
from math import isfinite
from typing import Any

from database.auth_db import get_session_identity_with_account_id
from database.order_correlation_db import (
    STATUS_ACKNOWLEDGED,
    STATUS_REJECTED,
    correlations_for_orders,
    correlations_for_strategy,
    persist_strategy_position_fills,
    persist_strategy_position_orders,
    strategy_position_fills,
    strategy_position_orders,
)
from services.order_correlation_service import scope_for
from services.orderbook_service import get_orderbook_with_auth
from services.strategy_position_projection import signed_fill_quantity
from services.tradebook_service import get_tradebook_with_auth

_FILLED_STATUSES = {"complete", "completed", "filled", "executed"}
_TERMINAL_STATUSES = _FILLED_STATUSES | {"cancelled", "canceled", "rejected"}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    return result if isfinite(result) else None


def _terminal_fill_total(order: dict[str, Any]) -> float | None:
    status = order.get("order_status") or order.get("status")
    if not isinstance(status, str) or (status := status.strip().lower()) not in _TERMINAL_STATUSES:
        return None
    quantities = []
    for name in ("filled_quantity", "filledqty", "filled_qty", "traded_quantity", "tradedqty"):
        if name in order and order[name] not in (None, ""):
            quantity = _number(order[name])
            if quantity is None or quantity < 0:
                return None
            quantities.append(quantity)
    if not quantities or any(abs(value - quantities[0]) > 1e-9 for value in quantities[1:]):
        return None
    filled = quantities[0]
    if status in _FILLED_STATUSES:
        requested = next(
            (
                _number(order[name])
                for name in ("quantity", "qty", "OrderQuantity")
                if order.get(name) not in (None, "")
            ),
            None,
        )
        if requested is None or requested <= 0 or abs(requested - filled) > 1e-9:
            return None
    return filled


def get_strategy_positions(api_key: str, strategy: str) -> tuple[bool, dict[str, Any], int]:
    identity = get_session_identity_with_account_id(api_key)
    token, broker, _legacy_account, _account_id = identity
    scope = scope_for(api_key, identity=identity)
    if token is None or broker is None or scope is None:
        return False, {"status": "error", "message": "Invalid API key or broker session"}, 403

    if scope.mode == "analyze":
        from services.sandbox_service import sandbox_get_orderbook, sandbox_get_tradebook

        original = {"apikey": api_key}
        trade_ok, trades_response, code = sandbox_get_tradebook(api_key, original)
    else:
        trade_ok, trades_response, code = get_tradebook_with_auth(token, broker)
    if not trade_ok:
        return False, trades_response, code
    trades = trades_response.get("data")
    if not isinstance(trades, list) or not all(isinstance(row, dict) for row in trades):
        return False, {"status": "error", "message": "Invalid trade book response"}, 502
    persist_strategy_position_fills(scope, trades)

    if scope.mode == "analyze":
        order_ok, orders_response, order_code = sandbox_get_orderbook(api_key, original)
    else:
        order_ok, orders_response, order_code = get_orderbook_with_auth(token, broker)
    if not order_ok:
        return False, orders_response, order_code
    order_data = orders_response.get("data")
    orders = order_data.get("orders") if isinstance(order_data, dict) else None
    if not isinstance(orders, list) or not all(isinstance(row, dict) for row in orders):
        return False, {"status": "error", "message": "Invalid order book response"}, 502

    durable = strategy_position_fills(scope)
    order_rows = {str(row["orderid"]): row for row in orders if row.get("orderid")}
    order_ids = {str(row["orderid"]) for row in durable if row.get("orderid")}
    correlations = correlations_for_orders(scope, list(order_ids | order_rows.keys()))
    visible_totals = {
        order_id: _terminal_fill_total(row)
        for order_id, row in order_rows.items()
        if order_id in correlations
    }
    persist_strategy_position_orders(
        scope, {order_id: total for order_id, total in visible_totals.items() if total is not None}
    )

    fills_by_order: dict[str, float] = {}
    grouped: dict[tuple[str, str, str, str], float] = {}
    unattributed = []
    incomplete = any(not row.get("tradeid") for row in trades)
    for fill in durable:
        order_id = str(fill.get("orderid") or "")
        match = correlations.get(order_id)
        if match is None:
            unattributed.append(fill)
            continue
        if match.strategy != strategy:
            continue
        signed_quantity = signed_fill_quantity(
            fill.get("action", fill.get("side")),
            fill.get("quantity", fill.get("qty", fill.get("tradedqty"))),
        )
        exchange, symbol = fill.get("exchange"), fill.get("symbol")
        if (
            signed_quantity is None
            or not isinstance(exchange, str)
            or not isinstance(symbol, str)
            or not exchange
            or not symbol
        ):
            incomplete = True
            continue
        fills_by_order[order_id] = fills_by_order.get(order_id, 0.0) + abs(signed_quantity)
        key = (exchange, symbol, str(fill.get("product") or ""), match.position_ref)
        grouped[key] = grouped.get(key, 0.0) + signed_quantity

    strategy_orders = correlations_for_strategy(scope, strategy)
    durable_totals = strategy_position_orders(
        scope, [row.orderid for row in strategy_orders if row.orderid]
    )
    for order in strategy_orders:
        if order.status == STATUS_REJECTED:
            continue
        if order.status != STATUS_ACKNOWLEDGED or order.orderid is None:
            incomplete = True
            continue
        known = durable_totals.get(order.orderid)
        visible = visible_totals.get(order.orderid, known)
        if (
            known is None
            or visible != known
            or abs(known - fills_by_order.get(order.orderid, 0.0)) > 1e-9
        ):
            incomplete = True

    positions = [
        {
            "exchange": exchange,
            "symbol": symbol,
            "product": product,
            "position_ref": position_ref or None,
            "quantity": quantity,
        }
        for (exchange, symbol, product, position_ref), quantity in grouped.items()
        if quantity
    ]
    return (
        True,
        {
            "status": "success",
            "strategy": strategy,
            "account_id": scope.account,
            "positions": positions,
            "unattributed_fills": unattributed,
            "evidence_timestamp": datetime.now(UTC).isoformat(),
            "reconciliation_status": "incomplete" if incomplete else "complete",
        },
        200,
    )
