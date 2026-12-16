import copy
import importlib
import math
from decimal import Decimal
from typing import Any, Optional

from database.auth_db import get_session_identity_with_account_id
from database.settings_db import get_analyze_mode
from database.symbol import SymToken, db_session
from events import AnalyzerErrorEvent, OrderFailedEvent, OrderPlacedEvent
from restx_api.schemas import OrderSchema
from services.order_correlation_service import conclude, finish_response, prepare
from services.quotes_service import get_quotes
from services.smart_trade_rules_service import (
    PositionFetchResult,
    PositionFetchStatus,
    validate_against_smart_trade_rules,
)
from utils.broker_backpressure import BrokerBusyError
from utils.config import get_execution_buffer
from utils.constants import (
    REQUIRED_ORDER_FIELDS,
    VALID_ACTIONS,
    VALID_EXCHANGES,
    VALID_PRICE_TYPES,
    VALID_PRODUCT_TYPES,
)
from utils.event_bus import bus
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE, watch_for_unanswered_writes
from utils.logging import get_logger

# Initialize logger
logger = get_logger(__name__)

# Initialize schema
order_schema = OrderSchema()


def import_broker_module(broker_name: str) -> Any | None:
    """
    Dynamically import the broker-specific order API module.

    Args:
        broker_name: Name of the broker

    Returns:
        The imported module or None if import fails
    """
    try:
        module_path = f"broker.{broker_name}.api.order_api"
        broker_module = importlib.import_module(module_path)
        return broker_module
    except ImportError as error:
        logger.error(f"Error importing broker module '{module_path}': {error}")
        return None


def _discover_limit_price(order_data: dict[str, Any], original_data: dict[str, Any]) -> str | None:
    """Fill a zero-price LIMIT order from the current bid/ask quote."""
    if order_data.get("pricetype") != "LIMIT" or float(order_data.get("price", 0) or 0) != 0:
        return None
    success, response, _ = get_quotes(
        symbol=order_data.get("symbol"),
        exchange=order_data.get("exchange"),
        api_key=original_data.get("apikey"),
    )
    if not success:
        return None
    quote = response.get("data", {})
    action = order_data.get("action", "BUY").upper()
    reference = quote.get("ask" if action == "BUY" else "bid") or quote.get("ltp", 0)
    if reference and float(reference) > 0:
        raw_price = (
            float(reference) * (1 + get_execution_buffer())
            if action == "BUY"
            else float(reference) * (1 - get_execution_buffer())
        )
        tick_size = 0.0
        symbol_info = (
            db_session.query(SymToken)
            .filter(
                SymToken.symbol == order_data.get("symbol"),
                SymToken.exchange == order_data.get("exchange"),
            )
            .first()
        )
        if not symbol_info or not symbol_info.tick_size or symbol_info.tick_size <= 0:
            return (
                f"Cannot discover a valid LIMIT price: tick size is unavailable for "
                f"{order_data.get('symbol')} on {order_data.get('exchange')}"
            )

        tick_size = float(symbol_info.tick_size)
        ratio = raw_price / tick_size
        ticks = math.ceil(ratio - 1e-10) if action == "BUY" else math.floor(ratio + 1e-10)
        decimals = max(0, -Decimal(str(tick_size)).as_tuple().exponent)
        order_data["price"] = round(ticks * tick_size, decimals)
    return None


def _validate_smart_trade_rules(
    order_data: dict[str, Any], broker: str, auth_token: str
) -> tuple[bool, str | None]:
    broker_module = import_broker_module(broker)
    try:
        current = 0
        if broker_module and hasattr(broker_module, "get_open_position"):
            current = int(
                broker_module.get_open_position(
                    order_data.get("symbol"),
                    order_data.get("exchange"),
                    order_data.get("product", "MIS"),
                    auth_token,
                )
                or 0
            )
            status = PositionFetchStatus.SUCCESS
        else:
            status = PositionFetchStatus.NOT_SUPPORTED
        result = PositionFetchResult(quantity=current, status=status)
    except Exception as exc:
        result = PositionFetchResult(
            quantity=0, status=PositionFetchStatus.FAILED, error_message=str(exc)
        )
    return validate_against_smart_trade_rules(order_data, result, broker)


