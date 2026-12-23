import uuid


class UsageGateError(Exception):
    """Base class of every error UsageGate raises itself.

    Provider SDK exceptions are never wrapped: a guarded call re-raises the provider's own
    exception from its final attempt unchanged (SDK_DESIGN §3).
    """


class BudgetExceeded(UsageGateError):
    """Admission (or a retry's top-up) was denied: a budget node lacks the headroom.

    Nothing was dispatched for the denied attempt. Earlier attempts of the same call stay
    recorded and accounted.
    """

    def __init__(
        self,
        *,
        reservation_id: uuid.UUID,
        node: uuid.UUID | None,
        reason: str | None,
        requested_nano: int,
    ) -> None:
        self.reservation_id = reservation_id
        self.node = node
        self.reason = reason
        self.requested_nano = requested_nano
        super().__init__(
            f"budget exceeded at node {node} ({reason or 'insufficient headroom'}) "
            f"for a hold of {requested_nano} nano-USD"
        )


class UnboundedRequest(UsageGateError):
    """No acceptable upper bound exists for the request. Nothing was dispatched.

    Strict budgets need a VERIFIED bound for every billable dimension (ADR-0014). Non-strict
    calls raise it only when the request cannot be priced at all (unknown model or provider
    without a catalog); pass an explicit ``usagegate.Bound.manual(...)`` in that case.
    """

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = reasons
        super().__init__("request cannot be bounded: " + "; ".join(reasons))


class EnforcementUnavailable(UsageGateError):
    """The admission API could not decide, and the failure policy does not let the call proceed.

    ``policy`` is ``fail_closed`` (the default, or an unknown policy) or ``client_lease`` when
    this process holds no lease with enough capacity left. It is ``fail_open`` only if the
    client was not created with ``fail_open=True``.

    Nothing was dispatched. If the admission may have committed, the hold is released later with
    the ``abandoned_before_dispatch`` proof that was written before this was raised.
    """

    def __init__(self, policy: str, detail: str) -> None:
        self.policy = policy
        self.detail = detail
        super().__init__(f"enforcement unavailable ({policy}): {detail}")


class SpoolUnavailable(UsageGateError):
    """The local spool cannot record the dispatch intent (P2), so nothing is dispatched.

    Only a call under an acknowledged ``fail_open`` policy continues without it.
    """


class AdmissionRejected(UsageGateError):
    """The admission API refused the request itself (not a budget decision).

    For example a strict node without a VERIFIED bound, an unknown reservation, an
    idempotency conflict or a key without the ``admit`` scope.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        super().__init__(f"admission rejected ({status} {code}): {message}")


class UnboundedAdmission(UnboundedRequest, AdmissionRejected):
    """The server found no acceptable bound for a request that it was asked to bound."""

    def __init__(self, status: int, code: str, message: str, reasons: tuple[str, ...]) -> None:
        AdmissionRejected.__init__(self, status, code, message)
        self.reasons = reasons or (message,)


class IncompatibleServer(UsageGateError):
    """The server is older than this SDK needs. Nothing was dispatched.

    This SDK sends measurements and reported usage, and the server computes bounds and charges
    from them. Upgrade the server first, then the SDKs.
    """

    def __init__(self, missing: str) -> None:
        super().__init__(
            f"the UsageGate server does not support the {missing} contract that this SDK uses. "
            "Upgrade the server (it stays compatible with older SDKs), or use the SDK release "
            "that belongs to it"
        )


class UsageError(UsageGateError):
    """The UsageGate API was used incorrectly (a caller bug, not a provider condition)."""
