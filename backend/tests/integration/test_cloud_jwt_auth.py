"""Cloud JWT authorization, role matrix, Lambda handler, and packaged benchmark tests."""

from __future__ import annotations

import json

import pytest

from wintermesh.application import (
    ActorRole,
    ForbiddenError,
    UnauthorizedError,
    resolve_actor,
    resolve_actor_from_jwt_claims,
)
from wintermesh.handlers.lambda_handler import _invoke_asgi
from wintermesh.handlers.api import create_app

pytestmark = pytest.mark.integration


def test_cloud_mode_disables_local_dev_auth_even_if_flag_mistakenly_true() -> None:
    headers = {"x-actor-id": "spoofed-op", "x-actor-role": "OPERATOR"}
    for env_name in ("dev", "staging", "prod"):
        with pytest.raises(UnauthorizedError):
            resolve_actor(
                headers=headers,
                jwt_claims=None,
                env={"WINTERMESH_ENV": env_name, "ALLOW_DEV_AUTH": "true"},
            )


def test_jwt_claims_resolve_operator_driver_admin_and_reject_invalid() -> None:
    op = resolve_actor_from_jwt_claims({"sub": "u-op", "cognito:groups": "[OPERATORS]"})
    assert op.role == ActorRole.OPERATOR
    assert op.auth_mode == "COGNITO_JWT"

    drv = resolve_actor_from_jwt_claims({"sub": "u-drv", "cognito:groups": ["DRIVERS"], "custom:device_id": "tab-4"})
    assert drv.role == ActorRole.DRIVER
    assert drv.producer_id == "tab-4"

    adm = resolve_actor_from_jwt_claims({"sub": "u-adm", "custom:role": "ADMIN"})
    assert adm.role == ActorRole.ADMIN

    with pytest.raises(UnauthorizedError):
        resolve_actor_from_jwt_claims({})

    with pytest.raises(ForbiddenError):
        resolve_actor_from_jwt_claims({"sub": "u-nobody", "cognito:groups": ["GUESTS"]})


@pytest.mark.anyio
async def test_lambda_apigw_v2_jwt_rbac_and_packaged_benchmarks() -> None:
    app = create_app(env={"WINTERMESH_ENV": "prod", "USE_IN_MEMORY_REPO": "true", "ALLOW_DEV_AUTH": "false"})

    # 1. Public health succeeds without JWT
    r_health = await _invoke_asgi(
        app,
        {
            "rawPath": "/v1/health",
            "requestContext": {"http": {"method": "GET", "path": "/v1/health"}},
        },
    )
    assert r_health["statusCode"] == 200

    # 2. Unauthenticated mutation fails closed (401) even with spoofed dev headers
    r_unauth = await _invoke_asgi(
        app,
        {
            "rawPath": "/v1/stops",
            "headers": {"x-actor-id": "evil", "x-actor-role": "OPERATOR", "content-type": "application/json"},
            "body": json.dumps({"stop_id": "S1", "name": "Hub", "lat": 45.5, "lon": -73.6}),
            "requestContext": {"http": {"method": "POST", "path": "/v1/stops"}},
        },
    )
    assert r_unauth["statusCode"] == 401

    # 3. Authenticated DRIVER cannot create stops (403)
    r_drv_forbid = await _invoke_asgi(
        app,
        {
            "rawPath": "/v1/stops",
            "headers": {"content-type": "application/json"},
            "body": json.dumps({"stop_id": "S1", "name": "Hub", "lat": 45.5, "lon": -73.6}),
            "requestContext": {
                "http": {"method": "POST", "path": "/v1/stops"},
                "authorizer": {"jwt": {"claims": {"sub": "drv-1", "cognito:groups": "[DRIVERS]"}}},
            },
        },
    )
    assert r_drv_forbid["statusCode"] == 403

    # 4. Authenticated OPERATOR can create stops (201)
    r_op_ok = await _invoke_asgi(
        app,
        {
            "rawPath": "/v1/stops",
            "headers": {"content-type": "application/json"},
            "body": json.dumps({"stop_id": "S1", "name": "Hub", "lat": 45.5, "lon": -73.6}),
            "requestContext": {
                "http": {"method": "POST", "path": "/v1/stops"},
                "authorizer": {"jwt": {"claims": {"sub": "op-1", "cognito:groups": "[OPERATORS]"}}},
            },
        },
    )
    assert r_op_ok["statusCode"] == 201

    # 5. Packaged benchmark artifact resolves cleanly from src/wintermesh/benchmarks_data/
    r_bench = await _invoke_asgi(
        app,
        {
            "rawPath": "/v1/benchmarks/results",
            "requestContext": {"http": {"method": "GET", "path": "/v1/benchmarks/results"}},
        },
    )
    assert r_bench["statusCode"] == 200
    bench_body = json.loads(r_bench["body"])
    assert len(bench_body["results"]) == 10
    assert bench_body["data_origin"] == "SIMULATED"