def emit_analyzer_error(request_data: dict[str, Any], error_message: str) -> dict[str, Any]:
    """Publish an analyzer error event and return the error response dict."""
    error_response = {"mode": "analyze", "status": "error", "message": error_message}

    analyzer_request = request_data.copy()
    if "apikey" in analyzer_request:
        del analyzer_request["apikey"]
    analyzer_request["api_type"] = "placeorder"

    bus.publish(
        AnalyzerErrorEvent(
            mode="analyze",
            api_type="placeorder",
            request_data=analyzer_request,
            response_data=error_response,
            error_message=error_message,
        )
    )

    return error_response


def validate_order_data(data: dict[str, Any]) -> tuple[bool, dict[str, Any] | None, str | None]:
    """
    Validate order data against required fields and valid values

    Args:
        data: Order data to validate

    Returns:
        Tuple containing:
        - Success status (bool)
        - Validated order data (dict) or None if validation failed
        - Error message (str) or None if validation succeeded
    """
    # Check for missing mandatory fields
    missing_fields = [field for field in REQUIRED_ORDER_FIELDS if field not in data]
    if missing_fields:
        return False, None, f"Missing mandatory field(s): {', '.join(missing_fields)}"

    # Validate exchange
    if "exchange" in data and data["exchange"] not in VALID_EXCHANGES:
        return False, None, f"Invalid exchange. Must be one of: {', '.join(VALID_EXCHANGES)}"

    # Convert action to uppercase and validate
    if "action" in data:
        data["action"] = data["action"].upper()
        if data["action"] not in VALID_ACTIONS:
            return (
                False,
                None,
                f"Invalid action. Must be one of: {', '.join(VALID_ACTIONS)} (case insensitive)",
            )

    # Validate price type if provided
    if "price_type" in data and data["price_type"] not in VALID_PRICE_TYPES:
        return False, None, f"Invalid price type. Must be one of: {', '.join(VALID_PRICE_TYPES)}"

    # Validate product type if provided
    if "product_type" in data and data["product_type"] not in VALID_PRODUCT_TYPES:
        return (
            False,
            None,
            f"Invalid product type. Must be one of: {', '.join(VALID_PRODUCT_TYPES)}",
        )

    # Validate and deserialize input
    try:
        order_data = order_schema.load(data)
        return True, order_data, None
    except Exception as err:
        return False, None, str(err)


