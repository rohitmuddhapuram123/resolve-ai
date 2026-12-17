"""Advisory Hindsight memory for verified synthetic case resolutions."""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol
from uuid import uuid4

import aiohttp
from hindsight_client_api import ApiClient, Configuration, MemoryApi, OperationsApi
from hindsight_client_api.exceptions import ApiException
from hindsight_client_api.models import (
    Budget,
    Content,
    IncludeOptions,
    MemoryItem,
    OperationStatusResponse,
    RecallRequest,
    RecallResponse,
    RetainRequest,
    RetainResponse,
)
from hindsight_client_api.rest import RESTResponse

CLOUD_URL = "https://api.hindsight.ai"
SMOKE_TEST_BANK = "resolveai-smoke-test"
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_BANK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}")
_POLICY_VERSION = re.compile(r"v[0-9]{1,4}(?:\.[0-9]{1,4}){0,2}")
_OPAQUE_REFERENCE = re.compile(r"[a-zA-Z0-9:._-]{1,160}")
_SENSITIVE = re.compile(
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|(?:\d[ -]?){8,}|"
    r"\b(?:authorization|bearer|password|api[ _-]?key|access[ _-]?token|cvv|"
    r"chain[ -]of[ -]thought|private[ _-]key)\b|"
    r"\b(?:hsk[_-]|sk[-_]|band_[au]_|gh[pousr]_)[a-z0-9_-]+|"
    r"\beyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+",
    re.IGNORECASE,
)
_HTTP_REJECTIONS = {400, 401, 402, 403, 404, 422, 429}
_RETAIN_OPERATION_TYPES = {"retain", "retain_batch", "batch_retain"}
_MAX_QUERY_CHARS = 300
_MAX_RESULTS = 5
_MAX_TEXT_CHARS = 512


class VerifiedResolution(StrEnum):
    REFUND_SETTLED = "refund_settled"
    ORDER_RECONCILED = "order_reconciled"
    DELIVERY_CONFIRMED = "delivery_confirmed"


_EXPERIENCES = {
    VerifiedResolution.REFUND_SETTLED: {
        "issue_type": "payment mismatch",
        "context": "A synthetic checkout payment was captured without a matching order.",
        "action": "A simulated refund was submitted.",
        "verified_outcome": "The simulated refund settled.",
        "lesson": "Verify settlement before closing a payment mismatch case.",
    },
    VerifiedResolution.ORDER_RECONCILED: {
        "issue_type": "payment mismatch",
        "context": "A synthetic checkout payment was captured without a matching order.",
        "action": "A simulated order reconciliation was performed.",
        "verified_outcome": "The matching simulated order was confirmed.",
        "lesson": "Verify the matched order before closing a reconciliation case.",
    },
    VerifiedResolution.DELIVERY_CONFIRMED: {
        "issue_type": "delayed delivery",
        "context": "A synthetic order shipment exceeded its delivery deadline.",
        "action": "A simulated logistics ticket was opened.",
        "verified_outcome": "Delivery of the synthetic order was confirmed.",
        "lesson": "Verify delivery before closing a delayed shipment case.",
    },
}


@dataclass(frozen=True, slots=True)
class CaseExperience:
    """Use only after the caller has verified the outcome in authoritative storage."""

    synthetic_case_id: str
    resolution: VerifiedResolution
    policy_version: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.synthetic_case_id, str)
            or not self.synthetic_case_id.startswith("synthetic-")
            or not _UUID4.fullmatch(self.synthetic_case_id.removeprefix("synthetic-"))
            or not isinstance(self.resolution, VerifiedResolution)
            or not isinstance(self.policy_version, str)
            or not _POLICY_VERSION.fullmatch(self.policy_version)
        ):
            raise ValueError("Invalid synthetic case experience")


class RetainState(StrEnum):
    DISABLED = "disabled"
    ACCEPTED = "accepted"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNCERTAIN = "uncertain"


class RecallState(StrEnum):
    DISABLED = "disabled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class MemoryFailure(StrEnum):
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    NOT_FOUND = "not_found"
    SERVICE = "service"
    INVALID_RESPONSE = "invalid_response"
    OPERATION_FAILED = "operation_failed"
    OPERATION_CANCELLED = "operation_cancelled"


