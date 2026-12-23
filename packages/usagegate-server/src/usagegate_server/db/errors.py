import logging

import psycopg
from psycopg import errors as pg_errors
from psycopg_pool import PoolTimeout

_log = logging.getLogger("usagegate.store")


class AdmissionStoreError(Exception):
    """Base class for admission-store failures. Never a budget decision: those are results."""


class RequestRejectedError(AdmissionStoreError):
    """The request itself is invalid for the current state (deterministic; do not retry)."""

    code = "invalid_request"


class IdempotencyConflictError(RequestRejectedError):
    """The same reservation or top-up id was used with different immutable parameters (I1)."""

    code = "idempotency_conflict"


class StrictBoundRequiredError(RequestRejectedError):
    """A strict node is in the chain and the bound is not VERIFIED (ADR-0014)."""

    code = "unbounded_request"


class NoBudgetNodeError(RequestRejectedError):
    """No budget node governs the tags (or the chain cannot be resolved): fail closed."""

    code = "no_budget_node"


class ReservationNotFoundError(RequestRejectedError):
    code = "reservation_not_found"


class ReservationStateError(RequestRejectedError):
    """The operation needs an active (HELD, deadline in the future) reservation."""

    code = "reservation_state"


class SubtreeViolationError(RequestRejectedError):
    """The credential is restricted to a budget subtree the tags leave."""

    code = "outside_subtree"


class DurabilityRequiredError(RequestRejectedError):
    """A strict node is in the chain and the database durability mode does not make the
    failover term D zero (D5; FAILURE_SEMANTICS §4.6): synchronous with S2/S3 attested, an
    attested zero-loss managed service, or an attested single node."""

    code = "durability_unverified"


class AdmissionPausedError(RequestRejectedError):
    """An operator paused new admissions for the organization (replays still answer)."""

    code = "admission_paused"


class LeasePolicyError(RequestRejectedError):
    """The failure policy that applies to these tags does not allow a client lease, or the
    configuration changed since the lease was granted: the holder must return it."""

    code = "lease_policy"


class LeaseCapacityError(RequestRejectedError):
    """No client lease can be granted now (budget, LS2 share, or a window about to end).
    Nothing was stored; individual admissions still decide each call."""

    code = "lease_capacity"


class TransientStoreError(AdmissionStoreError):
    """Retryable infrastructure failure with a known outcome: nothing was committed."""

    code = "unavailable"


class FailoverPausedError(TransientStoreError):
    """The API worker's view of the database is stale (a connection was lost, or the cluster
    or timeline changed) and has not been re-verified: admissions pause (FAILURE_SEMANTICS
    §5 step 3). Nothing was attempted."""

    code = "failover"


class ContentionError(TransientStoreError):
    """Lock timeout, deadlock or statement timeout; the transaction rolled back."""

    code = "contention"


class StoreUnavailableError(TransientStoreError):
    """No connection could be obtained (pool exhausted or database down) before any work."""


class PricesChangedError(TransientStoreError):
    """A catalog was activated after the bound or charge was computed. Nothing was committed;
    it is computed again with the new prices."""

    code = "prices_changed"


class OverloadedError(TransientStoreError):
    """This organization already has too many requests waiting in this process. Nothing was
    attempted."""

    code = "overloaded"


class OutcomeUnknownError(AdmissionStoreError):
    """The connection failed after the call was sent: it may or may not have committed.

    Resolution: retry the *same* operation id (it is idempotent), or abandon it. Never treat
    an unknown outcome as a denial or as an admission (FAILURE_SEMANTICS §3.1).
    """

    code = "outcome_unknown"


class CommitUnconfirmedError(OutcomeUnknownError):
    """S4: the commit was not confirmed as durable. Either its wait for synchronous
    replication was cancelled ("committed locally but might not have been replicated"), or it
    did not finish within the commit timeout. The operation may exist only on this server, so
    it is never reported as successful; the client retries the same id, and the retry is
    acknowledged only once the original commit is replicated."""

    code = "commit_unconfirmed"


_REJECTIONS: dict[str, type[RequestRejectedError]] = {
    "UGARG": RequestRejectedError,
    "UGIDC": IdempotencyConflictError,
    "UGSTR": StrictBoundRequiredError,
    "UGNOB": NoBudgetNodeError,
    "UGNTF": ReservationNotFoundError,
    "UGSTA": ReservationStateError,
    "UGSUB": SubtreeViolationError,
    "UGPAU": AdmissionPausedError,
    "UGDUR": DurabilityRequiredError,
    "UGLPO": LeasePolicyError,
    "UGLCA": LeaseCapacityError,
}
_CONTENTION = (
    pg_errors.LockNotAvailable,
    pg_errors.DeadlockDetected,
    pg_errors.SerializationFailure,
    pg_errors.QueryCanceled,
)


def classify(error: BaseException, *, sent: bool) -> AdmissionStoreError:  # noqa: PLR0911
    """Translate a driver error. ``sent`` says whether the statement may have reached the server.

    A server-reported error means the implicit transaction rolled back: the outcome is known.
    A broken connection after sending is the only case with an unknown outcome.
    """
    if isinstance(error, PoolTimeout):
        return StoreUnavailableError("no database connection available (pool exhausted)")
    if isinstance(error, psycopg.Error) and error.sqlstate is not None:
        rejection = _REJECTIONS.get(error.sqlstate)
        if rejection is not None:
            return rejection(_primary(error))
        if error.sqlstate == "UGPRV":
            return PricesChangedError(_primary(error))
        if isinstance(error, _CONTENTION):
            return ContentionError(f"{type(error).__name__}: {_primary(error)}")
        if isinstance(error, pg_errors.ReadOnlySqlTransaction):
            # The server stopped being a writable primary under an open connection (demoted,
            # fenced read-only, or a standby): the statement rolled back, nothing committed.
            return FailoverPausedError(f"server is not a writable primary: {_primary(error)}")
        if isinstance(error, pg_errors.AdminShutdown | pg_errors.CannotConnectNow):
            return OutcomeUnknownError(f"server terminated the session: {_primary(error)}")
    if isinstance(error, psycopg.OperationalError):
        # These messages reach API clients. Driver text may name the host, database or role.
        _log.warning("database connection failed (sent=%s): %s", sent, error)
        if sent:
            return OutcomeUnknownError("connection lost after sending")
        return StoreUnavailableError("database unavailable")
    raise error


def _primary(error: psycopg.Error) -> str:
    diag = error.diag
    return diag.message_primary or str(error)
