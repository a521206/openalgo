"""Position reference reservation, replay, and book enrichment."""

import importlib.util
import sys
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

# The root conftest installs MagicMocks for cryptography and several services
# before collection. Those mocks are not packages, so importing the order
# path fails, and the service under test would be the mock. Put the real
# modules back for this file.
if not hasattr(sys.modules.get("cryptography"), "__path__"):
    for _name in [
        key
        for key in list(sys.modules)
        if key in {"argon2", "cryptography"}
        or key.startswith("argon2.")
        or key.startswith("cryptography.")
    ]:
        del sys.modules[_name]
import argon2.exceptions  # noqa: E402,F401
import cryptography.fernet  # noqa: E402,F401
import cryptography.hazmat.primitives  # noqa: E402,F401

import database  # noqa: E402

for _sub in ("settings_db", "auth_db"):
    sys.modules.pop(f"database.{_sub}", None)
    if hasattr(database, _sub):
        delattr(database, _sub)
for _name in (
    "services.place_order_service",
    "services.basket_order_service",
    "services.orderbook_service",
    "services.tradebook_service",
    "services.order_correlation_service",
    "services.order_router_service",
    "services.quotes_service",
):
    sys.modules.pop(_name, None)

from marshmallow import ValidationError  # noqa: E402
from sqlalchemy import create_engine, inspect, select  # noqa: E402

import restx_api  # noqa: E402,F401
from database import order_correlation_db as corr  # noqa: E402
from database import strategy_book_db as book  # noqa: E402
from database.order_correlation_db import (  # noqa: E402
    OrderCorrelation,
    OrderPositionBinding,
    ensure_order_correlation_tables,
)
from database.strategy_book_db import StrategyOrderTag, StrategyPosition  # noqa: E402

_schema_path = importlib.util.spec_from_file_location(
    "oa_order_schemas",
    __import__("pathlib").Path(__file__).resolve().parents[1] / "restx_api" / "schemas.py",
)
assert _schema_path is not None
assert _schema_path.loader is not None
_schemas = importlib.util.module_from_spec(_schema_path)
_schema_path.loader.exec_module(_schemas)
BasketOrderSchema = _schemas.BasketOrderSchema
OrderSchema = _schemas.OrderSchema

from services.basket_order_service import place_single_order  # noqa: E402
from services.order_correlation_service import (  # noqa: E402
    MISMATCH_MESSAGE,
    PENDING_MESSAGE,
    UNRESOLVED_MESSAGE,
    OrderScope,
    attach_correlations,
    conclude,
    prepare,
)
from services.orderbook_service import get_orderbook_with_auth  # noqa: E402
from services.place_order_service import place_order_with_auth  # noqa: E402
from services.strategy_positions_service import get_strategy_positions  # noqa: E402
from services.tradebook_service import get_tradebook_with_auth  # noqa: E402

OWNER = "corr-test-user"


def _scope(account="stable-account-id", mode="live", owner=OWNER):
    return OrderScope(owner=owner, broker="zerodha", account=account, mode=mode)


def _order(client_order_id, position_ref="pos-1", strategy="Paper", symbol="RELIANCE"):
    return {
        "apikey": "test-key",
        "strategy": strategy,
        "symbol": symbol,
        "exchange": "NSE",
        "action": "BUY",
        "quantity": 1,
        "pricetype": "MARKET",
        "product": "MIS",
        "position_ref": position_ref,
        "client_order_id": client_order_id,
    }


@pytest.fixture
def correlation_db():
    ensure_order_correlation_tables()
    book.Base.metadata.create_all(bind=book.engine)
    yield
    corr.db_session.rollback()
    book.db_session.rollback()
    corr.db_session.query(OrderCorrelation).filter_by(owner=OWNER).delete(synchronize_session=False)
    corr.db_session.query(OrderPositionBinding).filter_by(owner=OWNER).delete(
        synchronize_session=False
    )
    corr.db_session.commit()
    corr.db_session.remove()
    book.db_session.query(StrategyOrderTag).filter(
        StrategyOrderTag.orderid.like("corr-test-%")
    ).delete(synchronize_session=False)
    book.db_session.query(StrategyPosition).filter_by(user_id=OWNER).delete(
        synchronize_session=False
    )
    book.db_session.commit()
    book.db_session.remove()


def _patch_identity(monkeypatch, account="ACC1", mode_live=True):
    monkeypatch.setattr("services.order_correlation_service.verify_api_key", lambda _key: OWNER)
    monkeypatch.setattr(
        "services.order_correlation_service.get_session_identity_with_account_id",
        lambda _key: ("token", "zerodha", account, "stable-account-id"),
    )
    monkeypatch.setattr(
        "services.order_correlation_service.get_analyze_mode", lambda: not mode_live
    )
    monkeypatch.setattr("services.place_order_service.get_analyze_mode", lambda: not mode_live)
    monkeypatch.setattr(
        "services.place_order_service._validate_smart_trade_rules", lambda *_a, **_k: (True, None)
    )


def _broker(calls, orderid="OID-1", status=200, message="rejected"):
    def place_order_api(order, _token):
        calls.append(order.get("client_order_id") or order.get("symbol"))
        if status == 200:
            return SimpleNamespace(status=200), {}, orderid
        return SimpleNamespace(status=status), {"message": message}, None

    return SimpleNamespace(place_order_api=place_order_api)


# --- schema -------------------------------------------------------------------


def test_omitting_the_reference_leaves_the_order_unchanged():
    loaded = OrderSchema().load(
        {
            "apikey": "k",
            "strategy": "Python",
            "symbol": "NHPC",
            "action": "BUY",
            "exchange": "NSE",
            "quantity": 1,
        }
    )
    assert "position_ref" not in loaded
    assert "client_order_id" not in loaded


def test_authenticated_scope_uses_stable_account_id_with_legacy_lookup(monkeypatch):
    _patch_identity(monkeypatch, account="BROKER-ACCOUNT-1")

    from services.order_correlation_service import scope_for

    scope = scope_for("test-key")

    assert scope.account == "stable-account-id"
    assert scope.legacy_account == "BROKER-ACCOUNT-1"


def test_order_with_wrong_openalgo_account_id_is_refused(monkeypatch):
    _patch_identity(monkeypatch)
    order = _order("wrong-account")
    order["broker_account_id"] = "different-account-id"

    result = prepare("test-key", order)

    assert result.kind == "mismatch"
    assert "does not match" in result.message


def test_stable_scope_replays_matching_legacy_account_correlation(correlation_db):
    legacy_scope = _scope(account="BROKER-ACCOUNT-1")
    stable_scope = OrderScope(
        owner=OWNER,
        broker="zerodha",
        account="stable-account-id",
        mode="live",
        legacy_account="BROKER-ACCOUNT-1",
    )
    reserved = corr.reserve_client_order(
        legacy_scope,
        strategy="Paper",
        position_ref="legacy-pos",
        client_order_id="legacy-client",
    )
    assert reserved.kind == "reserved"
    assert (
        corr.store_outcome(
            legacy_scope,
            position_ref="legacy-pos",
            client_order_id="legacy-client",
            status=corr.STATUS_ACKNOWLEDGED,
            orderid="legacy-order",
        )
        == corr.STATUS_ACKNOWLEDGED
    )

    replay = corr.reserve_client_order(
        stable_scope,
        strategy="Paper",
        position_ref="legacy-pos",
        client_order_id="legacy-client",
    )

    assert replay.kind == "replay"
    assert replay.view.orderid == "legacy-order"
    assert (
        corr.correlations_for_orders(stable_scope, ["legacy-order"])["legacy-order"].client_order_id
        == "legacy-client"
    )


def test_a_position_reference_requires_a_client_order_id():
    with pytest.raises(ValidationError):
        OrderSchema().load(
            {
                "apikey": "k",
                "strategy": "Python",
                "symbol": "NHPC",
                "action": "BUY",
                "exchange": "NSE",
                "quantity": 1,
                "position_ref": "pos-1",
            }
        )


def test_a_basket_reference_applies_to_each_child():
    loaded = BasketOrderSchema().load(
        {
            "apikey": "k",
            "strategy": "Paper",
            "position_ref": "pos-1",
            "orders": [
                {
                    "symbol": "BHEL",
                    "exchange": "NSE",
                    "action": "BUY",
                    "quantity": 1,
                    "client_order_id": "c-1",
                },
                {
                    "symbol": "ZOMATO",
                    "exchange": "NSE",
                    "action": "SELL",
                    "quantity": 1,
                    "position_ref": "pos-2",
                    "client_order_id": "c-2",
                },
            ],
        }
    )
    assert loaded["orders"][0]["position_ref"] == "pos-1"
    assert loaded["orders"][1]["position_ref"] == "pos-2"


def test_a_basket_rejects_a_repeated_client_order_id():
    with pytest.raises(ValidationError):
        BasketOrderSchema().load(
            {
                "apikey": "k",
                "strategy": "Paper",
                "position_ref": "pos-1",
                "orders": [
                    {
                        "symbol": "BHEL",
                        "exchange": "NSE",
                        "action": "BUY",
                        "quantity": 1,
                        "client_order_id": "same",
                    },
                    {
                        "symbol": "ZOMATO",
                        "exchange": "NSE",
                        "action": "SELL",
                        "quantity": 1,
                        "client_order_id": "same",
                    },
                ],
            }
        )


# --- reservation --------------------------------------------------------------


