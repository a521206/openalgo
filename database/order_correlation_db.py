"""Order correlation for a position reference.

This is not the strategy fill book. Fills are still applied from
``strategy_order_tags`` by broker order id alone, and those events do not
carry the brokerage account. A position reference is stored here, scoped by
the OpenAlgo user, broker, brokerage account, and live or analyzer mode, and
read back onto the order book and trade book.

A client order id is reserved by inserting a ``pending`` row and committing
it before the order is sent. The unique key is what stops a second request
from sending the same id. A reservation that never reached the broker is
released so the same id can be tried again. An outcome that was stored is
kept: a flat strategy position is not a close signal for one reference.
"""

import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import scoped_session, sessionmaker

from database.engine_factory import create_db_engine
from utils.logging import get_logger

logger = get_logger(__name__)


class OrderScope(Protocol):
    @property
    def owner(self) -> str: ...

    @property
    def broker(self) -> str: ...

    @property
    def account(self) -> str: ...

    @property
    def mode(self) -> str: ...

    @property
    def legacy_account(self) -> str | None: ...


BINDING_TABLE = "order_position_bindings"
CORRELATION_TABLE = "order_correlations"

STATUS_PENDING = "pending"
STATUS_ACKNOWLEDGED = "acknowledged"
STATUS_REJECTED = "rejected"
STATUS_UNRESOLVED = "unresolved"
VISIBLE_STATUSES = (STATUS_ACKNOWLEDGED, STATUS_UNRESOLVED)

engine = create_db_engine()
db_session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
Base = declarative_base()


class OrderPositionBinding(Base):
    """The strategy a position reference was first reserved under."""

    __tablename__ = BINDING_TABLE
    __table_args__ = (
        UniqueConstraint(
            "owner",
            "broker",
            "account",
            "mode",
            "position_ref",
            name="uq_order_position_binding",
        ),
    )

    id = Column(Integer, primary_key=True)
    owner = Column(String(255), nullable=False)
    broker = Column(String(64), nullable=False)
    account = Column(String(255), nullable=False, default="")
    mode = Column(String(16), nullable=False)
    position_ref = Column(String(64), nullable=False)
    strategy = Column(String(120), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class OrderCorrelation(Base):
    """One reserved client order id and the outcome of sending it."""

    __tablename__ = CORRELATION_TABLE
    __table_args__ = (
        Index(
            "ix_order_correlations_order",
            "owner",
            "broker",
            "account",
            "mode",
            "orderid",
        ),
        Index(
            "uq_order_correlation_client_scope",
            "owner",
            "broker",
            "account",
            "mode",
            "client_order_id",
            unique=True,
        ),
    )

    id = Column(Integer, primary_key=True)
    owner = Column(String(255), nullable=False)
    broker = Column(String(64), nullable=False)
    account = Column(String(255), nullable=False, default="")
    mode = Column(String(16), nullable=False)
    strategy = Column(String(120), nullable=False)
    position_ref = Column(String(64), nullable=False)
    client_order_id = Column(String(64), nullable=False)
    status = Column(String(20), nullable=False, default=STATUS_PENDING)
    orderid = Column(String(64), nullable=True)
    symbol = Column(String(64), nullable=False, default="")
    exchange = Column(String(20), nullable=False, default="")
    product = Column(String(20), nullable=False, default="")
    message = Column(String(500), nullable=True)
    http_status = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now)


class StrategyPositionFill(Base):
    """Durable broker trade evidence, including fills without an owner mapping."""

    __tablename__ = "strategy_trade_evidence"
    __table_args__ = (
        UniqueConstraint(
            "owner", "broker", "account", "mode", "trade_id", name="uq_strategy_position_fill"
        ),
    )

    id = Column(Integer, primary_key=True)
    owner = Column(String(255), nullable=False)
    broker = Column(String(64), nullable=False)
    account = Column(String(255), nullable=False)
    mode = Column(String(16), nullable=False)
    trade_id = Column(String(128), nullable=False)
    payload = Column(Text, nullable=False)


class StrategyPositionOrder(Base):
    """Validated terminal fill totals retained after broker book rollover."""

    __tablename__ = "strategy_terminal_order_evidence"
    __table_args__ = (
        UniqueConstraint(
            "owner", "broker", "account", "mode", "orderid", name="uq_strategy_position_order"
        ),
    )

    id = Column(Integer, primary_key=True)
    owner = Column(String(255), nullable=False)
    broker = Column(String(64), nullable=False)
    account = Column(String(255), nullable=False)
    mode = Column(String(16), nullable=False)
    orderid = Column(String(64), nullable=False)
    filled_quantity = Column(Float, nullable=False)


def ensure_order_correlation_tables(bound_engine: Any = None) -> None:
    """Create correlation tables and the account-scoped replay index.

    Startup and the upgrade script both call this. It does not alter
    ``strategy_order_tags``, pending fills, or strategy positions. Legacy
    duplicate client IDs block index creation rather than losing correlations.
    """
    target_engine = bound_engine or engine
    Base.metadata.create_all(bind=target_engine)
    key_columns = (
        OrderCorrelation.owner,
        OrderCorrelation.broker,
        OrderCorrelation.account,
        OrderCorrelation.mode,
        OrderCorrelation.client_order_id,
    )
    with target_engine.connect() as connection:
        duplicates = connection.execute(
            select(*key_columns)
            .group_by(*key_columns)
            .having(func.count(OrderCorrelation.id) > 1)
            .limit(1)
        ).first()
    if duplicates:
        raise ValueError(
            "Cannot add account-scoped client_order_id uniqueness: duplicate IDs exist "
            "across position references. Resolve these rows before retrying the migration."
        )
    next(
        index
        for index in OrderCorrelation.__table__.indexes
        if index.name == "uq_order_correlation_client_scope"
    ).create(bind=target_engine, checkfirst=True)


def tables_present(bound_engine: Any = None) -> dict[str, bool]:
    """Whether each correlation table already exists."""
    from sqlalchemy import inspect

    names = set(inspect(bound_engine or engine).get_table_names())
    return {
        BINDING_TABLE: BINDING_TABLE in names,
        CORRELATION_TABLE: CORRELATION_TABLE in names,
    }


def persist_strategy_position_fills(scope: OrderScope, rows: list[dict[str, Any]]) -> None:
    """Upsert fetched trades; retaining old rows survives broker tradebook rollover."""
    if not rows:
        return
    try:
        for row in rows:
            trade_id = str(row.get("tradeid") or "")
            if not trade_id:
                continue
            stored = (
                db_session.query(StrategyPositionFill)
                .filter_by(
                    owner=scope.owner,
                    broker=scope.broker,
                    account=scope.account,
                    mode=scope.mode,
                    trade_id=trade_id,
                )
                .one_or_none()
            )
            payload = json.dumps(row, separators=(",", ":"), default=str)
            if stored is None:
                db_session.add(
                    StrategyPositionFill(
                        owner=scope.owner,
                        broker=scope.broker,
                        account=scope.account,
                        mode=scope.mode,
                        trade_id=trade_id,
                        payload=payload,
                    )
                )
            else:
                stored.payload = payload
        db_session.commit()
    except Exception:
        db_session.rollback()
        logger.exception("Could not persist strategy position fills")
        raise
    finally:
        db_session.remove()


def strategy_position_fills(scope: OrderScope) -> list[dict[str, Any]]:
    """Read the durable fill evidence for one authenticated account scope."""
    try:
        rows = (
            db_session.query(StrategyPositionFill)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=scope.account,
                mode=scope.mode,
            )
            .order_by(StrategyPositionFill.id)
            .all()
        )
        return [json.loads(row.payload) for row in rows]
    finally:
        db_session.remove()


