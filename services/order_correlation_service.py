"""Reserve a position reference before an order is sent, and replay it later.

The broker is called only after the pending row has been committed. A second
request for the same client order id receives the stored outcome, or pending
when that outcome is not stored yet, and is not sent again.
"""

from dataclasses import dataclass
from typing import Any, TypedDict

from database.auth_db import get_session_identity_with_account_id, verify_api_key
from database.order_correlation_db import (
    STATUS_ACKNOWLEDGED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_UNRESOLVED,
    CorrelationView,
    correlations_for_orders,
    release_pending,
    reserve_client_order,
    store_outcome,
)
from database.settings_db import get_analyze_mode


class OrderData(TypedDict, total=False):
    apikey: str
    strategy: str
    position_ref: str
    client_order_id: str
    broker_account_id: str
    symbol: str
    exchange: str
    product: str
    orderid: str


class OrderResult(TypedDict, total=False):
    symbol: str
    status: str
    exchange: str
    product: str
    orderid: str
    message: str
    position_ref: str
    client_order_id: str

PENDING_MESSAGE = (
    "This order was already submitted and the result is not stored yet. "
    "Check the order book before placing it again."
)
UNRESOLVED_MESSAGE = (
    "The broker accepted this order, but its strategy mapping was not stored. "
    "Reconcile it from the order book before placing it again."
)
MISMATCH_MESSAGE = "This position is already linked to another strategy."
ACCOUNT_ID_MISMATCH_MESSAGE = "The authenticated OpenAlgo account does not match the configured account ID."
NO_SESSION_MESSAGE = "Log in to your broker before placing an order for this position."
RESERVE_FAILED_MESSAGE = "This order could not be reserved. Place it again."


@dataclass(frozen=True)
class OrderScope:
    """The authenticated user, stable brokerage account, and order mode."""

    owner: str
    broker: str
    account: str
    mode: str
    legacy_account: str | None = None


@dataclass
class Outcome:
    """A reservation decision or a stored placement result."""

    kind: str  # send, success, pending, unresolved, rejected, mismatch, unavailable, failed
    scope: OrderScope | None = None
    orderid: str | None = None
    message: str | None = None
    http_status: int | None = None
    position_ref: str | None = None
    client_order_id: str | None = None
    strategy: str | None = None


def scope_for(
    api_key: str | None,
    *,
    force_live: bool = False,
    identity: tuple[str | None, ...] | None = None,
) -> OrderScope | None:
    """The scope of this API key's broker session, or None when there is none."""
    if not api_key:
        return None
    owner = verify_api_key(api_key)
    if not owner:
        return None
    session_identity = identity or get_session_identity_with_account_id(api_key)
    if len(session_identity) >= 4:
        _token, broker, legacy_account, account_id = session_identity[:4]
    else:
        _token, broker, legacy_account = session_identity
        account_id = legacy_account
    if not broker or not account_id:
        return None
    mode = "live" if force_live or not get_analyze_mode() else "analyze"
    return OrderScope(
        owner=str(owner),
        broker=str(broker),
        account=str(account_id),
        mode=mode,
        legacy_account=str(legacy_account) if legacy_account else None,
    )


def _refs(order: OrderData) -> tuple[str, str]:
    return order.get("position_ref", ""), order.get("client_order_id", "")


def prepare(
    api_key: str | None,
    order: OrderData,
    *,
    force_live: bool = False,
    identity: tuple[str | None, ...] | None = None,
) -> Outcome:
    """Reserve this order, or return the outcome that should be replayed.

    ``kind == "send"`` is the only result that may call the broker. The
    reservation is already committed in that case.
    """
    position_ref, client_order_id = _refs(order)
    if not position_ref or not client_order_id:
        return Outcome(
            kind="failed",
            message="A position reference needs a client order id.",
            http_status=400,
            position_ref=position_ref or None,
            client_order_id=client_order_id or None,
        )
    scope = scope_for(api_key, force_live=force_live, identity=identity)
    if scope is None:
        return Outcome(
            kind="unavailable",
            message=NO_SESSION_MESSAGE,
            http_status=400,
            position_ref=position_ref,
            client_order_id=client_order_id,
        )
    expected_account_id = order.get("broker_account_id")
    if expected_account_id and str(expected_account_id) != scope.account:
        return Outcome(
            kind="mismatch", scope=scope, message=ACCOUNT_ID_MISMATCH_MESSAGE,
            http_status=409, position_ref=position_ref, client_order_id=client_order_id,
        )
    result = reserve_client_order(
        scope,
        strategy=str(order.get("strategy") or ""),
        position_ref=position_ref,
        client_order_id=client_order_id,
        symbol=str(order.get("symbol") or ""),
        exchange=str(order.get("exchange") or ""),
        product=str(order.get("product") or ""),
    )
    if result.kind == "reserved":
        return Outcome(
            kind="send",
            scope=scope,
            position_ref=position_ref,
            client_order_id=client_order_id,
            strategy=str(order.get("strategy") or ""),
        )
    if result.kind == "replay" and result.view is not None:
        return _from_view(scope, result.view)
    if result.kind == "failed":
        return Outcome(
            kind="failed",
            scope=scope,
            message=RESERVE_FAILED_MESSAGE,
            http_status=400,
            position_ref=position_ref,
            client_order_id=client_order_id,
        )
    return Outcome(
        kind="mismatch",
        scope=scope,
        message=MISMATCH_MESSAGE,
        http_status=400,
        position_ref=position_ref,
        client_order_id=client_order_id,
        strategy=result.bound_strategy,
    )


