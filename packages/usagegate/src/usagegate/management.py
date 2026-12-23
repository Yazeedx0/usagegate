from collections.abc import Mapping
from typing import Any, cast
from uuid import UUID

import httpx

# Typed helpers for customer plans, customer management, history and E2 evidence.


# The server allows one bulk import 60 s; giving up earlier would hide its result.
_BULK_TIMEOUT = 65.0


class ManagementClient:
    """Synchronous management API client for an organization administrator key."""

    def __init__(
        self,
        server_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        http: httpx.Client | None = None,
    ) -> None:
        self._owned = http is None
        self.http = http or httpx.Client(base_url=server_url, timeout=timeout)
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: Any = None,
        timeout: float | None = None,
    ) -> Any:
        response = self.http.request(
            method,
            path,
            json=body,
            params=params,
            headers=self._headers,
            timeout=self.http.timeout if timeout is None else timeout,
        )
        response.raise_for_status()
        return response.json()

    def put_plan(self, plan: UUID, payload: Mapping[str, Any]) -> int:
        return int(self._call("PUT", f"/v1/manage/plans/{plan}", dict(payload)))

    def put_customer(self, external_id: str, payload: Mapping[str, Any]) -> int:
        return int(self._call("PUT", f"/v1/manage/customers/{external_id}", dict(payload)))

    def bulk_customers(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self._call("POST", "/v1/manage/customers/bulk", dict(payload), timeout=_BULK_TIMEOUT),
        )

    def customer(self, external_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], self._call("GET", f"/v1/manage/customers/{external_id}"))

    def customer_usage(
        self, external_id: str, *, start: str | None = None, end: str | None = None
    ) -> dict[str, Any]:
        params = {k: v for k, v in {"start": start, "end": end}.items() if v}
        return cast(
            dict[str, Any],
            self._call("GET", f"/v1/manage/customers/{external_id}/usage", params=params),
        )

    def set_failure_policy(self, node: UUID, payload: Mapping[str, Any]) -> int:
        """What calls under this budget may do while admission is unavailable (new version)."""
        return int(self._call("PUT", f"/v1/manage/budgets/{node}/failure-policy", dict(payload)))

    def budget_history(self, node: UUID) -> dict[str, Any]:
        return cast(dict[str, Any], self._call("GET", f"/v1/manage/budgets/{node}/history"))

    def estimate(self, reservation_id: UUID, payload: Mapping[str, Any]) -> str:
        return str(
            self._call(
                "POST",
                f"/v1/manage/reservations/{reservation_id}/estimates",
                dict(payload),
            )
        )

    def close(self) -> None:
        if self._owned:
            self.http.close()

    def __enter__(self) -> "ManagementClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class AsyncManagementClient:
    """Asynchronous counterpart of :class:`ManagementClient`."""

    def __init__(
        self,
        server_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._owned = http is None
        self.http = http or httpx.AsyncClient(base_url=server_url, timeout=timeout)
        self._headers = {"Authorization": f"Bearer {api_key}"}

    async def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: Any = None,
        timeout: float | None = None,
    ) -> Any:
        response = await self.http.request(
            method,
            path,
            json=body,
            params=params,
            headers=self._headers,
            timeout=self.http.timeout if timeout is None else timeout,
        )
        response.raise_for_status()
        return response.json()

    async def put_plan(self, plan: UUID, payload: Mapping[str, Any]) -> int:
        return int(await self._call("PUT", f"/v1/manage/plans/{plan}", dict(payload)))

    async def put_customer(self, external_id: str, payload: Mapping[str, Any]) -> int:
        return int(await self._call("PUT", f"/v1/manage/customers/{external_id}", dict(payload)))

    async def bulk_customers(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            await self._call(
                "POST", "/v1/manage/customers/bulk", dict(payload), timeout=_BULK_TIMEOUT
            ),
        )

    async def customer(self, external_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], await self._call("GET", f"/v1/manage/customers/{external_id}"))

    async def customer_usage(
        self, external_id: str, *, start: str | None = None, end: str | None = None
    ) -> dict[str, Any]:
        params = {k: v for k, v in {"start": start, "end": end}.items() if v}
        return cast(
            dict[str, Any],
            await self._call("GET", f"/v1/manage/customers/{external_id}/usage", params=params),
        )

    async def set_failure_policy(self, node: UUID, payload: Mapping[str, Any]) -> int:
        """What calls under this budget may do while admission is unavailable (new version)."""
        return int(
            await self._call("PUT", f"/v1/manage/budgets/{node}/failure-policy", dict(payload))
        )

    async def budget_history(self, node: UUID) -> dict[str, Any]:
        return cast(dict[str, Any], await self._call("GET", f"/v1/manage/budgets/{node}/history"))

    async def estimate(self, reservation_id: UUID, payload: Mapping[str, Any]) -> str:
        return str(
            await self._call(
                "POST",
                f"/v1/manage/reservations/{reservation_id}/estimates",
                dict(payload),
            )
        )

    async def aclose(self) -> None:
        if self._owned:
            await self.http.aclose()

    async def __aenter__(self) -> "AsyncManagementClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()