def persist_strategy_position_orders(scope: OrderScope, totals: dict[str, float]) -> None:
    if not totals:
        return
    try:
        for order_id, filled in totals.items():
            stored = (
                db_session.query(StrategyPositionOrder)
                .filter_by(
                    owner=scope.owner,
                    broker=scope.broker,
                    account=scope.account,
                    mode=scope.mode,
                    orderid=order_id,
                )
                .one_or_none()
            )
            if stored is None:
                db_session.add(
                    StrategyPositionOrder(
                        owner=scope.owner,
                        broker=scope.broker,
                        account=scope.account,
                        mode=scope.mode,
                        orderid=order_id,
                        filled_quantity=filled,
                    )
                )
            else:
                stored.filled_quantity = max(stored.filled_quantity, filled)
        db_session.commit()
    except Exception:
        db_session.rollback()
        logger.exception("Could not persist strategy position order evidence")
        raise
    finally:
        db_session.remove()


def strategy_position_orders(scope: OrderScope, order_ids: list[str]) -> dict[str, float]:
    if not order_ids:
        return {}
    try:
        rows = (
            db_session.query(StrategyPositionOrder)
            .filter(
                *_scope_filter(StrategyPositionOrder, scope),
                StrategyPositionOrder.orderid.in_(order_ids),
            )
            .all()
        )
        return {row.orderid: row.filled_quantity for row in rows}
    finally:
        db_session.remove()


@dataclass(frozen=True)
class CorrelationView:
    """A correlation row detached from the session."""

    status: str
    orderid: str | None
    message: str | None
    http_status: int | None
    position_ref: str
    client_order_id: str
    strategy: str
    symbol: str
    exchange: str
    product: str


@dataclass(frozen=True)
class ReserveResult:
    """The result of trying to reserve a client order id."""

    kind: str  # reserved, replay, mismatch
    view: CorrelationView | None = None
    bound_strategy: str | None = None


def _scope_filter(model: Any, scope: OrderScope) -> tuple[Any, ...]:
    return (
        model.owner == scope.owner,
        model.broker == scope.broker,
        model.account == scope.account,
        model.mode == scope.mode,
    )


def _view(row: OrderCorrelation) -> CorrelationView:
    return CorrelationView(
        status=row.status,
        orderid=row.orderid,
        message=row.message,
        http_status=row.http_status,
        position_ref=row.position_ref,
        client_order_id=row.client_order_id,
        strategy=row.strategy,
        symbol=row.symbol or "",
        exchange=row.exchange or "",
        product=row.product or "",
    )


def reserve_client_order(
    scope: OrderScope,
    *,
    strategy: str,
    position_ref: str,
    client_order_id: str,
    symbol: str = "",
    exchange: str = "",
    product: str = "",
) -> ReserveResult:
    """Commit a pending reservation, or return the row that already holds this id.

    The session is released before this returns, so the caller can talk to
    the broker without holding the write transaction.
    """
    try:
        for _attempt in range(3):
            try:
                return _reserve_once(
                    scope,
                    strategy=strategy,
                    position_ref=position_ref,
                    client_order_id=client_order_id,
                    symbol=symbol,
                    exchange=exchange,
                    product=product,
                )
            except IntegrityError:
                db_session.rollback()
        return _classify_conflict(scope, position_ref, client_order_id, strategy)
    finally:
        db_session.remove()


def _reserve_once(
    scope: OrderScope,
    *,
    strategy: str,
    position_ref: str,
    client_order_id: str,
    symbol: str,
    exchange: str,
    product: str,
) -> ReserveResult:
    binding = (
        db_session.query(OrderPositionBinding)
        .filter_by(
            owner=scope.owner,
            broker=scope.broker,
            account=scope.account,
            mode=scope.mode,
            position_ref=position_ref,
        )
        .one_or_none()
    )
    legacy_account = scope.legacy_account
    if binding is None and legacy_account and legacy_account != scope.account:
        binding = (
            db_session.query(OrderPositionBinding)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=legacy_account,
                mode=scope.mode,
                position_ref=position_ref,
            )
            .one_or_none()
        )
    if binding is None:
        db_session.add(
            OrderPositionBinding(
                owner=scope.owner,
                broker=scope.broker,
                account=scope.account,
                mode=scope.mode,
                position_ref=position_ref,
                strategy=strategy,
            )
        )
        db_session.flush()
    elif binding.strategy != strategy:
        bound = binding.strategy
        db_session.rollback()
        return ReserveResult(kind="mismatch", bound_strategy=bound)

    existing = (
        db_session.query(OrderCorrelation)
        .filter_by(
            owner=scope.owner,
            broker=scope.broker,
            account=scope.account,
            mode=scope.mode,
            client_order_id=client_order_id,
        )
        .one_or_none()
    )
    if existing is None and legacy_account and legacy_account != scope.account:
        existing = (
            db_session.query(OrderCorrelation)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=legacy_account,
                mode=scope.mode,
                client_order_id=client_order_id,
            )
            .one_or_none()
        )
    if existing is not None:
        view = _view(existing)
        db_session.rollback()
        return ReserveResult(kind="replay", view=view)

    db_session.add(
        OrderCorrelation(
            owner=scope.owner,
            broker=scope.broker,
            account=scope.account,
            mode=scope.mode,
            strategy=strategy,
            position_ref=position_ref,
            client_order_id=client_order_id,
            status=STATUS_PENDING,
            symbol=symbol or "",
            exchange=exchange or "",
            product=product or "",
        )
    )
    db_session.commit()
    return ReserveResult(kind="reserved")


def _classify_conflict(
    scope: OrderScope, position_ref: str, client_order_id: str, strategy: str
) -> ReserveResult:
    existing = (
        db_session.query(OrderCorrelation)
        .filter_by(
            owner=scope.owner,
            broker=scope.broker,
            account=scope.account,
            mode=scope.mode,
            client_order_id=client_order_id,
        )
        .one_or_none()
    )
    if existing is None and scope.legacy_account and scope.legacy_account != scope.account:
        existing = (
            db_session.query(OrderCorrelation)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=scope.legacy_account,
                mode=scope.mode,
                client_order_id=client_order_id,
            )
            .one_or_none()
        )
    if existing is not None:
        return ReserveResult(kind="replay", view=_view(existing))
    binding = (
        db_session.query(OrderPositionBinding)
        .filter_by(
            owner=scope.owner,
            broker=scope.broker,
            account=scope.account,
            mode=scope.mode,
            position_ref=position_ref,
        )
        .one_or_none()
    )
    if binding is not None and binding.strategy != strategy:
        return ReserveResult(kind="mismatch", bound_strategy=binding.strategy)
    logger.error(
        "Could not reserve client order id %s for position %s", client_order_id, position_ref
    )
    return ReserveResult(kind="failed")


def release_pending(scope: OrderScope, *, position_ref: str, client_order_id: str) -> bool:
    """Drop a pending reservation when the order was not sent.

    A later request with the same client order id can reserve it again.
    A row that already has an outcome is left in place.
    """
    try:
        removed = (
            db_session.query(OrderCorrelation)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=scope.account,
                mode=scope.mode,
                position_ref=position_ref,
                client_order_id=client_order_id,
                status=STATUS_PENDING,
            )
            .delete(synchronize_session=False)
        )
        if removed:
            still_held = (
                db_session.query(OrderCorrelation)
                .filter_by(
                    owner=scope.owner,
                    broker=scope.broker,
                    account=scope.account,
                    mode=scope.mode,
                    position_ref=position_ref,
                )
                .count()
            )
            if still_held == 0:
                db_session.query(OrderPositionBinding).filter_by(
                    owner=scope.owner,
                    broker=scope.broker,
                    account=scope.account,
                    mode=scope.mode,
                    position_ref=position_ref,
                ).delete(synchronize_session=False)
        db_session.commit()
        return bool(removed)
    except Exception:
        db_session.rollback()
        logger.exception("Could not release client order id %s", client_order_id)
        return False
    finally:
        db_session.remove()


