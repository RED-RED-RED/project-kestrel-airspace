"""
core/auth.py
============
Optional API key authentication.

If KESTREL_API_KEY is set in docker/.env (it reaches the server as API_KEY), all
/api/* requests must include:
    X-Api-Key: <your-key>

Browsers can't add a header to a WebSocket, so the dashboard sends the key as its
first message instead (api/routes/websocket.py).

If KESTREL_API_KEY is empty (default), auth is disabled — suitable for trusted
LAN deployments or development. The /health endpoint is always unauthenticated.
"""

import secrets

from fastapi import Header, HTTPException, status
from core.config import get_settings


def key_matches(given: str, *keys: str) -> bool:
    """True if `given` is one of the keys that are set (constant-time compare)."""
    return any(k and secrets.compare_digest(given.encode(), k.encode()) for k in keys)


async def require_api_key(x_api_key: str = Header(default="")) -> None:
    """FastAPI dependency — validates X-Api-Key header when auth is enabled."""
    settings = get_settings()
    if not settings.api_key:
        return  # Auth disabled
    if not key_matches(x_api_key, settings.api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )
