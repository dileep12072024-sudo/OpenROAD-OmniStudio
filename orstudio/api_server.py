"""Unified Starlette API + Web Studio UI + Token Auth + MCP server for OpenROAD-OmniStudio."""

from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .jobs import JobManager
from .mcp_server import create_mcp_server
from .models import DesignSpec


def _check_bearer(headers: Any, expected_token: str | None) -> bool:
    if not expected_token:
        return True
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
        return secrets.compare_digest(supplied, expected_token)
    x_tok = headers.get("x-orstudio-token") or ""
    return bool(x_tok) and secrets.compare_digest(x_tok, expected_token)


def create_app(mount_mcp: bool = True, auth_token: str | None = None) -> Starlette:
    mcp_srv, registry = create_mcp_server()
    jobs = JobManager()
    token = auth_token if auth_token is not None else os.environ.get("ORSTUDIO_TOKEN")
    web_index = Path(__file__).resolve().parent.parent / "web" / "index.html"

    mcp_http_app: Any | None = None
    if mount_mcp:
        if hasattr(mcp_srv, "streamable_http_app"):
            mcp_http_app = mcp_srv.streamable_http_app()
        elif hasattr(mcp_srv, "sse_app"):
            mcp_http_app = mcp_srv.sse_app()

    @asynccontextmanager
    async def lifespan(_: Starlette):
        if mount_mcp and mcp_http_app is not None and hasattr(mcp_srv, "session_manager"):
            async with mcp_srv.session_manager.run():
                yield
        else:
            yield

    async def studio_ui(_: Request) -> HTMLResponse:
        if web_index.exists():
            return HTMLResponse(web_index.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>OpenROAD-OmniStudio</h1><p>web/index.html missing.</p>")

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "auth_required": bool(token), "tools": len(registry.list_tool_names())})

    async def capabilities(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "doctor": registry.invoke("or_doctor"), "tools": registry.list_tool_names()})

    async def openai_tools(_: Request) -> JSONResponse:
        return JSONResponse({"tools": registry.export_openai_tools()})

    async def call_tool(request: Request) -> JSONResponse:
        if not _check_bearer(request.headers, token):
            return JSONResponse({"ok": False, "error": "unauthorized", "summary": "Invalid or missing bearer token."}, status_code=401)
        tool_name = request.path_params["tool_name"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        return JSONResponse(registry.invoke(tool_name, body if isinstance(body, dict) else {}))

    async def ws_endpoint(websocket: WebSocket) -> None:
        if token:
            q_tok = websocket.query_params.get("token", "")
            if not (_check_bearer(websocket.headers, token) or (q_tok and secrets.compare_digest(q_tok, token))):
                await websocket.close(code=4401)
                return
        await websocket.accept()
        try:
            while True:
                msg = await websocket.receive_json()
                t_name = str(msg.get("tool", ""))
                args = msg.get("arguments") or {}
                await websocket.send_json(registry.invoke(t_name, args if isinstance(args, dict) else {}))
        except WebSocketDisconnect:
            pass

    async def create_colab_job(request: Request) -> JSONResponse:
        if not _check_bearer(request.headers, token):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
            spec = DesignSpec.model_validate(body.get("spec") if isinstance(body, dict) and "spec" in body else body)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": "invalid_spec", "summary": str(exc)}, status_code=400)
        ttl = int(body.get("ttl_seconds", 900)) if isinstance(body, dict) else 900
        return JSONResponse(jobs.create_job(spec, ttl_seconds=ttl))

    async def claim_colab_job(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization") or ""
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.headers.get("x-job-token") or "")
        code, payload = jobs.claim_job(request.path_params["job_id"], tok)
        return JSONResponse(payload, status_code=code)

    async def resume_colab_job(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization") or ""
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.headers.get("x-job-token") or "")
        code, payload = jobs.resume_job(request.path_params["job_id"], tok)
        return JSONResponse(payload, status_code=code)

    async def progress_colab_job(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization") or ""
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.headers.get("x-job-token") or "")
        try:
            body = await request.json()
        except Exception:
            body = {}
        code, payload = jobs.submit_progress(request.path_params["job_id"], tok, body if isinstance(body, dict) else {})
        return JSONResponse(payload, status_code=code)

    async def report_colab_job(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization") or ""
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else (request.headers.get("x-job-token") or "")
        try:
            body = await request.json()
        except Exception:
            body = {}
        code, payload = jobs.submit_report(request.path_params["job_id"], tok, body if isinstance(body, dict) else {})
        return JSONResponse(payload, status_code=code)

    async def get_colab_job(request: Request) -> JSONResponse:
        code, payload = jobs.get_public_status(request.path_params["job_id"])
        return JSONResponse(payload, status_code=code)

    async def get_colab_checkpoint(request: Request) -> Response:
        raw = jobs.get_checkpoint_tar(request.path_params["job_id"])
        if not raw:
            return JSONResponse({"ok": False, "error": "checkpoint_not_found"}, status_code=404)
        return Response(content=raw, media_type="application/gzip")

    async def get_colab_image(request: Request) -> Response:
        raw = jobs.get_report_image(request.path_params["job_id"], request.path_params["name"])
        if not raw:
            return JSONResponse({"ok": False, "error": "image_not_found"}, status_code=404)
        return Response(content=raw, media_type="image/webp")

    async def get_colab_artifact(request: Request) -> Response:
        raw, fname = jobs.get_artifact_zip(request.path_params["job_id"])
        if not raw:
            return JSONResponse({"ok": False, "error": "artifact_not_found"}, status_code=404)
        return Response(
            content=raw,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    routes: list[Route | WebSocketRoute | Mount] = [
        Route("/", studio_ui, methods=["GET"]),
        Route("/studio", studio_ui, methods=["GET"]),
        Route("/health", health, methods=["GET"]),
        Route("/v1/capabilities", capabilities, methods=["GET"]),
        Route("/v1/tools/openai", openai_tools, methods=["GET"]),
        Route("/v1/tools/{tool_name}", call_tool, methods=["POST"]),
        Route("/v1/jobs", create_colab_job, methods=["POST"]),
        Route("/v1/jobs/{job_id}/claim", claim_colab_job, methods=["POST"]),
        Route("/v1/jobs/{job_id}/resume", resume_colab_job, methods=["POST"]),
        Route("/v1/jobs/{job_id}/progress", progress_colab_job, methods=["POST"]),
        Route("/v1/jobs/{job_id}/report", report_colab_job, methods=["POST"]),
        Route("/v1/jobs/{job_id}", get_colab_job, methods=["GET"]),
        Route("/v1/jobs/{job_id}/checkpoint.tar.gz", get_colab_checkpoint, methods=["GET"]),
        Route("/v1/jobs/{job_id}/images/{name}", get_colab_image, methods=["GET"]),
        Route("/v1/jobs/{job_id}/artifact.zip", get_colab_artifact, methods=["GET"]),
        WebSocketRoute("/v1/ws", ws_endpoint),
    ]
    if mcp_http_app is not None:
        routes.append(Mount("/mcp", app=mcp_http_app))

    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Orstudio-Token"],
        )
    ]
    return Starlette(routes=routes, lifespan=lifespan, middleware=middleware)