def store_outcome(
    scope: OrderScope,
    *,
    position_ref: str,
    client_order_id: str,
    status: str,
    orderid: str | None = None,
    message: str | None = None,
    http_status: int | None = None,
) -> str | None:
    """Record the outcome of a reservation that is still pending.

    Returns the status on the row after the attempt. A row that is no longer
    pending is left as it is. None means the commit failed.
    """
    try:
        row = (
            db_session.query(OrderCorrelation)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=scope.account,
                mode=scope.mode,
                position_ref=position_ref,
                client_order_id=client_order_id,
            )
            .one_or_none()
        )
        if row is None:
            return None
        if row.status == STATUS_PENDING:
            row.status = status
            if orderid:
                row.orderid = str(orderid)
            if message is not None:
                row.message = str(message)[:500]
            if http_status is not None:
                row.http_status = int(http_status)
            row.updated_at = datetime.now()
        current = row.status
        db_session.commit()
        return current
    except Exception:
        db_session.rollback()
        logger.exception("Could not store the outcome for client order id %s", client_order_id)
        return None
    finally:
        db_session.remove()


def load_correlation(
    scope: OrderScope, position_ref: str, client_order_id: str
) -> CorrelationView | None:
    """The stored row for this client order id, if there is one."""
    try:
        row = (
            db_session.query(OrderCorrelation)
            .filter_by(
                owner=scope.owner,
                broker=scope.broker,
                account=scope.account,
                mode=scope.mode,
                position_ref=position_ref,
                client_order_id=client_order_id,
            )
            .one_or_none()
        )
        if row is None and scope.legacy_account and scope.legacy_account != scope.account:
            row = (
                db_session.query(OrderCorrelation)
                .filter_by(
                    owner=scope.owner,
                    broker=scope.broker,
                    account=scope.legacy_account,
                    mode=scope.mode,
                    position_ref=position_ref,
                    client_order_id=client_order_id,
                )
                .one_or_none()
            )
        return _view(row) if row is not None else None
    except Exception:
        db_session.rollback()
        logger.exception("Could not read client order id %s", client_order_id)
        return None
    finally:
        db_session.remove()


def correlations_for_orders(scope: OrderScope, order_ids: list[str]) -> dict[str, CorrelationView]:
    """Acknowledged and unresolved correlations for these broker order ids.

    Keyed by order id. Pending and rejected rows are not attributed onto a book.
    """
    wanted = [str(order_id) for order_id in order_ids if order_id]
    if not wanted:
        return {}
    try:
        rows = (
            db_session.query(OrderCorrelation)
            .filter(
                *_scope_filter(OrderCorrelation, scope),
                OrderCorrelation.orderid.in_(wanted),
                OrderCorrelation.status.in_(VISIBLE_STATUSES),
            )
            .all()
        )
        correlations = {row.orderid: _view(row) for row in rows if row.orderid}
        if scope.legacy_account and scope.legacy_account != scope.account:
            legacy_rows = (
                db_session.query(OrderCorrelation)
                .filter(
                    OrderCorrelation.owner == scope.owner,
                    OrderCorrelation.broker == scope.broker,
                    OrderCorrelation.account == scope.legacy_account,
                    OrderCorrelation.mode == scope.mode,
                    OrderCorrelation.orderid.in_(wanted),
                    OrderCorrelation.status.in_(VISIBLE_STATUSES),
                )
                .all()
            )
            correlations.update(
                (row.orderid, _view(row))
                for row in legacy_rows
                if row.orderid and row.orderid not in correlations
            )
        return correlations
    except Exception:
        db_session.rollback()
        logger.exception("Could not read order correlations")
        return {}
    finally:
        db_session.remove()


def correlations_for_strategy(scope: OrderScope, strategy: str) -> list[CorrelationView]:
    """All known order identities for one strategy and authenticated account."""
    try:
        query = db_session.query(OrderCorrelation).filter_by(strategy=strategy)
        rows = query.filter(*_scope_filter(OrderCorrelation, scope)).all()
        if scope.legacy_account and scope.legacy_account != scope.account:
            legacy_scope = replace(scope, account=scope.legacy_account)
            known = {(row.position_ref, row.client_order_id) for row in rows}
            rows.extend(
                row
                for row in query.filter(*_scope_filter(OrderCorrelation, legacy_scope))
                if (row.position_ref, row.client_order_id) not in known
            )
        return [_view(row) for row in rows]
    finally:
        db_session.remove()
