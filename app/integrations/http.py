"""Shared HTTP plumbing for the real hospital adapters: config, auth and error mapping.

Error mapping: timeouts, connection failures, 429 and 5xx -> AdapterError (retried by
ResilientAdapter); any other non-2xx -> AdapterRejected (never retried). Responses are never
logged with bodies (they carry patient data)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from app.integrations.base import AdapterError, AdapterRejected

log = structlog.get_logger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class AuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["none", "bearer", "client_credentials"] = "none"
    token: SecretStr | None = None  # bearer
    token_url: str | None = None  # client_credentials
    client_id: str | None = None
    client_secret: SecretStr | None = None
    scope: str | None = None

    @model_validator(mode="after")
    def _complete(self) -> AuthConfig:
        if self.type == "bearer" and not self.token:
            raise ValueError("auth.token is required for bearer auth")
        if self.type == "client_credentials" and not (
            self.token_url and self.client_id and self.client_secret
        ):
            raise ValueError(
                "auth.token_url, auth.client_id and auth.client_secret are required for "
                "client_credentials auth"
            )
        return self


class HttpConfig(BaseModel):
    """Connection settings common to every HTTP adapter (stored inside `adapter_config`)."""

    model_config = ConfigDict(extra="ignore")

    base_url: str
    auth: AuthConfig = Field(default_factory=AuthConfig)
    connect_timeout_s: float = Field(default=3.0, gt=0)
    read_timeout_s: float = Field(default=6.0, gt=0)
    headers: dict[str, str] = Field(default_factory=dict)
    # Plain http is only accepted for localhost unless explicitly allowed (credentials and
    # patient names travel on this connection).
    allow_insecure_http: bool = False

    @field_validator("base_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.rstrip("/")

    @model_validator(mode="after")
    def _tls(self) -> HttpConfig:
        for url in (self.base_url, self.auth.token_url):
            if url is None:
                continue
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError(f"invalid URL in adapter config: {parts.scheme}://...")
            if (
                parts.scheme == "http"
                and parts.hostname not in _LOCAL_HOSTS
                and not self.allow_insecure_http
            ):
                raise ValueError(
                    "adapter URLs must use https (set allow_insecure_http to override)"
                )
        return self


class HttpClient:
    """httpx.AsyncClient bound to one hospital: base URL, auth header and error mapping."""

    def __init__(
        self, cfg: HttpConfig, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.cfg = cfg
        self._client = httpx.AsyncClient(
            base_url=cfg.base_url,
            headers=cfg.headers,
            timeout=httpx.Timeout(cfg.read_timeout_s, connect=cfg.connect_timeout_s),
            transport=transport,
            follow_redirects=False,
        )
        self._token: str | None = None
        self._token_expiry = 0.0
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    def same_origin(self, url: str) -> bool:
        """True if `url` (e.g. a FHIR paging link) points at this hospital's base URL, so the
        bearer token is never sent anywhere else."""
        if not url.startswith(("http://", "https://")):
            return True
        return url == self.cfg.base_url or url.startswith(self.cfg.base_url + "/")

    async def _auth_header(self, *, refresh: bool = False) -> dict[str, str]:
        auth = self.cfg.auth
        if auth.type == "bearer":
            assert auth.token is not None
            return {"Authorization": f"Bearer {auth.token.get_secret_value()}"}
        if auth.type == "client_credentials":
            return {"Authorization": f"Bearer {await self._client_credentials(refresh)}"}
        return {}

    async def _client_credentials(self, refresh: bool) -> str:
        async with self._token_lock:
            if not refresh and self._token and time.monotonic() < self._token_expiry:
                return self._token
            auth = self.cfg.auth
            assert auth.token_url and auth.client_id and auth.client_secret
            form = {
                "grant_type": "client_credentials",
                "client_id": auth.client_id,
                "client_secret": auth.client_secret.get_secret_value(),
            }
            if auth.scope:
                form["scope"] = auth.scope
            resp = await self._send("POST", auth.token_url, data=form)
            _raise_for_status(resp, what="token")
            try:
                body = resp.json()
                token = str(body["access_token"])
                expires_in = float(body.get("expires_in", 300))
            except (ValueError, KeyError, TypeError) as exc:
                raise AdapterRejected("token endpoint returned no access_token") from exc
            self._token = token
            self._token_expiry = time.monotonic() + max(expires_in - 30.0, 1.0)
            return token

    async def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            return await self._client.request(method, url, **kw)
        except httpx.TimeoutException as exc:
            raise AdapterError("timeout") from exc
        except httpx.TransportError as exc:
            raise AdapterError(type(exc).__name__) from exc

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Send with auth. A 401 under client credentials refreshes the token once. Status
        handling is left to the caller (see `raise_for_status`)."""
        if not self.same_origin(url):
            raise AdapterRejected("refusing to follow a URL outside the hospital base URL")
        hdrs = dict(headers or {})
        resp = await self._send(
            method, url, params=params, json=json, headers=hdrs | await self._auth_header()
        )
        if resp.status_code == 401 and self.cfg.auth.type == "client_credentials":
            resp = await self._send(
                method,
                url,
                params=params,
                json=json,
                headers=hdrs | await self._auth_header(refresh=True),
            )
        return resp


def _raise_for_status(resp: httpx.Response, *, what: str) -> None:
    code = resp.status_code
    if 200 <= code < 300:
        return
    if code == 429 or code >= 500:
        raise AdapterError(f"{what}: hospital returned {code}")
    raise AdapterRejected(f"{what}: hospital returned {code}")


def raise_for_status(resp: httpx.Response, *, what: str) -> None:
    _raise_for_status(resp, what=what)


def json_body(resp: httpx.Response, *, what: str) -> Any:
    try:
        return resp.json()
    except ValueError as exc:
        raise AdapterRejected(f"{what}: hospital returned malformed JSON") from exc
