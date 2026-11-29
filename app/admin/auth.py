"""Admin API auth (PRD 9.4, 10): HS256 JWT bearer tokens with hospital-scoped roles.

Claims: `sub` (staff user id), `role`, `hospital_ids` (list of hospital UUIDs), `exp`.
Roles:
- `superadmin`: every hospital, including network-level (hospital-less) tickets.
- `hospital_admin`: its hospitals: documents, handoffs and (phase 9) the rest of the admin API.
- `helpdesk`: its hospitals' handoff tickets only.

Missing, malformed, expired or wrongly signed tokens -> 401. A valid token for another
hospital, or a role without the permission -> 403."""

from __future__ import annotations

import enum
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

JWT_ALGORITHM = "HS256"


class Role(enum.StrEnum):
    SUPERADMIN = "superadmin"
    HOSPITAL_ADMIN = "hospital_admin"
    HELPDESK = "helpdesk"


@dataclass(frozen=True)
class AdminPrincipal:
    sub: str
    role: Role
    hospital_ids: frozenset[uuid.UUID]

    @property
    def actor(self) -> str:
        """For audit_log.actor."""
        return f"admin:{self.sub}"

    @property
    def is_superadmin(self) -> bool:
        return self.role == Role.SUPERADMIN

    def can_access(self, hospital_id: uuid.UUID | None) -> bool:
        if self.is_superadmin:
            return True
        return hospital_id is not None and hospital_id in self.hospital_ids

    def require_hospital(self, hospital_id: uuid.UUID | None) -> None:
        if not self.can_access(hospital_id):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "not allowed for this hospital")


_bearer = HTTPBearer(auto_error=False)


def _unauthorized(detail: str = "invalid or missing token") -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"}
    )


def decode_token(token: str, settings: Settings) -> AdminPrincipal:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[JWT_ALGORITHM],
            options={"require": ["sub", "role", "exp"]},
            leeway=settings.jwt_leeway_s,
        )
    except jwt.PyJWTError as exc:
        raise _unauthorized() from exc
    try:
        role = Role(str(claims["role"]))
        raw_ids = claims.get("hospital_ids") or []
        if not isinstance(raw_ids, list):
            raise TypeError("hospital_ids must be a list")
        hospital_ids = frozenset(uuid.UUID(str(h)) for h in raw_ids)
        sub = str(claims["sub"]).strip()
    except (ValueError, TypeError) as exc:
        raise _unauthorized("invalid token claims") from exc
    if not sub:
        raise _unauthorized("invalid token claims")
    return AdminPrincipal(sub=sub, role=role, hospital_ids=hospital_ids)


async def require_admin(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminPrincipal:
    """FastAPI dependency: the authenticated staff member (any role)."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    return decode_token(credentials.credentials, settings)


Admin = Annotated[AdminPrincipal, Depends(require_admin)]


def require_role(*roles: Role) -> Callable[..., Awaitable[AdminPrincipal]]:
    """Dependency factory: the principal must hold one of `roles` (superadmin always may)."""
    allowed = {*roles, Role.SUPERADMIN}

    async def dep(principal: Admin) -> AdminPrincipal:
        if principal.role not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "role not allowed")
        return principal

    return dep


def require_hospital_scope(*roles: Role) -> Callable[..., Awaitable[AdminPrincipal]]:
    """Dependency factory for routes with a `{hospital_id}` path parameter: role check plus
    the hospital must be in the token's `hospital_ids` (superadmin: any)."""
    role_dep = require_role(*roles) if roles else require_admin

    # A plain default (not Annotated): with postponed annotations FastAPI could not resolve
    # an Annotated[...] that refers to the local `role_dep`.
    async def dep(
        hospital_id: uuid.UUID,
        principal: AdminPrincipal = Depends(role_dep),  # noqa: B008
    ) -> AdminPrincipal:
        principal.require_hospital(hospital_id)
        return principal

    return dep


def issue_token(
    settings: Settings,
    *,
    sub: str,
    role: Role | str,
    hospital_ids: list[uuid.UUID] | None = None,
    ttl_s: int = 3600,
    **extra: Any,
) -> str:
    """Mint a token (tests, CLI, the phase 9 login flow)."""
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": sub,
        "role": str(role),
        "hospital_ids": [str(h) for h in hospital_ids or []],
        "iat": now,
        "exp": now + timedelta(seconds=ttl_s),
        **extra,
    }
    return jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm=JWT_ALGORITHM)
