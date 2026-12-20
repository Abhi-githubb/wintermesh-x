"""Authentication & authorization boundary for WinterMesh X.

Cloud / deployed mode fails closed: requests without validated Cognito JWT
claims are rejected with 401 Unauthorized. Local development header auth is
strictly isolated behind BOTH `WINTERMESH_ENV=local` and `ALLOW_DEV_AUTH=true`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from typing import Mapping

from wintermesh.domain.errors import DomainError


class ActorRole(StrEnum):
    OPERATOR = "OPERATOR"
    DRIVER = "DRIVER"
    ADMIN = "ADMIN"
    SIMULATOR = "SIMULATOR"


class UnauthorizedError(DomainError):
    code = "UNAUTHORIZED"


class ForbiddenError(DomainError):
    code = "FORBIDDEN"


@dataclass(frozen=True, slots=True)
class ActorContext:
    actor_id: str
    role: ActorRole
    auth_mode: str  # "COGNITO_JWT" or "DEV_LOCAL"
    producer_id: str | None = None


def is_local_dev_auth_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return (
        source.get("WINTERMESH_ENV", "prod").lower() == "local"
        and source.get("ALLOW_DEV_AUTH", "false").lower() == "true"
    )


def resolve_actor_from_jwt_claims(claims: Mapping[str, object] | None) -> ActorContext:
    """Build ActorContext from validated API Gateway Cognito JWT authorizer claims."""
    if not claims:
        raise UnauthorizedError("Missing validated authentication token claims.")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise UnauthorizedError("Authenticated token missing valid 'sub' claim.")

    raw_role = claims.get("custom:role")
    role: ActorRole | None = None
    if isinstance(raw_role, str):
        try:
            role = ActorRole(raw_role.upper())
        except ValueError:
            role = None

    if role is None:
        groups = claims.get("cognito:groups")
        group_list: list[str] = []
        if isinstance(groups, list):
            group_list = [str(g).upper() for g in groups]
        elif isinstance(groups, str):
            # API Gateway HTTP API v2 may serialize groups as "[admins operators]" or "operators"
            cleaned = groups.strip("[]")
            group_list = [g.strip().upper() for g in cleaned.replace(",", " ").split() if g.strip()]

        for candidate in (ActorRole.ADMIN, ActorRole.OPERATOR, ActorRole.DRIVER, ActorRole.SIMULATOR):
            if candidate.value in group_list or f"{candidate.value}S" in group_list:
                role = candidate
                break

    if role is None:
        raise ForbiddenError("Authenticated user has no authorized WinterMesh role claim.")

    device_id = claims.get("custom:device_id")
    return ActorContext(
        actor_id=sub.strip(),
        role=role,
        auth_mode="COGNITO_JWT",
        producer_id=str(device_id) if device_id else sub.strip(),
    )


def resolve_actor(
    *,
    headers: Mapping[str, str],
    jwt_claims: Mapping[str, object] | None = None,
    env: Mapping[str, str] | None = None,
) -> ActorContext:
    """Resolve authenticated actor; fail closed in non-local environments."""
    if jwt_claims:
        return resolve_actor_from_jwt_claims(jwt_claims)

    if not is_local_dev_auth_enabled(env):
        raise UnauthorizedError(
            "Authentication required. Cloud mode fails closed without valid JWT authorizer claims."
        )

    lower_headers = {k.lower(): v for k, v in headers.items()}
    actor_id = lower_headers.get("x-actor-id", "").strip()
    raw_role = lower_headers.get("x-actor-role", "").strip().upper()
    if not actor_id or not raw_role:
        raise UnauthorizedError(
            "Local dev auth requires X-Actor-Id and X-Actor-Role headers."
        )
    try:
        role = ActorRole(raw_role)
    except ValueError as exc:
        raise ForbiddenError(f"Unsupported role '{raw_role}'.") from exc

    producer_id = lower_headers.get("x-producer-id", actor_id).strip() or actor_id
    return ActorContext(
        actor_id=actor_id,
        role=role,
        auth_mode="DEV_LOCAL",
        producer_id=producer_id,
    )


def require_role(actor: ActorContext, allowed: set[ActorRole]) -> None:
    """Enforce server-side role authorization."""
    if actor.role == ActorRole.ADMIN:
        return
    if actor.role not in allowed:
        allowed_names = ", ".join(sorted(r.value for r in allowed))
        raise ForbiddenError(
            f"Role '{actor.role.value}' is not authorized for this action. Allowed: [{allowed_names}]."
        )