def conclude(
    scope: OrderScope,
    order: OrderData,
    *,
    broker_success: bool,
    orderid: str | None,
    message: str | None,
    http_status: int | None,
    uncertain: bool,
    not_sent: bool = False,
) -> Outcome:
    """Store the broker's answer on the pending reservation, then describe it.

    An accepted order whose outcome commit fails is unresolved. An uncertain
    send with no order id stays pending so a replay will not send it again.
    When the order was not sent, the pending row is removed so the same
    client order id can be placed again.
    """
    position_ref, client_order_id = _refs(order)
    orderid = str(orderid) if orderid else None
    if not_sent:
        release_pending(scope, position_ref=position_ref, client_order_id=client_order_id)
        return Outcome(
            kind="rejected",
            scope=scope,
            message=message or "Failed to place order",
            http_status=http_status or 400,
            position_ref=position_ref,
            client_order_id=client_order_id,
        )
    if uncertain and not orderid:
        return Outcome(
            kind="pending",
            scope=scope,
            message=PENDING_MESSAGE,
            http_status=200,
            position_ref=position_ref,
            client_order_id=client_order_id,
        )
    if uncertain and orderid:
        status = store_outcome(
            scope,
            position_ref=position_ref,
            client_order_id=client_order_id,
            status=STATUS_UNRESOLVED,
            orderid=orderid,
            message=UNRESOLVED_MESSAGE,
            http_status=200,
        )
        if status == STATUS_ACKNOWLEDGED:
            return _success(scope, position_ref, client_order_id, orderid)
        return _unresolved(scope, position_ref, client_order_id, orderid)

    if broker_success and orderid:
        status = store_outcome(
            scope,
            position_ref=position_ref,
            client_order_id=client_order_id,
            status=STATUS_ACKNOWLEDGED,
            orderid=orderid,
            http_status=200,
        )
        if status == STATUS_ACKNOWLEDGED:
            return _success(scope, position_ref, client_order_id, orderid)
        if status is None:
            status = store_outcome(
                scope,
                position_ref=position_ref,
                client_order_id=client_order_id,
                status=STATUS_UNRESOLVED,
                orderid=orderid,
                message=UNRESOLVED_MESSAGE,
                http_status=200,
            )
        if status == STATUS_ACKNOWLEDGED:
            return _success(scope, position_ref, client_order_id, orderid)
        return _unresolved(scope, position_ref, client_order_id, orderid)

    status = store_outcome(
        scope,
        position_ref=position_ref,
        client_order_id=client_order_id,
        status=STATUS_REJECTED,
        orderid=orderid,
        message=message or "Failed to place order",
        http_status=http_status or 400,
    )
    if status is None:
        return Outcome(
            kind="pending",
            scope=scope,
            message=PENDING_MESSAGE,
            http_status=200,
            position_ref=position_ref,
            client_order_id=client_order_id,
        )
    return Outcome(
        kind="rejected",
        scope=scope,
        orderid=orderid,
        message=message or "Failed to place order",
        http_status=http_status or 400,
        position_ref=position_ref,
        client_order_id=client_order_id,
    )


