"""AWS Lambda entrypoint for Amazon API Gateway HTTP API (payload v2.0).

Extracts validated Cognito JWT authorizer claims from
`event["requestContext"]["authorizer"]["jwt"]["claims"]`, keeps cloud mode
fail-closed, and dispatches requests to `WinterMeshService` via the exact same
FastAPI application routes without requiring external ASGI wrapper libraries.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from wintermesh.handlers.api import create_app

_APP = None


def _get_app():
    global _APP
    if _APP is None:
        _APP = create_app()
    return _APP


async def _invoke_asgi(app: Any, event: dict[str, Any]) -> dict[str, Any]:
    http_ctx = event.get("requestContext", {}).get("http", {})
    method = http_ctx.get("method", "GET").upper()
    path = event.get("rawPath") or http_ctx.get("path", "/v1/health")
    query_string = (event.get("rawQueryString") or "").encode("latin-1")
    raw_headers = event.get("headers") or {}
    headers = [(k.lower().encode("latin-1"), str(v).encode("latin-1")) for k, v in raw_headers.items()]
    body_str = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64

        body_bytes = base64.b64decode(body_str)
    else:
        body_bytes = body_str.encode("utf-8")

    # Inject API Gateway validated Cognito JWT claims into ASGI scope state
    jwt_claims = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("jwt", {})
        .get("claims")
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": query_string,
        "headers": headers,
        "state": {"jwt_claims": jwt_claims} if jwt_claims else {},
    }

    body_sent = False
    status_code = 500
    resp_headers: dict[str, str] = {}
    resp_chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1")] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            resp_chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return {
        "statusCode": status_code,
        "headers": resp_headers or {"content-type": "application/json"},
        "body": b"".join(resp_chunks).decode("utf-8"),
    }


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """Lambda handler for API Gateway HTTP API v2."""
    try:
        return asyncio.run(_invoke_asgi(_get_app(), event))
    except Exception:
        return {
            "statusCode": 500,
            "headers": {"content-type": "application/json"},
            "body": json.dumps(
                {
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "An unexpected internal error occurred.",
                        "retryable": True,
                    }
                }
            ),
        }