def test_two_concurrent_reservations_send_only_one(correlation_db):
    scope = _scope()
    barrier = threading.Barrier(2)
    results = []

    def reserve():
        barrier.wait()
        results.append(
            corr.reserve_client_order(
                scope,
                strategy="Paper",
                position_ref="pos-race",
                client_order_id="race-1",
                symbol="RELIANCE",
                exchange="NSE",
                product="MIS",
            )
        )

    threads = [threading.Thread(target=reserve) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(result.kind for result in results) == ["replay", "reserved"]
    assert corr.load_correlation(scope, "pos-race", "race-1").status == "pending"


def test_replay_of_each_stored_outcome_does_not_describe_a_new_send(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    order = _order("replay-1")
    assert prepare("test-key", order).kind == "send"
    corr.store_outcome(
        _scope(),
        position_ref="pos-1",
        client_order_id="replay-1",
        status="acknowledged",
        orderid="OID-1",
    )
    again = prepare("test-key", order)
    assert again.kind == "success"
    assert again.orderid == "OID-1"

    corr.db_session.query(OrderCorrelation).filter_by(client_order_id="replay-1").update(
        {"status": "rejected", "message": "no", "orderid": None}
    )
    corr.db_session.commit()
    corr.db_session.remove()
    assert prepare("test-key", order).kind == "rejected"

    corr.db_session.query(OrderCorrelation).filter_by(client_order_id="replay-1").update(
        {"status": "unresolved", "orderid": "OID-9"}
    )
    corr.db_session.commit()
    corr.db_session.remove()
    unresolved = prepare("test-key", order)
    assert (unresolved.kind, unresolved.orderid) == ("unresolved", "OID-9")

    corr.db_session.query(OrderCorrelation).filter_by(client_order_id="replay-1").update(
        {"status": "pending", "orderid": None}
    )
    corr.db_session.commit()
    corr.db_session.remove()
    pending = prepare("test-key", order)
    assert pending.kind == "pending"
    assert pending.message == PENDING_MESSAGE


def test_a_second_strategy_cannot_reuse_the_reference(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    assert prepare("test-key", _order("bind-1", strategy="Paper")).kind == "send"
    other = prepare("test-key", _order("bind-2", strategy="Other"))
    assert other.kind == "mismatch"
    assert other.message == MISMATCH_MESSAGE


def test_client_order_id_replay_is_scoped_to_account_not_position(correlation_db):
    scope = _scope()
    assert (
        corr.reserve_client_order(
            scope, strategy="Paper", position_ref="first", client_order_id="local-id"
        ).kind
        == "reserved"
    )
    assert (
        corr.reserve_client_order(
            scope, strategy="Paper", position_ref="second", client_order_id="local-id"
        ).kind
        == "replay"
    )


def test_definedge_and_iifl_tradebooks_keep_fill_identity_and_fields():
    from broker.definedge.mapping.order_data import transform_tradebook_data as definedge_trades
    from broker.iifl.mapping.order_data import transform_tradebook_data as iifl_trades

    definedge = definedge_trades(
        [{"order_id": "D-1", "trade_id": "DT-1", "filled_qty": 2, "fill_price": 10}]
    )[0]
    iifl = iifl_trades(
        [
            {
                "AppOrderID": 12,
                "TradeID": "IT-1",
                "LastTradedQuantity": 3,
                "LastTradedPrice": 11,
                "ExchangeTransactTime": "fill-time",
                "OrderQuantity": 99,
                "OrderGeneratedDateTime": "order-time",
            }
        ]
    )[0]
    assert (definedge["tradeid"], definedge["quantity"]) == ("DT-1", 2)
    assert (iifl["tradeid"], iifl["quantity"], iifl["timestamp"]) == (
        "IT-1",
        3,
        "fill-time",
    )


def test_placeorder_sends_once_and_replays_the_acknowledgement(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "services.place_order_service.import_broker_module", lambda _name: _broker(calls)
    )
    order = _order("once-1")
    first = place_order_with_auth(order, "token", "zerodha", dict(order))
    second = place_order_with_auth(order, "token", "zerodha", dict(order))
    assert calls == ["once-1"]
    assert first[1]["status"] == "success"
    assert first[1]["orderid"] == "OID-1"
    assert second[1]["orderid"] == "OID-1"
    assert second[1]["position_ref"] == "pos-1"
    assert "position_ref" in first[1]


def test_omitting_the_reference_keeps_todays_body(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "services.place_order_service.import_broker_module",
        lambda _name: _broker(calls, "OID-plain"),
    )
    order = _order("ignored")
    order.pop("position_ref")
    order.pop("client_order_id")
    _ok, body, code = place_order_with_auth(order, "token", "zerodha", dict(order))
    assert (code, body) == (200, {"status": "success", "orderid": "OID-plain"})


def test_broker_success_without_order_id_is_not_reported_as_rejection(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "services.place_order_service.import_broker_module",
        lambda _name: _broker(calls, orderid=None),
    )
    order = _order("missing-id")
    ok, body, code = place_order_with_auth(order, "token", "zerodha", dict(order))
    assert not ok
    assert (body["status"], code) == ("pending", 200)
    assert corr.load_correlation(_scope(), "pos-1", "missing-id").status == "pending"


def test_a_failed_outcome_commit_is_unresolved_and_is_not_sent_again(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "services.place_order_service.import_broker_module",
        lambda _name: _broker(calls, "OID-lost"),
    )
    real_store = corr.store_outcome

    def fail_acknowledge(*args, **kwargs):
        if kwargs.get("status") == "acknowledged":
            return None
        return real_store(*args, **kwargs)

    monkeypatch.setattr("services.order_correlation_service.store_outcome", fail_acknowledge)
    order = _order("lost-1")
    first = place_order_with_auth(order, "token", "zerodha", dict(order))
    second = place_order_with_auth(order, "token", "zerodha", dict(order))
    assert calls == ["lost-1"]
    assert first[0] is False
    assert first[1]["status"] == "unresolved"
    assert first[1]["orderid"] == "OID-lost"
    assert first[1]["message"] == UNRESOLVED_MESSAGE
    assert first[2] == 200
    assert second[1]["status"] == "unresolved"
    stored = corr.load_correlation(_scope(), "pos-1", "lost-1")
    assert stored.status in ("unresolved", "pending")


def test_a_failed_rejection_commit_stays_pending(correlation_db, monkeypatch):
    scope = _scope()
    order = _order("rejected-write-failure")
    monkeypatch.setattr("services.order_correlation_service.verify_api_key", lambda _key: OWNER)
    monkeypatch.setattr("services.order_correlation_service.get_analyze_mode", lambda: False)
    assert prepare("test-key", order, identity=("token", "zerodha", "ACC1")).kind == "send"
    monkeypatch.setattr("services.order_correlation_service.store_outcome", lambda *_a, **_k: None)

    result = conclude(
        scope,
        order,
        broker_success=False,
        orderid=None,
        message="Rejected",
        http_status=400,
        uncertain=False,
    )

    assert result.kind == "pending"
    assert result.message == PENDING_MESSAGE


def test_an_unexpected_placement_error_keeps_the_reservation(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    calls = []

    def place_order_api(order, _token):
        calls.append(order["client_order_id"])
        raise RuntimeError("broker response could not be read")

    monkeypatch.setattr(
        "services.place_order_service.import_broker_module",
        lambda _name: SimpleNamespace(place_order_api=place_order_api),
    )
    order = _order("boom-1")
    first = place_order_with_auth(order, "token", "zerodha", dict(order))
    second = place_order_with_auth(order, "token", "zerodha", dict(order))
    assert calls == ["boom-1"]
    assert first[0] is False
    assert first[1]["status"] == "pending"
    assert first[1]["message"] == PENDING_MESSAGE
    assert first[2] == 200
    assert second[1]["status"] == "pending"
    stored = corr.load_correlation(_scope(), "pos-1", "boom-1")
    assert stored is not None
    assert stored.status == "pending"


def test_a_basket_child_exception_keeps_the_reservation(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)
    calls = []

    def place_order_api(order, _token):
        calls.append(order["client_order_id"])
        raise RuntimeError("broker response could not be read")

    broker = SimpleNamespace(place_order_api=place_order_api)
    order = _order("boom-basket")
    first = place_single_order(order, broker, "token", 1, 0)
    second = place_single_order(order, broker, "token", 1, 0)
    assert calls == ["boom-basket"]
    assert first["status"] == "pending"
    assert first["message"] == PENDING_MESSAGE
    assert second["status"] == "pending"
    stored = corr.load_correlation(_scope(), "pos-1", "boom-basket")
    assert stored is not None
    assert stored.status == "pending"


def test_a_partial_basket_retry_sends_neither_child_again(correlation_db, monkeypatch):
    _patch_identity(monkeypatch)

    def place_order_api(order, _token):
        place_order_api.calls.append(order["symbol"])
        if order["symbol"] == "NO":
            return SimpleNamespace(status=400), {"message": "rejected"}, None
        return SimpleNamespace(status=200), {}, "OID-YES"

    place_order_api.calls = []
    broker = SimpleNamespace(place_order_api=place_order_api)
    accepted = _order("basket-yes", symbol="YES")
    rejected = _order("basket-no", symbol="NO")
    first_yes = place_single_order(accepted, broker, "token", 2, 0)
    first_no = place_single_order(rejected, broker, "token", 2, 1)
    place_single_order(accepted, broker, "token", 2, 0)
    place_single_order(rejected, broker, "token", 2, 1)
    assert place_order_api.calls == ["YES", "NO"]
    assert first_yes["status"] == "success"
    assert first_yes["orderid"] == "OID-YES"
    assert first_no["status"] == "error"
    assert "orderid" not in first_no


def test_books_keep_each_account_and_mode_on_its_own_mapping(correlation_db, monkeypatch):
    live = _scope(account="ACC1", mode="live")
    other = _scope(account="ACC2", mode="live")
    analyze = _scope(account="ACC1", mode="analyze")
    for scope, client, orderid in (
        (live, "live-1", "SAME"),
        (other, "other-1", "SAME"),
        (analyze, "analyze-1", "SAME"),
    ):
        assert (
            corr.reserve_client_order(
                scope,
                strategy=scope.account + scope.mode,
                position_ref="pos-book",
                client_order_id=client,
                symbol="RELIANCE",
                exchange="NSE",
                product="MIS",
            ).kind
            == "reserved"
        )
        corr.store_outcome(
            scope,
            position_ref="pos-book",
            client_order_id=client,
            status="acknowledged",
            orderid=orderid,
        )

    def show(account, analyze_on):
        monkeypatch.setattr(
            "services.order_correlation_service.get_session_identity_with_account_id",
            lambda _key: ("token", "zerodha", account, "stable-account-id"),
        )
        monkeypatch.setattr(
            "services.order_correlation_service.get_analyze_mode", lambda: analyze_on
        )
        rows = [{"orderid": "SAME", "symbol": "RELIANCE"}]
        attach_correlations(rows, "test-key")
        return rows[0]

    monkeypatch.setattr("services.order_correlation_service.verify_api_key", lambda _key: OWNER)
    live_row = show("ACC1", False)
    other_row = show("ACC2", False)
    analyze_row = show("ACC1", True)
    plain = [{"orderid": "OTHER"}]
    attach_correlations(plain, "test-key")
    assert live_row["strategy"] == "ACC1live"
    assert live_row["client_order_id"] == "live-1"
    assert other_row["client_order_id"] == "other-1"
    assert analyze_row["client_order_id"] == "analyze-1"
    assert "position_ref" not in plain[0]
    assert book.get_order_tag("SAME") is None


def test_orderbook_and_tradebook_attach_only_the_callers_mapping(correlation_db, monkeypatch):
    scope = _scope()
    corr.reserve_client_order(
        scope,
        strategy="Paper",
        position_ref="pos-read",
        client_order_id="read-1",
        symbol="RELIANCE",
        exchange="NSE",
        product="MIS",
    )
    corr.store_outcome(
        scope,
        position_ref="pos-read",
        client_order_id="read-1",
        status="acknowledged",
        orderid="OID-READ",
    )
    monkeypatch.setattr("database.settings_db.get_analyze_mode", lambda: False)
    monkeypatch.setattr("services.order_correlation_service.verify_api_key", lambda _key: OWNER)
    monkeypatch.setattr(
        "services.order_correlation_service.get_session_identity_with_account_id",
        lambda _key: ("token", "zerodha", "ACC1", "stable-account-id"),
    )
    monkeypatch.setattr("services.order_correlation_service.get_analyze_mode", lambda: False)
    monkeypatch.setattr(
        "services.orderbook_service.import_broker_module",
        lambda _name: {
            "get_order_book": lambda _token: {"orders": []},
            "map_order_data": lambda order_data: [{"orderid": "OID-READ", "symbol": "RELIANCE"}],
            "calculate_order_statistics": lambda _orders: {},
            "transform_order_data": lambda orders: orders,
        },
    )
    monkeypatch.setattr(
        "services.tradebook_service.import_broker_module",
        lambda _name: {
            "get_trade_book": lambda _token: {"trades": []},
            "map_trade_data": lambda trade_data: [
                {"orderid": "OID-READ", "tradeid": "T-1", "symbol": "RELIANCE"}
            ],
            "transform_tradebook_data": lambda trades: trades,
        },
    )
    _ok, orderbook, _code = get_orderbook_with_auth("token", "zerodha", {"apikey": "test-key"})
    _ok, tradebook, _code = get_tradebook_with_auth("token", "zerodha", {"apikey": "test-key"})
    order = orderbook["data"]["orders"][0]
    trade = tradebook["data"][0]
    assert order["position_ref"] == "pos-read"
    assert order["client_order_id"] == "read-1"
    assert trade["strategy"] == "Paper"
    assert trade["tradeid"] == "T-1"


@pytest.mark.parametrize(
    ("book", "fetch_name", "label"),
    [
        ("orderbook", "get_order_book", "Order book"),
        ("tradebook", "get_trade_book", "Trade book"),
    ],
)
def test_books_report_broker_503_as_temporarily_unavailable(monkeypatch, book, fetch_name, label):
    service = importlib.import_module(f"services.{book}_service")
    monkeypatch.setattr("database.settings_db.get_analyze_mode", lambda: False)
    request = httpx.Request("GET", "https://api.kite.trade")

    def unavailable(_token):
        httpx.Response(503, request=request).raise_for_status()

    monkeypatch.setattr(service, "import_broker_module", lambda _broker: {fetch_name: unavailable})

    success, payload, status_code = getattr(service, f"get_{book}_with_auth")("token", "zerodha")
    assert success is False
    assert status_code == 503
    assert payload == {
        "status": "error",
        "message": f"The broker API is temporarily unavailable. {label} data could not be "
        "refreshed; please try again shortly.",
    }


def test_strategy_positions_keep_opposing_strategy_fills_separate(correlation_db, monkeypatch):
    scope = _scope()
    for strategy, pos_ref, client_id, order_id in (
        ("Orderflow", "of-leg", "of-client", "OID-OF"),
        ("Other", "other-leg", "other-client", "OID-OTHER"),
    ):
        corr.reserve_client_order(
            scope,
            strategy=strategy,
            position_ref=pos_ref,
            client_order_id=client_id,
            symbol="NIFTY",
            exchange="NFO",
            product="NRML",
        )
        corr.store_outcome(
            scope,
            position_ref=pos_ref,
            client_order_id=client_id,
            status="acknowledged",
            orderid=order_id,
        )

    trades = [
        {
            "tradeid": "T-OF",
            "orderid": "OID-OF",
            "symbol": "NIFTY",
            "exchange": "NFO",
            "product": "NRML",
            "action": "BUY",
            "quantity": 65,
        },
        {
            "tradeid": "T-OTHER",
            "orderid": "OID-OTHER",
            "symbol": "NIFTY",
            "exchange": "NFO",
            "product": "NRML",
            "action": "SELL",
            "quantity": 65,
        },
    ]
    monkeypatch.setattr(
        "services.strategy_positions_service.get_session_identity_with_account_id",
        lambda _key: ("token", "zerodha", "ACC1", "stable-account-id"),
    )
    monkeypatch.setattr("services.strategy_positions_service.scope_for", lambda *_a, **_k: scope)
    monkeypatch.setattr(
        "services.strategy_positions_service.get_tradebook_with_auth",
        lambda *_a, **_k: (True, {"data": trades}, 200),
    )
    monkeypatch.setattr(
        "services.strategy_positions_service.get_orderbook_with_auth",
        lambda *_a, **_k: (
            True,
            {
                "data": {
                    "orders": [
                        {
                            "orderid": "OID-OF",
                            "quantity": 65,
                            "filledqty": 65,
                            "order_status": "complete",
                        },
                        {
                            "orderid": "OID-OTHER",
                            "quantity": 65,
                            "filledqty": 65,
                            "order_status": "complete",
                        },
                    ]
                }
            },
            200,
        ),
    )

    ok, orderflow, _ = get_strategy_positions("test-key", "Orderflow")
    trades.clear()
    ok_peer, peer, _ = get_strategy_positions("test-key", "Other")

    assert ok and ok_peer
    assert orderflow["positions"][0]["quantity"] == 65
    assert peer["positions"] == []
    assert orderflow["reconciliation_status"] == "complete"
    assert peer["reconciliation_status"] == "incomplete"


@pytest.mark.parametrize(
    ("side", "status", "expected_quantity", "expected_state"),
    [
        ("BUY", "open", 30, "incomplete"),
        ("BUY", "cancelled", 30, "complete"),
        ("BUY", "complete", 65, "complete"),
        ("BOGUS", "complete", 65, "incomplete"),
    ],
)
def test_strategy_positions_require_valid_terminal_fill_evidence(
    correlation_db,
    monkeypatch,
    side,
    status,
    expected_quantity,
    expected_state,
):
    scope = _scope()
    corr.reserve_client_order(
        scope,
        strategy="Paper",
        position_ref="owned-leg",
        client_order_id="owned-client",
        symbol="NIFTY",
        exchange="NFO",
        product="NRML",
    )
    corr.store_outcome(
        scope,
        position_ref="owned-leg",
        client_order_id="owned-client",
        status="acknowledged",
        orderid="OID-OWNED",
    )
    trades = [
        {
            "tradeid": "T-OWNED",
            "orderid": "OID-OWNED",
            "symbol": "NIFTY",
            "exchange": "NFO",
            "product": "NRML",
            "action": side,
            "quantity": expected_quantity,
        }
    ]
    orders = [
        {
            "orderid": "OID-OWNED",
            "quantity": expected_quantity,
            "filled_quantity": expected_quantity,
            "order_status": status,
        }
    ]
    monkeypatch.setattr(
        "services.strategy_positions_service.get_session_identity_with_account_id",
        lambda _key: ("token", "zerodha", "ACC1", "stable-account-id"),
    )
    monkeypatch.setattr("services.strategy_positions_service.scope_for", lambda *_a, **_k: scope)
    monkeypatch.setattr(
        "services.strategy_positions_service.get_tradebook_with_auth",
        lambda *_a, **_k: (True, {"data": trades}, 200),
    )
    monkeypatch.setattr(
        "services.strategy_positions_service.get_orderbook_with_auth",
        lambda *_a, **_k: (True, {"data": {"orders": orders}}, 200),
    )

    if status == "complete" and side == "BUY":
        orders[0].update(order_status="open", filled_quantity=30)
        trades[0]["quantity"] = 30
        assert (
            get_strategy_positions("test-key", "Paper")[1]["reconciliation_status"] == "incomplete"
        )
        orders[0].update(order_status="complete", filled_quantity=65)
        trades[:] = [
            {**trades[0], "quantity": 30},
            {**trades[0], "tradeid": "T-REMAINDER", "quantity": 35},
        ]

    ok, report, _ = get_strategy_positions("test-key", "Paper")

    assert ok
    assert report["reconciliation_status"] == expected_state
    if side == "BOGUS":
        assert report["positions"] == []
    else:
        trades.clear()
        orders.clear()
        ok, rolled_over, _ = get_strategy_positions("test-key", "Paper")
        assert ok
        assert rolled_over["positions"] == []
        assert rolled_over["reconciliation_status"] == "incomplete"


@pytest.mark.parametrize(
    ("order_quantity", "trade_quantity", "requested_quantity"),
    [(None, None, 65), (30, 65, 65), (30, 30, 65)],
)
def test_strategy_positions_rejects_missing_or_conflicting_cumulative_fill_evidence(
    correlation_db,
    monkeypatch,
    order_quantity,
    trade_quantity,
    requested_quantity,
):
    scope = _scope()
    corr.reserve_client_order(
        scope,
        strategy="Paper",
        position_ref="owned-leg",
        client_order_id="owned-client",
        symbol="NIFTY",
        exchange="NFO",
        product="NRML",
    )
    corr.store_outcome(
        scope,
        position_ref="owned-leg",
        client_order_id="owned-client",
        status="acknowledged",
        orderid="OID-OWNED",
    )
    orders = [{"orderid": "OID-OWNED", "quantity": requested_quantity, "order_status": "complete"}]
    if order_quantity is not None:
        orders[0]["filled_quantity"] = order_quantity
    trades = (
        []
        if trade_quantity is None
        else [
            {
                "tradeid": "T-OWNED",
                "orderid": "OID-OWNED",
                "symbol": "NIFTY",
                "exchange": "NFO",
                "product": "NRML",
                "action": "BUY",
                "quantity": trade_quantity,
            }
        ]
    )
    monkeypatch.setattr(
        "services.strategy_positions_service.get_session_identity_with_account_id",
        lambda _key: ("token", "zerodha", "ACC1", "stable-account-id"),
    )
    monkeypatch.setattr("services.strategy_positions_service.scope_for", lambda *_a, **_k: scope)
    monkeypatch.setattr(
        "services.strategy_positions_service.get_tradebook_with_auth",
        lambda *_a, **_k: (True, {"data": trades}, 200),
    )
    monkeypatch.setattr(
        "services.strategy_positions_service.get_orderbook_with_auth",
        lambda *_a, **_k: (True, {"data": {"orders": orders}}, 200),
    )

    ok, report, _ = get_strategy_positions("test-key", "Paper")

    assert ok
    assert report["reconciliation_status"] == "incomplete"
    if trade_quantity is None:
        assert report["positions"] == []
    trades.clear()
    orders.clear()
    assert get_strategy_positions("test-key", "Paper")[1]["reconciliation_status"] == "incomplete"


def test_book_correlation_uses_the_dispatch_session_snapshot(correlation_db, monkeypatch):
    scope = _scope(account="ACC1")
    corr.reserve_client_order(
        scope,
        strategy="Paper",
        position_ref="pos-snapshot",
        client_order_id="snapshot-1",
        symbol="RELIANCE",
        exchange="NSE",
        product="MIS",
    )
    corr.store_outcome(
        scope,
        position_ref="pos-snapshot",
        client_order_id="snapshot-1",
        status="acknowledged",
        orderid="OID-SNAPSHOT",
    )
    monkeypatch.setattr("services.order_correlation_service.verify_api_key", lambda _key: OWNER)
    monkeypatch.setattr("services.order_correlation_service.get_analyze_mode", lambda: False)
    monkeypatch.setattr(
        "services.order_correlation_service.get_session_identity_with_account_id",
        lambda _key: (_ for _ in ()).throw(AssertionError("session was re-read")),
    )

    rows = [{"orderid": "OID-SNAPSHOT"}]
    attach_correlations(rows, "test-key", identity=("token", "zerodha", "ACC1"))

    assert rows[0]["position_ref"] == "pos-snapshot"


def test_a_flat_strategy_leg_does_not_drop_the_correlation(correlation_db):
    scope = _scope()
    corr.reserve_client_order(
        scope,
        strategy="Paper",
        position_ref="pos-old",
        client_order_id="old-1",
        symbol="RELIANCE",
        exchange="NSE",
        product="CNC",
    )
    old = datetime.now() - book._TAG_RETENTION - timedelta(days=2)
    corr.db_session.query(OrderCorrelation).filter_by(client_order_id="old-1").update(
        {"created_at": old}
    )
    corr.db_session.commit()
    corr.db_session.remove()
    book.db_session.add(
        StrategyOrderTag(
            orderid="corr-test-prune-tag",
            user_id=OWNER,
            strategy="Paper",
            symbol="RELIANCE",
            exchange="NSE",
            product="CNC",
            created_at=old,
        )
    )
    book.db_session.add(
        StrategyPosition(
            user_id=OWNER,
            strategy="Paper",
            symbol="RELIANCE",
            exchange="NSE",
            product="CNC",
            quantity=0,
        )
    )
    book.db_session.commit()
    book.db_session.remove()
    corr.db_session.commit()
    corr.db_session.remove()

    book._prune_old_tags()

    assert corr.load_correlation(scope, "pos-old", "old-1") is not None
    assert (
        book.db_session.query(StrategyOrderTag).filter_by(orderid="corr-test-prune-tag").count()
        == 0
    )
    book.db_session.query(StrategyPosition).filter_by(user_id=OWNER, strategy="Paper").delete(
        synchronize_session=False
    )
    book.db_session.commit()
    book.db_session.remove()


def test_existing_database_index_migration_preserves_and_reports_cross_position_duplicates(
    tmp_path,
):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-correlation.db'}")
    corr.Base.metadata.create_all(bind=engine)
    scoped_index = next(
        index
        for index in OrderCorrelation.__table__.indexes
        if index.name == "uq_order_correlation_client_scope"
    )
    scoped_index.drop(bind=engine)
    with engine.begin() as connection:
        connection.execute(
            OrderCorrelation.__table__.insert(),
            [
                {
                    "owner": "migration-test",
                    "broker": "iifl",
                    "account": "A1",
                    "mode": "live",
                    "strategy": "Paper",
                    "position_ref": position_ref,
                    "client_order_id": "reused-id",
                    "status": "acknowledged",
                    "orderid": orderid,
                }
                for position_ref, orderid in (("pos-1", "OID-1"), ("pos-2", "OID-2"))
            ],
        )

    with pytest.raises(ValueError, match="duplicate IDs exist across position references"):
        ensure_order_correlation_tables(bound_engine=engine)

    with engine.connect() as connection:
        rows = connection.execute(
            select(OrderCorrelation.id).where(OrderCorrelation.client_order_id == "reused-id")
        ).all()
        assert len(rows) == 2
        assert "uq_order_correlation_client_scope" not in {
            index["name"] for index in inspect(engine).get_indexes("order_correlations")
        }
    with engine.begin() as connection:
        connection.execute(
            OrderCorrelation.__table__.delete().where(OrderCorrelation.orderid == "OID-2")
        )
    ensure_order_correlation_tables(bound_engine=engine)
    assert "uq_order_correlation_client_scope" in {
        index["name"] for index in inspect(engine).get_indexes("order_correlations")
    }
    engine.dispose()


def test_upgrade_creates_correlation_tables_without_rebuilding_tags(correlation_db, monkeypatch):
    import upgrade.migrate_order_correlation as migration

    corr.Base.metadata.drop_all(bind=corr.engine)
    monkeypatch.setattr(migration, "get_database_url", lambda: "sqlite:///:memory:")
    monkeypatch.setattr(sys, "argv", ["migrate_order_correlation.py"])

    assert migration.main() == 0
    present = corr.tables_present()
    assert present == {"order_position_bindings": True, "order_correlations": True}
    inspector = inspect(book.engine)
    columns = {column["name"] for column in inspector.get_columns("strategy_order_tags")}
    assert {"applied_quantity", "applied_notional", "orderid"} <= columns
    unique_columns = [
        constraint.get("column_names")
        for constraint in inspector.get_unique_constraints("strategy_order_tags")
    ]
    unique_columns += [
        index.get("column_names")
        for index in inspector.get_indexes("strategy_order_tags")
        if index.get("unique")
    ]
    assert ["orderid"] in unique_columns