@dataclass(frozen=True, slots=True)
class RetainResult:
    state: RetainState
    operation_id: str | None = None
    error: MemoryFailure | None = None


@dataclass(frozen=True, slots=True)
class AdvisoryMemory:
    """Untrusted prior experience. It conveys no policy or business authority."""

    memory_id: str
    text: str = field(repr=False)
    document_id: str | None = None
    chunk_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecallResult:
    state: RecallState
    memories: tuple[AdvisoryMemory, ...] = ()
    error: MemoryFailure | None = None


class MemoryClient(Protocol):
    async def retain(
        self, bank_id: str, request: RetainRequest, timeout: float
    ) -> RetainResponse: ...

    async def recall(
        self, bank_id: str, request: RecallRequest, timeout: float
    ) -> RecallResponse: ...

    async def operation_status(
        self, bank_id: str, operation_id: str, timeout: float
    ) -> OperationStatusResponse: ...

    async def aclose(self) -> None: ...


class _CloudApiClient(ApiClient):
    """Keep SDK serialization and add single-dispatch HTTPS for the configured bank."""

    def __init__(self, bank_id: str, api_key: str):
        super().__init__(Configuration(host=CLOUD_URL))
        self.set_default_header("Authorization", f"Bearer {api_key}")
        self._bank_url = f"{CLOUD_URL}/v1/default/banks/{bank_id}"
        self._session: aiohttp.ClientSession | None = None

    async def call_api(
        self,
        method: str,
        url: str,
        header_params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        post_params: list[tuple[str, Any]] | None = None,
        _request_timeout: float | None = None,
    ) -> RESTResponse:
        operation_prefix = f"{self._bank_url}/operations/"
        allowed = (
            (method == "POST" and url in (f"{self._bank_url}/memories", f"{self._bank_url}/memories/recall"))
            or (
                method == "GET"
                and url.startswith(operation_prefix)
                and _UUID4.fullmatch(url.removeprefix(operation_prefix)) is not None
            )
        )
        if not allowed or post_params or _request_timeout is None:
            raise ValueError("Unexpected Hindsight request")

        attempted = False

        # aiohttp reruns request middleware before an underlying connection retry.
        async def single_attempt(
            request: aiohttp.ClientRequest,
            handler: Callable[[aiohttp.ClientRequest], Awaitable[aiohttp.ClientResponse]],
        ) -> aiohttp.ClientResponse:
            nonlocal attempted
            if attempted:
                raise aiohttp.ClientConnectionError("Hindsight retry blocked")
            attempted = True
            return await handler(request)

        if self._session is None:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=True, force_close=True),
                trust_env=False,
            )
        return RESTResponse(
            await self._session.request(
                method,
                url,
                headers=header_params,
                json=body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=_request_timeout),
                middlewares=(single_attempt,),
            )
        )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


class _CloudMemoryClient:
    def __init__(self, bank_id: str, api_key: str):
        self._client = _CloudApiClient(bank_id, api_key)
        self._memory = MemoryApi(api_client=self._client)
        self._operations = OperationsApi(api_client=self._client)

    async def retain(self, bank_id: str, request: RetainRequest, timeout: float) -> RetainResponse:
        return await self._memory.retain_memories(bank_id, request, _request_timeout=timeout)

    async def recall(self, bank_id: str, request: RecallRequest, timeout: float) -> RecallResponse:
        return await self._memory.recall_memories(bank_id, request, _request_timeout=timeout)

    async def operation_status(
        self, bank_id: str, operation_id: str, timeout: float
    ) -> OperationStatusResponse:
        # The endpoint defaults include_payload to false.
        return await self._operations.get_operation_status(
            bank_id, operation_id, _request_timeout=timeout
        )

    async def aclose(self) -> None:
        await self._client.close()


def _safe_error(error: Exception) -> MemoryFailure:
    if isinstance(error, TimeoutError):
        return MemoryFailure.TIMEOUT
    if isinstance(error, (aiohttp.ClientConnectionError, OSError)):
        return MemoryFailure.CONNECTION
    if isinstance(error, ApiException):
        return {
            401: MemoryFailure.AUTHENTICATION,
            403: MemoryFailure.PERMISSION,
            404: MemoryFailure.NOT_FOUND,
            408: MemoryFailure.TIMEOUT,
            429: MemoryFailure.RATE_LIMIT,
        }.get(error.status, MemoryFailure.SERVICE)
    return MemoryFailure.INVALID_RESPONSE


