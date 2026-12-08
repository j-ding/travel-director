"""Placeholder for the public MCP endpoint (real MCP server arrives in Phase 6).

It exists now so the Tailscale Funnel route and bearer-token auth can be tested end to end:
without a token -> 401; with the right token -> 200 and this JSON.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from app.core.security import require_mcp_token

router = APIRouter(tags=["mcp"], dependencies=[Depends(require_mcp_token)])


@router.api_route("/mcp", methods=["GET", "POST"])
def mcp_placeholder() -> dict:
    return {"service": "travel-director", "mcp": "not enabled yet (Phase 6)", "auth": "ok"}
