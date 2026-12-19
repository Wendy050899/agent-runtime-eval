from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Header, HTTPException

from app.config import Settings

VALID_ROLES = {"viewer", "operator", "approver", "admin"}


def extract_api_key(x_api_key: str | None, authorization: str | None) -> str | None:
    """Extract an API key from X-API-Key or Authorization: Bearer without validating it."""
    if x_api_key:
        return x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return None


@dataclass(frozen=True)
class Principal:
    name: str
    role: str


class ApiAuthenticator:
    """API key -> (role, name) mapping with constant-time key comparison.

    Keys are configured with ``API_KEYS=key:role:name[,key:role:name...]``. Health checks are
    intentionally public; every business endpoint requires a valid key unless
    ``API_AUTH_REQUIRED=false`` is explicitly set for local development.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._entries: list[tuple[str, Principal]] = []
        for key, spec in settings.api_keys.items():
            if ":" not in spec:
                raise RuntimeError("API_KEYS value must be role:name")
            role, name = spec.split(":", 1)
            if role not in VALID_ROLES or not name:
                raise RuntimeError(f"invalid API_KEYS entry role/name for key {key[:4]}...")
            self._entries.append((key, Principal(name=name, role=role)))
        if settings.api_auth_required and not self._entries:
            raise RuntimeError(
                "API authentication is required but API_KEYS is empty; set "
                "API_KEYS=key:role:name,... or API_AUTH_REQUIRED=false for local development"
            )

    def principal_for(self, api_key: str | None) -> Principal | None:
        if not api_key:
            return None
        for candidate, principal in self._entries:
            if hmac.compare_digest(api_key, candidate):
                return principal
        return None

    def require(self, *roles: str) -> Callable[..., Principal]:
        """Return a FastAPI dependency that authenticates and authorizes a principal."""
        allowed = set(roles) | {"admin"}

        def dependency(
            x_api_key: str | None = Header(default=None, alias="X-API-Key"),
            authorization: str | None = Header(default=None),
        ) -> Principal:
            if not self.settings.api_auth_required:
                return Principal(name="anonymous", role="admin")
            key = extract_api_key(x_api_key, authorization)
            principal = self.principal_for(key)
            if principal is None:
                raise HTTPException(
                    status_code=401,
                    detail="missing or invalid API key",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if principal.role not in allowed:
                raise HTTPException(status_code=403, detail=f"role {principal.role!r} is not permitted")
            return principal

        return dependency