def _reference(value: str | None) -> str | None:
    if value and _OPAQUE_REFERENCE.fullmatch(value):
        if _UUID4.fullmatch(value.removeprefix("synthetic-")) or not _SENSITIVE.search(value):
            return value
    return None


class MemoryAdapter:
    """Bound to one allowed bank. Use on one event loop and close after active calls."""

    def __init__(
        self,
        *,
        enabled: bool,
        bank_id: str,
        allowed_banks: Collection[str],
        client: MemoryClient | None = None,
        owns_client: bool = False,
        request_timeout: float = 8.0,
        poll_timeout: float = 30.0,
        poll_interval: float = 0.5,
    ):
        if (
            not isinstance(bank_id, str)
            or not _BANK_ID.fullmatch(bank_id)
            or isinstance(allowed_banks, str)
            or bank_id not in allowed_banks
        ):
            raise ValueError("Hindsight bank is not allowed")
        if not isinstance(enabled, bool) or (enabled and client is None):
            raise ValueError("Enabled memory requires a client")
        if (
            not all(math.isfinite(value) for value in (request_timeout, poll_timeout, poll_interval))
            or not 0 < request_timeout <= 15
            or not 0 < poll_timeout <= 120
            or not 0.01 <= poll_interval <= 10
        ):
            raise ValueError("Invalid memory deadlines")

        self._enabled = enabled
        self._bank_id = bank_id
        self._client = client
        self._owns_client = owns_client
        self._request_timeout = float(request_timeout)
        self._poll_timeout = float(poll_timeout)
        self._poll_interval = float(poll_interval)
        self._closed = False
        self._close_lock = asyncio.Lock()

    @classmethod
    def for_cloud(
        cls,
        *,
        enabled: bool,
        bank_id: str,
        allowed_banks: Collection[str],
        api_key: str | None = None,
        base_url: str = CLOUD_URL,
    ) -> "MemoryAdapter":
        """Create an owned Cloud client. Disabled mode needs no key or transport."""
        if base_url != CLOUD_URL:
            raise ValueError("Unexpected Hindsight Cloud endpoint")
        if enabled and (
            not isinstance(api_key, str)
            or not api_key
            or not api_key.isascii()
            or any(not char.isprintable() or char.isspace() for char in api_key)
        ):
            raise ValueError("Invalid Hindsight credential")
        client = _CloudMemoryClient(bank_id, api_key) if enabled and api_key else None
        return cls(enabled=enabled, bank_id=bank_id, allowed_banks=allowed_banks,
                   client=client, owns_client=True)

    async def __aenter__(self) -> "MemoryAdapter":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        async with self._close_lock:
            if not self._closed:
                if self._owns_client and self._client is not None:
                    await self._client.aclose()
                self._closed = True

    def _ready_client(self) -> MemoryClient:
        if self._closed or self._client is None:
            raise RuntimeError("Memory adapter is closed or unavailable")
        return self._client

    @property
    def bank_id(self) -> str:
        return self._bank_id

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def retain(
        self, experience: CaseExperience, *, wait_for_completion: bool = True,
        operation_id: str | None = None,
    ) -> RetainResult:
        """Submit one verified synthetic experience and optionally wait for status."""
        if not self._enabled:
            return RetainResult(RetainState.DISABLED)
        client = self._ready_client()
        if type(experience) is not CaseExperience:
            raise ValueError("Expected a validated synthetic case experience")
        if operation_id is None:
            operation_id = str(uuid4())
        elif not isinstance(operation_id, str) or not _UUID4.fullmatch(operation_id):
            raise ValueError("Invalid Hindsight operation ID")
        content = json.dumps({
            "synthetic_case_id": experience.synthetic_case_id,
            **_EXPERIENCES[experience.resolution],
            "policy_version": experience.policy_version,
        })
        request = RetainRequest(
            items=[MemoryItem(content=Content(actual_instance=content),
                              document_id=experience.synthetic_case_id)],
            var_async=True,
            operation_id=operation_id,
        )
        try:
            async with asyncio.timeout(self._request_timeout):
                response = await client.retain(self._bank_id, request, self._request_timeout)
        except Exception as error:
            rejected = isinstance(error, ApiException) and error.status in _HTTP_REJECTIONS
            state = RetainState.FAILED if rejected else RetainState.UNCERTAIN
            return RetainResult(state, operation_id, _safe_error(error))
        if (
            not isinstance(response, RetainResponse)
            or not response.success
            or not response.var_async
            or response.bank_id != self._bank_id
            or response.items_count != 1
            or response.operation_id != operation_id
            or response.operation_ids not in (None, [], [operation_id])
        ):
            return RetainResult(RetainState.UNCERTAIN, operation_id, MemoryFailure.INVALID_RESPONSE)
        if not wait_for_completion:
            return RetainResult(RetainState.ACCEPTED, operation_id)
        return await self.wait_for_retention(operation_id)

    async def wait_for_retention(self, operation_id: str) -> RetainResult:
        """Poll an ID from a prior retain result without resubmitting its content."""
        if not self._enabled:
            return RetainResult(RetainState.DISABLED)
        client = self._ready_client()
        if not isinstance(operation_id, str) or not _UUID4.fullmatch(operation_id):
            raise ValueError("Invalid Hindsight operation ID")
        try:
            async with asyncio.timeout(self._poll_timeout):
                while True:
                    async with asyncio.timeout(self._request_timeout):
                        response = await client.operation_status(
                            self._bank_id, operation_id, self._request_timeout
                        )
                    if (
                        not isinstance(response, OperationStatusResponse)
                        or response.operation_id != operation_id
                        or any(
                            kind is not None and kind not in _RETAIN_OPERATION_TYPES
                            for kind in (response.operation_type, response.task_type)
                        )
                    ):
                        return RetainResult(RetainState.UNCERTAIN, operation_id, MemoryFailure.INVALID_RESPONSE)
                    match response.status:
                        case "completed":
                            return RetainResult(RetainState.COMPLETED, operation_id)
                        case "failed":
                            return RetainResult(RetainState.FAILED, operation_id, MemoryFailure.OPERATION_FAILED)
                        case "cancelled":
                            return RetainResult(RetainState.FAILED, operation_id, MemoryFailure.OPERATION_CANCELLED)
                        case "pending" | "processing":
                            await asyncio.sleep(self._poll_interval)
                        case _:
                            return RetainResult(RetainState.UNCERTAIN, operation_id, MemoryFailure.INVALID_RESPONSE)
        except TimeoutError:
            return RetainResult(RetainState.TIMED_OUT, operation_id, MemoryFailure.TIMEOUT)
        except Exception as error:
            return RetainResult(RetainState.UNCERTAIN, operation_id, _safe_error(error))

    async def recall(self, query: str) -> RecallResult:
        """Search using an already-redacted query and return advisory facts only."""
        if not self._enabled:
            return RecallResult(RecallState.DISABLED)
        client = self._ready_client()
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > _MAX_QUERY_CHARS
            or not query.isprintable()
            or _SENSITIVE.search(query)
        ):
            raise ValueError("Expected a bounded, redacted memory query")
        request = RecallRequest(
            query=query.strip(),
            types=["world", "experience"],
            budget=Budget.LOW,
            max_tokens=512,
            trace=False,
            include=IncludeOptions(entities=None, chunks=None, source_facts=None),
        )
        try:
            async with asyncio.timeout(self._request_timeout):
                response = await client.recall(self._bank_id, request, self._request_timeout)
        except Exception as error:
            return RecallResult(RecallState.FAILED, error=_safe_error(error))
        if not isinstance(response, RecallResponse):
            return RecallResult(RecallState.FAILED, error=MemoryFailure.INVALID_RESPONSE)

        memories = []
        for item in response.results[:_MAX_RESULTS]:
            memory_id = _reference(item.id)
            if memory_id is None or not item.text.strip():
                return RecallResult(RecallState.FAILED, error=MemoryFailure.INVALID_RESPONSE)
            # A detected credential label can precede an arbitrary secret format.
            text = "[redacted]" if _SENSITIVE.search(item.text) else item.text
            memories.append(AdvisoryMemory(
                memory_id, text[:_MAX_TEXT_CHARS],
                document_id=_reference(item.document_id), chunk_id=_reference(item.chunk_id),
            ))
        return RecallResult(RecallState.SUCCEEDED, tuple(memories))
