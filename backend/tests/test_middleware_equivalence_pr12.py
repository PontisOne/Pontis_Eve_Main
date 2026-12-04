"""Compare the extracted stack against the committed pre-extraction middleware."""

import ast
import asyncio
import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request as StarletteRequest

from app import http_middleware


NAMES = (
    "reject_empty_voice_transcript_early", "protect_resume_processing",
    "enforce_candidate_route_ownership", "add_security_headers",
)
BASE = "3b48e4ecf3a54551ef16aed2f5c00153824d71f8"


def build_app(baseline):
    trace = []
    semaphore = asyncio.Semaphore(1)

    def verify(token, candidate):
        if token != "Bearer valid":
            raise HTTPException(status_code=401, detail="invalid session")

    deps = http_middleware.MiddlewareDependencies(
        rate_limited=lambda _: False, semaphore=lambda: semaphore,
        timeout=lambda: 1, bearer_token=lambda value: value,
        verify_session=verify, is_production=lambda: True,
    )
    if baseline:
        root = Path(__file__).resolve().parents[2]
        source = subprocess.check_output(
            ["git", "-C", str(root), "show", f"{BASE}:backend/server.py"], encoding="utf-8"
        )
        tree = ast.parse(source)
        funcs = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name in NAMES]
        for node in funcs:
            node.decorator_list = []
        namespace = dict(asyncio=asyncio, json=json, re=re, JSONResponse=JSONResponse,
                         StarletteRequest=StarletteRequest, HTTPException=HTTPException,
                         _resume_rate_limited=deps.rate_limited, _resume_processing_semaphore=semaphore,
                         RESUME_PROCESSING_TIMEOUT_SECONDS=1, _get_bearer_token=deps.bearer_token,
                         _verify_candidate_session_token=verify, _runtime_environment=lambda: "production",
                         _PRODUCTION_ENVIRONMENTS={"production"})
        exec(compile(ast.fix_missing_locations(ast.Module(body=funcs, type_ignores=[])), "baseline-server", "exec"), namespace)
    else:
        namespace = {name: getattr(http_middleware, name) for name in NAMES}

    app = FastAPI()

    def instrument(name, function):
        async def dispatch(request, call_next):
            trace.append(name + ":request")
            try:
                if baseline:
                    response = await function(request, call_next)
                else:
                    response = await function(request, call_next, deps)
            except BaseException:
                trace.append(name + ":exception")
                raise
            trace.append(name + ":response")
            return response
        return dispatch

    for name in NAMES:
        app.middleware("http")(instrument(name, namespace[name]))
    app.add_middleware(CORSMiddleware, allow_origins=["http://example.test"], allow_methods=["*"], allow_headers=["*"], allow_credentials=True)

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    @app.get("/http-error")
    async def http_error():
        raise HTTPException(status_code=418, detail="teapot")

    @app.get("/unhandled")
    async def unhandled():
        raise ValueError("unhandled")

    return TestClient(app, raise_server_exceptions=False), trace


@pytest.mark.parametrize("method,path,headers,body", [
    ("GET", "/ok", {}, None),
    ("OPTIONS", "/ok", {"Access-Control-Request-Method": "GET"}, None),
    ("POST", "/api/voice/candidate-intake", {}, {"transcript": ""}),
    ("GET", "/api/candidate/12345678-1234-1234-1234-123456789012/profile", {}, None),
    ("GET", "/http-error", {}, None),
    ("GET", "/unhandled", {}, None),
])
def test_baseline_and_extracted_stack_are_equivalent(method, path, headers, body):
    observations = []
    for baseline in (True, False):
        client, trace = build_app(baseline)
        response = client.request(method, path, headers={"Origin": "http://example.test", **headers}, json=body)
        relevant = {k: v for k, v in response.headers.items() if k in {
            "access-control-allow-origin", "access-control-allow-credentials",
            "access-control-allow-methods", "x-frame-options", "x-content-type-options",
            "referrer-policy", "strict-transport-security", "content-type",
        }}
        observations.append((response.status_code, response.content, relevant, trace))
    assert observations[0] == observations[1]
