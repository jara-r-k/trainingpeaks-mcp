"""HTTP client wrapper for TrainingPeaks API."""

import asyncio
import logging
import time
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import httpx

from tp_mcp.auth import get_credential
from tp_mcp.client.cache import CacheTier, ResponseCache, build_cache_key
from tp_mcp.client.context import execution_guard, is_plan_write
from tp_mcp.client.paths import normalise_path
from tp_mcp.sanitiser import sanitise_result

logger = logging.getLogger("tp-mcp")

TP_API_BASE = "https://tpapi.trainingpeaks.com"
DEFAULT_TIMEOUT = 30.0
MIN_REQUEST_INTERVAL = 0.15  # 150ms between requests to avoid rate limiting
TOKEN_ENDPOINT = "/users/v3/token"
TOKEN_REFRESH_BUFFER = 60  # Refresh token 60s before expiry


class APIError(Exception):
    """Base exception for API errors."""

    pass


class AuthenticationError(APIError):
    """Authentication failed or expired."""

    pass


class NotFoundError(APIError):
    """Resource not found."""

    pass


class RateLimitError(APIError):
    """Rate limit exceeded."""

    pass


class ErrorCode(Enum):
    """Error codes for API responses."""

    AUTH_EXPIRED = "AUTH_EXPIRED"
    AUTH_INVALID = "AUTH_INVALID"
    NOT_FOUND = "NOT_FOUND"
    RATE_LIMITED = "RATE_LIMITED"
    PREMIUM_REQUIRED = "PREMIUM_REQUIRED"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    API_ERROR = "API_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    FORBIDDEN_ENDPOINT = "FORBIDDEN_ENDPOINT"


# Hard-blocked endpoints — destructive operations the connector must NEVER issue,
# regardless of caller (tool, probe, or future code). DEFENSE-IN-DEPTH safeguard.
#
# /plans/v1/commands/applyplan — the NATIVE training-plan apply command. Live
# incident 2026-06-17: applying a published plan via this command produced a
# degenerate application that associated the SOURCE plan-template's own workouts
# with the application; a subsequent Unapply ("remove all associated workouts")
# then DELETED the template's 139 workouts, emptying a published Plan-Store plan.
# The connector applies plans with a SYNTHETIC copy (tp_apply_training_plan), which
# never calls this command, so blocking it loses no functionality.
#
# /plans/v1/commands/copyplan copies a whole plan, and product/ is the Plan-Store
# Product API (the web app may publish a plan for sale after a create): draft-plan
# writes never need either. Match the normalised path, excluding query/fragment,
# removing dot segments and decoding escapes a server might interpret. A path
# still changing after 5 decodes is refused outright.
_FORBIDDEN_ENDPOINTS: tuple[str, ...] = (
    "/plans/v1/commands/applyplan",
    "/plans/v1/commands/copyplan",
    "product/",
)


def _is_forbidden(endpoint: str) -> bool:
    path = normalise_path(endpoint)
    return path is None or any(bad in path for bad in _FORBIDDEN_ENDPOINTS)


@dataclass
class APIResponse:
    """Wrapper for API responses."""

    success: bool
    data: dict[str, Any] | list[Any] | None = None
    error_code: ErrorCode | None = None
    message: str = ""
    status_code: int | None = None  # set when an unmapped status became API_ERROR

    @property
    def is_error(self) -> bool:
        """Check if response is an error."""
        return not self.success


@dataclass
class RawResponse:
    """Wrapper for raw binary API responses."""

    success: bool
    content: bytes = field(default_factory=bytes)
    content_type: str | None = None
    content_disposition: str | None = None
    error_code: ErrorCode | None = None
    message: str = ""

    @property
    def is_error(self) -> bool:
        """Check if response is an error."""
        return not self.success


@dataclass
class TokenCache:
    """In-memory cache for OAuth access token."""

    access_token: str | None = None
    expires_at: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def is_valid(self, buffer_seconds: int = TOKEN_REFRESH_BUFFER) -> bool:
        """Check if token is valid with buffer before expiry."""
        if not self.access_token:
            return False
        return time.time() < (self.expires_at - buffer_seconds)

    def clear(self) -> None:
        """Clear the cached token."""
        self.access_token = None
        self.expires_at = 0.0