def as_tuple(outcome: Outcome) -> tuple[bool, dict[str, Any], int]:
    """The placeorder response for a reservation that was not newly sent."""
    body = _identity(outcome)
    if outcome.kind == "success":
        body["status"] = "success"
        body["orderid"] = outcome.orderid
        return True, body, 200
    if outcome.kind == "pending":
        body["status"] = "pending"
        body["message"] = PENDING_MESSAGE
        return False, body, 200
    if outcome.kind == "unresolved":
        body["status"] = "unresolved"
        body["message"] = UNRESOLVED_MESSAGE
        if outcome.orderid:
            body["orderid"] = outcome.orderid
        return False, body, 200
    body["status"] = "error"
    body["message"] = outcome.message or "Failed to place order"
    if outcome.orderid:
        body["orderid"] = outcome.orderid
    return False, body, outcome.http_status or 400


def child_result(order: OrderData, outcome: Outcome) -> OrderResult:
    """One basket child's result, including a replayed outcome."""
    success, body, _code = as_tuple(outcome)
    result = {
        "symbol": order.get("symbol", "Unknown"),
        "status": body["status"],
    }
    if order.get("exchange"):
        result["exchange"] = order.get("exchange", "")
    if order.get("product"):
        result["product"] = order.get("product", "")
    if body.get("orderid"):
        result["orderid"] = body["orderid"]
    if body.get("message") and not success:
        result["message"] = body["message"]
    if outcome.position_ref:
        result["position_ref"] = outcome.position_ref
    if outcome.client_order_id:
        result["client_order_id"] = outcome.client_order_id
    return result


def finish_response(
    outcome: Outcome, prior: dict[str, Any] | None = None
) -> tuple[bool, dict[str, Any], int]:
    """The placeorder tuple, keeping a sandbox mode flag from the prior body."""
    success, body, code = as_tuple(outcome)
    if isinstance(prior, dict) and prior.get("mode"):
        body["mode"] = prior["mode"]
    return success, body, code


def attach_correlations(
    rows: list[dict[str, Any]],
    api_key: str | None,
    *,
    identity: tuple[str | None, ...] | None = None,
) -> None:
    """Add strategy, position_ref, and client_order_id where this scope stored them.

    Rows with no correlation are left unchanged. The position book is not
    passed here.
    """
    if not api_key or not rows:
        return
    scope = scope_for(api_key, identity=identity)
    if scope is None:
        return
    order_ids = [
        str(row.get("orderid")) for row in rows if isinstance(row, dict) and row.get("orderid")
    ]
    found = correlations_for_orders(scope, order_ids)
    if not found:
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        match = found.get(str(row.get("orderid") or ""))
        if match is None:
            continue
        row["strategy"] = match.strategy
        row["position_ref"] = match.position_ref
        row["client_order_id"] = match.client_order_id


def _identity(outcome: Outcome) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if outcome.position_ref:
        body["position_ref"] = outcome.position_ref
    if outcome.client_order_id:
        body["client_order_id"] = outcome.client_order_id
    return body


def _success(
    scope: OrderScope, position_ref: str, client_order_id: str, orderid: str | None
) -> Outcome:
    return Outcome(
        kind="success",
        scope=scope,
        orderid=orderid,
        http_status=200,
        position_ref=position_ref,
        client_order_id=client_order_id,
    )


def _unresolved(
    scope: OrderScope, position_ref: str, client_order_id: str, orderid: str | None
) -> Outcome:
    return Outcome(
        kind="unresolved",
        scope=scope,
        orderid=orderid,
        message=UNRESOLVED_MESSAGE,
        http_status=200,
        position_ref=position_ref,
        client_order_id=client_order_id,
    )


def _from_view(scope: OrderScope, view: CorrelationView) -> Outcome:
    if view.status == STATUS_ACKNOWLEDGED:
        return _success(scope, view.position_ref, view.client_order_id, view.orderid)
    if view.status == STATUS_UNRESOLVED:
        return _unresolved(scope, view.position_ref, view.client_order_id, view.orderid)
    if view.status == STATUS_PENDING:
        return Outcome(
            kind="pending",
            scope=scope,
            message=PENDING_MESSAGE,
            http_status=200,
            position_ref=view.position_ref,
            client_order_id=view.client_order_id,
        )
    if view.status == STATUS_REJECTED:
        return Outcome(
            kind="rejected",
            scope=scope,
            orderid=view.orderid,
            message=view.message or "Failed to place order",
            http_status=view.http_status or 400,
            position_ref=view.position_ref,
            client_order_id=view.client_order_id,
        )
    return Outcome(
        kind="pending",
        scope=scope,
        message=PENDING_MESSAGE,
        http_status=200,
        position_ref=view.position_ref,
        client_order_id=view.client_order_id,
    )