def place_order_with_auth(
    order_data: dict[str, Any],
    auth_token: str,
    broker: str,
    original_data: dict[str, Any],
    emit_event: bool = True,
    prefetched_quote: dict[str, Any] | None = None,
    force_live: bool = False,
    session_identity: tuple[str | None, ...] | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Place an order using provided auth token.

    Args:
        order_data: Validated order data
        auth_token: Authentication token for the broker API
        broker: Name of the broker
        original_data: Original request data for logging
        emit_event: Whether to emit socket event (default True, set False for batch orders)
        prefetched_quote: Pre-fetched quote from batch call (optional, sandbox only)

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    order_request_data = copy.deepcopy(original_data)
    if "apikey" in order_request_data:
        order_request_data.pop("apikey", None)

    api_key = original_data.get("apikey", "")

    rules_valid, rules_error = _validate_smart_trade_rules(order_data, broker, auth_token)
    if not rules_valid:
        message = rules_error or "Smart trade validation failed"
        if get_analyze_mode():
            return False, emit_analyzer_error(original_data, message), 400
        return False, {"status": "error", "message": message}, 400

    # A position reference is reserved before the broker call. Callers that
    # omit it never reach this and keep today's response.
    tracked = None
    if order_data.get("position_ref") or order_data.get("client_order_id"):
        if get_analyze_mode() and not force_live and not api_key:
            return (
                False,
                {
                    "status": "error",
                    "message": "API key required for sandbox mode",
                    "mode": "analyze",
                },
                400,
            )
        tracked = prepare(
            api_key, order_data, force_live=force_live, identity=session_identity
        )
        if tracked.kind != "send":
            return finish_response(tracked)
        order_data.pop("broker_account_id", None)

    def _finish(success, body, code, *, uncertain=False, orderid=None, not_sent=False):
        if tracked is None:
            return success, body, code
        resolved = orderid
        if resolved is None and isinstance(body, dict):
            resolved = body.get("orderid")
        message = body.get("message") if isinstance(body, dict) else None
        outcome = conclude(
            tracked.scope,
            order_data,
            broker_success=bool(success) and not uncertain and not not_sent,
            orderid=str(resolved) if resolved else None,
            message=message,
            http_status=code,
            uncertain=uncertain,
            not_sent=not_sent,
        )
        return finish_response(outcome, body if isinstance(body, dict) else None)

    # If in analyze mode, route to sandbox for sandbox trading.
    #
    # force_live opts out, for a caller that already decided the pipe. The
    # strategy module picks live or sandbox per RUN, not per platform: two runs
    # may disagree, and the run's own mode is authoritative. Without this, an
    # operator turning the analyzer on to try something elsewhere would divert
    # a live run's exits into the sandbox, where they report success, so the
    # engine closes the leg and finalises while the real broker position is
    # left open with nothing managing it.
    #
    # The read services already have this escape, spelled `and original_data`
    # (see orderbook_service). This is the same idea made explicit, because a
    # write path should not infer intent from whether a logging argument
    # happens to be None.
    if get_analyze_mode() and not force_live:
        from services.sandbox_service import sandbox_place_order

        if not api_key:
            error_response = {
                "status": "error",
                "message": "API key required for sandbox mode",
                "mode": "analyze",
            }
            return _finish(False, error_response, 400)

        success, response, status_code = sandbox_place_order(
            order_data, api_key, original_data, prefetched_quote=prefetched_quote
        )

        if emit_event:
            bus.publish(
                OrderPlacedEvent(
                    mode="analyze",
                    api_type="placeorder",
                    strategy=order_data.get("strategy", ""),
                    symbol=order_data.get("symbol", ""),
                    exchange=order_data.get("exchange", ""),
                    action=order_data.get("action", ""),
                    quantity=int(order_data.get("quantity", 0)),
                    pricetype=order_data.get("pricetype", ""),
                    product=order_data.get("product", ""),
                    orderid=response.get("orderid", ""),
                    request_data=order_request_data,
                    response_data=response,
                    api_key=api_key,
                )
            )

        return _finish(success, response, status_code)

    # If not in analyze mode, proceed with actual order placement
    broker_module = import_broker_module(broker)
    if broker_module is None:
        error_response = {"status": "error", "message": "Broker-specific module not found"}
        bus.publish(
            OrderFailedEvent(
                mode="live",
                api_type="placeorder",
                request_data=order_request_data,
                response_data=error_response,
                api_key=api_key,
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                error_message="Broker-specific module not found",
            )
        )
        return _finish(False, error_response, 404, not_sent=True)

    price_error = _discover_limit_price(order_data, original_data)
    if price_error:
        return _finish(False, {"status": "error", "message": price_error}, 400, not_sent=True)

    unanswered: list[str] = []
    try:
        with watch_for_unanswered_writes() as unanswered:
            res, response_data, order_id = broker_module.place_order_api(order_data, auth_token)
    except BrokerBusyError as e:
        # Refused before it was sent: the broker's request queue was longer
        # than a caller may wait under the gthread worker. Never raised under
        # eventlet or the development server.
        logger.warning(f"Order not sent, broker busy: {e}")
        error_response = {"status": "error", "message": str(e)}
        bus.publish(
            OrderFailedEvent(
                mode="live",
                api_type="placeorder",
                request_data=order_request_data,
                response_data=error_response,
                api_key=api_key,
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                error_message=str(e),
            )
        )
        return _finish(False, error_response, 429, not_sent=True)
    except Exception as e:
        logger.exception(f"Error in broker_module.place_order_api: {e}")
        error_response = {
            "status": "error",
            "message": UNANSWERED_ORDER_MESSAGE
            if unanswered
            else "Failed to place order due to internal error",
        }
        bus.publish(
            OrderFailedEvent(
                mode="live",
                api_type="placeorder",
                request_data=order_request_data,
                response_data=error_response,
                api_key=api_key,
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                error_message=str(e),
            )
        )
        # place_order_api was entered. A lost transport reply is listed in
        # unanswered; any other exception can still be raised after the broker
        # accepted the order. Releasing the reservation would let a retry send
        # it again, so the row stays pending either way.
        return _finish(
            False,
            error_response,
            502 if unanswered else 500,
            uncertain=True,
        )

    if res.status == 200 and order_id:
        order_response_data = {"status": "success", "orderid": order_id}

        if emit_event:
            bus.publish(
                OrderPlacedEvent(
                    mode="live",
                    api_type="placeorder",
                    strategy=order_data.get("strategy", ""),
                    symbol=order_data.get("symbol", ""),
                    exchange=order_data.get("exchange", ""),
                    action=order_data.get("action", ""),
                    quantity=int(order_data.get("quantity", 0)),
                    pricetype=order_data.get("pricetype", ""),
                    product=order_data.get("product", ""),
                    orderid=str(order_id),
                    request_data=order_request_data,
                    response_data=order_response_data,
                    api_key=api_key,
                )
            )

        return _finish(True, order_response_data, 200, orderid=str(order_id))
    elif res.status == 200:
        message = "Broker accepted the order but did not return an order id"
        response = {"status": "pending", "message": message}
        return _finish(False, response, 200, uncertain=True)
    else:
        message = (
            (response_data.get("message") or response_data.get("emsg") or "Failed to place order")
            if isinstance(response_data, dict)
            else "Failed to place order"
        )
        if unanswered:
            # The broker caught the lost response itself and reported a failure.
            message = UNANSWERED_ORDER_MESSAGE
        error_response = {"status": "error", "message": message}
        if order_id:
            error_response["orderid"] = str(order_id)
        bus.publish(
            OrderFailedEvent(
                mode="live",
                api_type="placeorder",
                request_data=order_request_data,
                response_data=error_response,
                api_key=api_key,
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                error_message=message,
            )
        )
        if unanswered:
            return _finish(False, error_response, 502, uncertain=True, orderid=order_id or None)
        return _finish(
            False,
            error_response,
            res.status if res.status != 200 else 500,
            orderid=order_id or None,
        )


def place_order(
    order_data: dict[str, Any],
    api_key: str | None = None,
    auth_token: str | None = None,
    broker: str | None = None,
    emit_event: bool = True,
    prefetched_quote: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Place an order with the broker.
    Supports both API-based authentication and direct internal calls.

    Args:
        order_data: Order data containing all required fields
        api_key: OpenAlgo API key (for API-based calls)
        auth_token: Direct broker authentication token (for internal calls)
        broker: Direct broker name (for internal calls)
        emit_event: Whether to emit socket event (default True, set False for batch orders)
        prefetched_quote: Pre-fetched quote from batch call (optional, sandbox only).
            Skips per-order REST API quote fetch when provided.

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    original_data = copy.deepcopy(order_data)
    if api_key:
        original_data["apikey"] = api_key
        # Also add apikey to order_data for validation
        order_data["apikey"] = api_key

    # Check if order should be routed to Action Center (semi-auto mode)
    # Only check for API-based calls, not internal calls
    if api_key and not (auth_token and broker):
        from services.order_router_service import queue_order, should_route_to_pending

        # A position reference is placed by the request that reserved it.
        # Queuing it for confirmation would leave the reservation pending,
        # and the later approval would be refused as a replay.
        if not (order_data.get("position_ref") or order_data.get("client_order_id")) and should_route_to_pending(api_key, "placeorder"):
            return queue_order(api_key, original_data, "placeorder")

    # Validate the order data
    is_valid, _, error_message = validate_order_data(order_data)
    if not is_valid:
        if get_analyze_mode():
            return False, emit_analyzer_error(original_data, error_message), 400
        error_response = {"status": "error", "message": error_message}
        safe_request = {k: v for k, v in original_data.items() if k != "apikey"}
        bus.publish(
            OrderFailedEvent(
                mode="live",
                api_type="placeorder",
                request_data=safe_request,
                response_data=error_response,
                error_message=error_message,
                api_key=api_key or "",
            )
        )
        return False, error_response, 400

    # Case 1: API-based authentication
    if api_key and not (auth_token and broker):
        AUTH_TOKEN, broker_name, account, account_id = get_session_identity_with_account_id(api_key)
        if AUTH_TOKEN is None:
            error_response = {"status": "error", "message": "Invalid openalgo apikey"}
            # Skip logging for invalid API keys to prevent database flooding
            return False, error_response, 403

        return place_order_with_auth(
            order_data,
            AUTH_TOKEN,
            broker_name,
            original_data,
            emit_event,
            prefetched_quote,
            session_identity=(AUTH_TOKEN, broker_name, account, account_id),
        )

    # Case 2: Direct internal call with auth_token and broker
    elif auth_token and broker:
        return place_order_with_auth(
            order_data, auth_token, broker, original_data, emit_event, prefetched_quote
        )

    # Case 3: Invalid parameters
    else:
        error_response = {
            "status": "error",
            "message": "Either api_key or both auth_token and broker must be provided",
        }
        return False, error_response, 400