class TPClient:
    """Async HTTP client for TrainingPeaks API.

    Handles authentication, error handling, and response parsing.
    """

    # Class-level caches: persist across instances within the MCP server process
    _cached_athlete_id: int | None = None
    _cached_user_data: dict | None = None
    _shared_token_cache: TokenCache | None = None
    _response_cache: ResponseCache | None = None
    # Serialises concurrent _throttle() callers so the read-sleep-write sequence
    # is atomic — prevents gather-based fanout from bypassing MIN_REQUEST_INTERVAL.
    _throttle_lock: asyncio.Lock = asyncio.Lock()

    # Endpoint patterns mapped to cache TTL tiers
    _CACHE_TTL_MAP: list[tuple[str, float]] = [
        # Profile / user data — changes very rarely
        ("/users/v3/user", CacheTier.PROFILE.value),
        (
            "/fitness/v1/athletes/",
            CacheTier.WORKOUT_LIST.value,
        ),  # settings, nutrition, availability
        ("/fitness/v2/athletes/", CacheTier.WORKOUT_DETAIL.value),  # zones, comments
        # Workout lists
        ("/fitness/v6/athletes/", CacheTier.WORKOUT_LIST.value),
        # Peaks / personal records
        ("/personalrecord/", CacheTier.WORKOUT_LIST.value),
        # Metrics
        ("/metrics/", CacheTier.WORKOUT_LIST.value),
    ]

    @classmethod
    def _get_token_cache(cls) -> TokenCache:
        """Get or create the shared token cache."""
        if cls._shared_token_cache is None:
            cls._shared_token_cache = TokenCache()
        return cls._shared_token_cache

    @classmethod
    def _get_response_cache(cls) -> ResponseCache:
        """Get or create the shared response cache."""
        if cls._response_cache is None:
            cls._response_cache = ResponseCache()
        return cls._response_cache

    def __init__(self, timeout: float = DEFAULT_TIMEOUT):
        """Initialize the client.

        Args:
            timeout: Request timeout in seconds.
        """
        self.base_url = TP_API_BASE
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._athlete_id: int | None = None
        self._last_request_time: float = 0.0
        self._token_cache = TPClient._get_token_cache()
        self._resp_cache = TPClient._get_response_cache()

    async def __aenter__(self) -> "TPClient":
        """Enter async context."""
        await self._ensure_client()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit async context."""
        await self.close()

    async def _ensure_client(self) -> None:
        """Ensure the HTTP client is initialized."""
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)

    async def _throttle(self) -> None:
        """Enforce minimum interval between requests to avoid rate limiting."""
        async with TPClient._throttle_lock:
            elapsed = time.monotonic() - self._last_request_time
            if elapsed < MIN_REQUEST_INTERVAL:
                await asyncio.sleep(MIN_REQUEST_INTERVAL - elapsed)
            self._last_request_time = time.monotonic()

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _get_headers(self) -> dict[str, str]:
        """Get request headers with Bearer token authentication.

        Returns:
            Headers dict with Authorization header.
        """
        return {
            "Authorization": f"Bearer {self._token_cache.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _get_cookie_headers(self, cookie: str) -> dict[str, str]:
        """Get request headers with cookie authentication (for token exchange).

        Args:
            cookie: The Production_tpAuth cookie value.

        Returns:
            Headers dict with Cookie header.
        """
        return {
            "Cookie": f"Production_tpAuth={cookie}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def _exchange_cookie_for_token(self) -> APIResponse:
        """Exchange the stored cookie for an OAuth access token.

        Returns:
            APIResponse with token data or error.
        """
        if guard := execution_guard.get():
            guard.check("GET", TOKEN_ENDPOINT, None)
        await self._ensure_client()
        await self._throttle()
        assert self._client is not None

        cred = get_credential()
        if not cred.success or not cred.cookie:
            return APIResponse(
                success=False,
                error_code=ErrorCode.AUTH_INVALID,
                message="No credential stored. Run 'tp-mcp auth' to authenticate.",
            )

        headers = self._get_cookie_headers(cred.cookie)

        try:
            response = await self._send_request("GET", TOKEN_ENDPOINT, headers=headers)

            if response.status_code == 401:
                return APIResponse(
                    success=False,
                    error_code=ErrorCode.AUTH_EXPIRED,
                    message="Cookie expired. Use 'tp_refresh_auth' tool to re-authenticate.",
                )

            if response.status_code != 200:
                return APIResponse(
                    success=False,
                    error_code=ErrorCode.API_ERROR,
                    message=f"Token exchange failed: {response.status_code}",
                )

            data = response.json()
            if not data.get("success") or "token" not in data:
                return APIResponse(
                    success=False,
                    error_code=ErrorCode.API_ERROR,
                    message="Invalid token response format",
                )

            return APIResponse(success=True, data=data)

        except httpx.TimeoutException:
            return APIResponse(
                success=False,
                error_code=ErrorCode.NETWORK_ERROR,
                message="Token exchange timed out.",
            )
        except httpx.RequestError as e:
            return APIResponse(
                success=False,
                error_code=ErrorCode.NETWORK_ERROR,
                # The error text can quote the header, which holds the cookie.
                message=f"Network error during token exchange: {type(e).__name__}",
            )

    async def _ensure_access_token(self) -> APIResponse:
        """Ensure a valid access token is cached.

        Uses double-check locking to prevent concurrent refresh races.

        Returns:
            APIResponse indicating success or the error that occurred.
        """
        # Fast path: token is still valid
        if self._token_cache.is_valid():
            return APIResponse(success=True)

        # Slow path: need to refresh
        async with self._token_cache._lock:
            # Double-check after acquiring lock
            if self._token_cache.is_valid():
                return APIResponse(success=True)

            # Exchange cookie for token
            result = await self._exchange_cookie_for_token()
            if not result.success:
                return result

            # Cache the token
            token_data = result.data["token"]  # type: ignore[index, call-overload]
            self._token_cache.access_token = token_data["access_token"]
            expires_in = token_data.get("expires_in", 3600)
            self._token_cache.expires_at = time.time() + expires_in

            return APIResponse(success=True)

    async def _send_request(
        self, method: str, endpoint: str, **kwargs: Any
    ) -> httpx.Response:
        """Send once, durably recording guarded dispatch and raw response IDs."""
        assert self._client is not None
        guard = execution_guard.get()
        metadata = None
        url = f"{self.base_url}{endpoint}"
        if guard is not None:
            metadata = guard.dispatch(method, endpoint, kwargs.get("json"))
        response = await self._client.request(method=method, url=url, **kwargs)
        if guard is not None and metadata is not None:
            try:
                raw_body = response.json()
            except ValueError:
                raw_body = None
            guard.response(metadata, response.status_code, raw_body)
        return response

    async def _request(
        self,
        method: str,
        endpoint: str,
        json: dict[str, Any] | list[Any] | None = None,
        params: dict[str, Any] | None = None,
        _retry_on_401: bool = True,
    ) -> APIResponse:
        """Make an authenticated API request.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE).
            endpoint: API endpoint (e.g., "/users/v3/user").
            json: JSON body for POST/PUT requests.
            params: Query parameters.
            _retry_on_401: Internal flag to prevent infinite retry loops.

        Returns:
            APIResponse with data or error.
        """
        guard = execution_guard.get()
        if guard is not None:
            method = method.upper()
            json = deepcopy(json)
            guard.begin(method, endpoint, json)
        if _is_forbidden(endpoint):
            logger.error("BLOCKED forbidden endpoint: %s %s", method, endpoint)
            return APIResponse(
                success=False,
                error_code=ErrorCode.FORBIDDEN_ENDPOINT,
                message=(
                    f"Endpoint {endpoint} is disabled in this connector "
                    "(blocked plan or Product operation; applyplan has emptied a "
                    "published plan). Copy plan cards one at a time with "
                    "tp_copy_plan_workout instead."
                ),
            )

        await self._ensure_client()
        assert self._client is not None

        # Ensure we have a valid access token
        token_result = await self._ensure_access_token()
        if not token_result.success:
            return token_result

        await self._throttle()

        headers = self._get_headers()

        try:
            response = await self._send_request(
                method,
                endpoint,
                headers=headers,
                json=json,
                params=params,
            )

            # Handle 401 with retry logic. Guarded writes and plan writes are never
            # resent: the first request may already have reached the server.
            if (
                response.status_code == 401
                and _retry_on_401
                and (
                    method == "GET"
                    or (guard is None and not is_plan_write(method, endpoint))
                )
            ):
                # Token might have expired mid-request, clear and retry once
                self._token_cache.clear()
                return await self._request(
                    method, endpoint, json=json, params=params, _retry_on_401=False
                )

            return self._handle_response(response)

        except httpx.TimeoutException:
            return APIResponse(
                success=False,
                error_code=ErrorCode.NETWORK_ERROR,
                message="Request timed out. Check your network connection.",
            )
        except httpx.RequestError as e:
            return APIResponse(
                success=False,
                error_code=ErrorCode.NETWORK_ERROR,
                message=f"Network error: {e}",
            )

    def _handle_response(self, response: httpx.Response) -> APIResponse:
        """Handle API response and convert to APIResponse.

        Args:
            response: The httpx response.

        Returns:
            APIResponse with data or error.
        """
        if response.status_code == 200:
            try:
                data = response.json()
                return APIResponse(success=True, data=data)
            except Exception:
                return APIResponse(success=True, data=None)

        if response.status_code == 201:
            try:
                data = response.json()
                return APIResponse(success=True, data=data)
            except Exception:
                return APIResponse(success=True, data=None)

        if response.status_code == 204:
            return APIResponse(success=True, data=None)

        if response.status_code == 401:
            # Don't auto-clear - could be temporary. User can run 'tp-mcp auth-clear' if needed.
            return APIResponse(
                success=False,
                error_code=ErrorCode.AUTH_EXPIRED,
                message="Session expired or invalid. Run 'tp-mcp auth' to re-authenticate.",
            )

        if response.status_code == 403:
            return APIResponse(
                success=False,
                error_code=ErrorCode.AUTH_INVALID,
                message="Access denied. Check your permissions or re-authenticate.",
            )

        if response.status_code == 404:
            return APIResponse(
                success=False,
                error_code=ErrorCode.NOT_FOUND,
                message="Resource not found.",
            )

        if response.status_code == 429:
            return APIResponse(
                success=False,
                error_code=ErrorCode.RATE_LIMITED,
                message="Rate limited. Please wait before making more requests.",
            )

        # Generic error
        return APIResponse(
            success=False,
            error_code=ErrorCode.API_ERROR,
            message=f"API error: {response.status_code}",
            status_code=response.status_code,
        )

    def _resolve_ttl(self, endpoint: str) -> float | None:
        """Resolve TTL for an endpoint based on pattern matching.

        Returns:
            TTL in seconds, or None if the endpoint should not be cached.
        """
        for pattern, ttl in self._CACHE_TTL_MAP:
            if pattern in endpoint:
                return ttl
        return None

    async def get(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        *,
        cache: bool = True,
    ) -> APIResponse:
        """Make a GET request, with optional response caching.

        Args:
            endpoint: API endpoint.
            params: Query parameters.
            cache: Whether to use the response cache (default True).

        Returns:
            APIResponse.
        """
        if guard := execution_guard.get():
            guard.check("GET", endpoint, None)
            cache = False  # Guarded reconciliation must observe the server.
        ttl = self._resolve_ttl(endpoint) if cache else None
        cache_key: str | None = None

        if ttl is not None:
            cache_key = build_cache_key(
                endpoint=endpoint,
                athlete_id=self._athlete_id,
                params=params,
            )
            cached = self._resp_cache.get(endpoint, cache_key)
            if cached is not None:
                return APIResponse(success=True, data=cached)

        response = await self._request("GET", endpoint, params=params)

        # Only cache successful responses with data
        if (
            ttl is not None
            and cache_key is not None
            and response.success
            and response.data is not None
        ):
            self._resp_cache.put(endpoint, cache_key, response.data, ttl)

        return response

    async def post(
        self, endpoint: str, json: dict[str, Any] | list[Any] | None = None
    ) -> APIResponse:
        """Make a POST request. Invalidates cached responses for the endpoint.

        Args:
            endpoint: API endpoint.
            json: JSON body.

        Returns:
            APIResponse.
        """
        response = await self._request("POST", endpoint, json=json)
        if response.success:
            self._resp_cache.invalidate(endpoint)
        return response

    async def put(
        self, endpoint: str, json: dict[str, Any] | list[Any] | None = None
    ) -> APIResponse:
        """Make a PUT request. Invalidates cached responses for the endpoint.

        Args:
            endpoint: API endpoint.
            json: JSON body.

        Returns:
            APIResponse.
        """
        response = await self._request("PUT", endpoint, json=json)
        if response.success:
            self._resp_cache.invalidate(endpoint)
        return response

    async def delete(self, endpoint: str) -> APIResponse:
        """Make a DELETE request. Invalidates cached responses for the endpoint.

        Args:
            endpoint: API endpoint.

        Returns:
            APIResponse.
        """
        response = await self._request("DELETE", endpoint)
        if response.success:
            self._resp_cache.invalidate(endpoint)
        return response

    def cache_stats(self) -> dict[str, Any]:
        """Return response cache statistics.

        Returns:
            Dict with hits, misses, hit_rate, size, evictions.
        """
        return self._resp_cache.stats()

    async def get_raw(
        self, endpoint: str, params: dict[str, Any] | None = None
    ) -> RawResponse:
        """Make an authenticated GET request and return the raw binary response.

        Handles token refresh and retries on 401 exactly once, mirroring _request logic.

        Args:
            endpoint: API endpoint.
            params: Query parameters.

        Returns:
            RawResponse with binary content and headers, or error.
        """
        if guard := execution_guard.get():
            guard.check("GET", endpoint, None)
        if _is_forbidden(endpoint):
            logger.error("BLOCKED forbidden endpoint: GET %s", endpoint)
            return RawResponse(
                success=False,
                error_code=ErrorCode.FORBIDDEN_ENDPOINT,
                message=f"Endpoint {endpoint} is disabled in this connector.",
            )
        await self._ensure_client()
        assert self._client is not None

        token_result = await self._ensure_access_token()
        if not token_result.success:
            return RawResponse(
                success=False,
                error_code=token_result.error_code,
                message=token_result.message,
            )

        await self._throttle()

        headers = {**self._get_headers(), "Accept": "*/*"}

        try:
            response = await self._send_request(
                "GET", endpoint, headers=headers, params=params
            )

            if response.status_code == 401:
                self._token_cache.clear()
                token_result = await self._ensure_access_token()
                if not token_result.success:
                    return RawResponse(
                        success=False,
                        error_code=token_result.error_code,
                        message=token_result.message,
                    )
                await self._throttle()
                headers = {**self._get_headers(), "Accept": "*/*"}
                response = await self._send_request(
                    "GET", endpoint, headers=headers, params=params
                )

        except httpx.TimeoutException:
            return RawResponse(
                success=False,
                error_code=ErrorCode.NETWORK_ERROR,
                message="Request timed out. Check your network connection.",
            )
        except httpx.RequestError as e:
            return RawResponse(
                success=False,
                error_code=ErrorCode.NETWORK_ERROR,
                message=f"Network error: {e}",
            )

        if response.status_code == 401:
            return RawResponse(
                success=False,
                error_code=ErrorCode.AUTH_EXPIRED,
                message="Session expired or invalid. Run 'tp-mcp auth' to re-authenticate.",
            )
        if response.status_code == 404:
            return RawResponse(
                success=False,
                error_code=ErrorCode.NOT_FOUND,
                message="Resource not found.",
            )
        if response.status_code != 200:
            # Truncate and sanitise before surfacing — response body may echo back
            # attacker-controlled header values or contain auth tokens.
            raw_body = response.text[:200]
            safe_body = sanitise_result(raw_body)
            return RawResponse(
                success=False,
                error_code=ErrorCode.API_ERROR,
                message=f"API error: {response.status_code} - {safe_body}",
            )

        return RawResponse(
            success=True,
            content=response.content,
            content_type=response.headers.get("Content-Type"),
            content_disposition=response.headers.get("Content-Disposition"),
        )

    @property
    def athlete_id(self) -> int | None:
        """Get the cached athlete ID."""
        return self._athlete_id

    @athlete_id.setter
    def athlete_id(self, value: int | None) -> None:
        """Set the athlete ID."""
        self._athlete_id = value

    async def _get_user_data(self) -> dict | None:
        """Get user data, using class-level cache to avoid redundant API calls."""
        if TPClient._cached_user_data is not None:
            return TPClient._cached_user_data

        response = await self.get("/users/v3/user")
        if not response.success or not response.data:
            return None

        user_data = response.data.get("user", response.data)
        TPClient._cached_user_data = user_data
        return user_data

    async def ensure_athlete_id(self) -> int | None:
        """Get athlete ID, resolving coach athlete targeting via context var.

        For coach accounts, reads the athlete_override context variable to
        target a specific athlete by name or ID. When no override is set,
        resolves to the coach's own athlete entry.

        Caches at class level only when no athlete override is active.
        """
        from tp_mcp.client.context import athlete_override

        athlete = athlete_override.get()

        # Use cache only when no specific athlete is requested
        if athlete is None:
            if TPClient._cached_athlete_id is not None:
                self._athlete_id = TPClient._cached_athlete_id
                return TPClient._cached_athlete_id

            if self._athlete_id is not None:
                TPClient._cached_athlete_id = self._athlete_id
                return self._athlete_id

        user_data = await self._get_user_data()
        if not user_data:
            return None

        person_id = user_data.get("personId")
        athletes = user_data.get("athletes", [])

        athlete_id = None

        if athlete is not None:
            # Resolve by explicit athlete name or ID
            try:
                target_id = int(athlete)
                for a in athletes:
                    if a.get("athleteId") == target_id:
                        athlete_id = target_id
                        break
            except ValueError:
                # Search by name (case-insensitive), detecting ambiguity
                search = athlete.lower()
                matches = []
                for a in athletes:
                    first = (a.get("firstName") or "").lower()
                    last = (a.get("lastName") or "").lower()
                    full = f"{first} {last}"
                    if search in (first, last, full):
                        matches.append(a)

                if len(matches) == 1:
                    athlete_id = matches[0].get("athleteId")
                elif len(matches) > 1:
                    names = [
                        f"{a.get('firstName', '')} {a.get('lastName', '')} (ID: {a.get('athleteId')})"
                        for a in matches
                    ]
                    raise ValueError(
                        f"Ambiguous athlete name '{athlete}' matches {len(matches)} athletes: "
                        + ", ".join(names)
                        + ". Use full name or athlete ID to disambiguate."
                    ) from None
        elif athletes:
            # Default: find the coach's own athlete entry
            for a in athletes:
                if (
                    a.get("coachedBy") == person_id
                    and a.get("email", "").lower() == user_data.get("email", "").lower()
                ):
                    athlete_id = a.get("athleteId")
                    break
            # Fallback: match by last name
            if not athlete_id:
                user_last = (user_data.get("lastName") or "").lower()
                for a in athletes:
                    if (a.get("lastName") or "").lower() == user_last and a.get(
                        "coachedBy"
                    ) == person_id:
                        athlete_id = a.get("athleteId")
                        break
            # Final fallback: personId or first athlete entry (non-coach accounts)
            if not athlete_id:
                athlete_id = person_id or (
                    athletes[0].get("athleteId") if athletes else None
                )
        else:
            athlete_id = person_id

        if athlete_id:
            self._athlete_id = athlete_id
            if athlete is None:
                TPClient._cached_athlete_id = athlete_id

        return athlete_id
