"""Bearer-token checks. Constant-time comparison; no token, no detail in the error."""
from __future__ import annotations

import hmac

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings

_bearer = HTTPBearer(auto_error=False)


def _check(creds: HTTPAuthorizationCredentials | None, expected: str) -> None:
    if creds is None or not hmac.compare_digest(creds.credentials.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized",
                            headers={"WWW-Authenticate": "Bearer"})


def require_mcp_token(creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
                      settings: Settings = Depends(get_settings)) -> None:
    _check(creds, settings.mcp_bearer_token.get_secret_value())


def require_admin_token(creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
                        settings: Settings = Depends(get_settings)) -> None:
    _check(creds, settings.admin_token.get_secret_value())
