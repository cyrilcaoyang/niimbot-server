from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ValidationError
from sdl_lab_contract import ClaimResponse, EquipmentStatus, HealthResponse, ProbeResponse

from .models import (
    ActionResult,
    ClaimInput,
    DeviceInfo,
    Job,
    LabelInfo,
    PowerInfo,
    PowerSetting,
    PrintRequest,
    ReconcileRequest,
    Refusal,
    RenderRequest,
    Settings,
    StrictModel,
    TemplateInfo,
)
from .printing import PreparedLabel
from .service import Refused, Service
from .templates import TEMPLATES, render_template

Token = Annotated[str | None, Header(alias="X-Claim-Token")]
ERRORS = {code: {"model": Refusal} for code in (401, 409, 412, 423, 503)}


class RenderedLabel(StrictModel):
    template: str
    approval_sha256: str  # Digest of ``label``; what a human approves after seeing the PNG.
    label: PreparedLabel


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        messages, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > 1_500_000:
                response = JSONResponse(
                    {"detail": "Request exceeds 1.5 MB", "code": "too_large"}, status_code=413
                )
                return await response(scope, receive, send)
            messages.append(message)
            if not message.get("more_body"):
                break

        async def replay():
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)


def create_app(settings: Settings | None = None, driver=None):
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        app.state.service = Service(settings, driver)
        try:
            yield
        finally:
            await app.state.service.close()

    app = FastAPI(title="Niimbot label-printer server", version="0.1.0", lifespan=lifespan)
    app.add_middleware(BodyLimit)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST"],
            allow_headers=["X-Claim-Token", "Content-Type"],
        )

    @app.exception_handler(Refused)
    async def refused(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content=Refusal(
                detail=exc.detail,
                code=exc.code,
                required_actions=exc.actions,
                claimed_by=request.app.state.service.current_claim()
                if exc.code == "claimed"
                else None,
            ).model_dump(mode="json"),
        )

    @app.get("/", response_model=ProbeResponse)
    def probe():
        return ProbeResponse(
            equipment_id=settings.equipment_id,
            equipment_name="Niimbot " + settings.model_name,
            protocol_version="1.2",
        )

    @app.get("/health", response_model=HealthResponse)
    def health():
        return HealthResponse(status="healthy")

    @app.get("/status", response_model=EquipmentStatus)
    async def status(request: Request):
        """Cached local state only. Never scans, connects, or writes to the printer."""
        return request.app.state.service.status()

    @app.get("/jobs/{job_id}", response_model=Job, responses={404: {"model": Refusal}})
    async def job(job_id: UUID, request: Request):
        result = request.app.state.service.journal.get(str(job_id))
        if not result:
            raise Refused(404, "not_found", "Job not found")
        return result

    @app.post("/control/claim", response_model=ClaimResponse, responses=ERRORS)
    async def claim(body: ClaimInput, request: Request):
        return request.app.state.service.acquire(body)

    @app.post("/control/heartbeat", status_code=204, responses=ERRORS)
    async def heartbeat(request: Request, token: Token = None):
        request.app.state.service.heartbeat(token)
        return Response(status_code=204)

    @app.post("/control/release", status_code=204)
    async def release(request: Request, token: Token = None):
        request.app.state.service.release(token)
        return Response(status_code=204)

    @app.post("/control/scan", response_model=list[DeviceInfo], responses=ERRORS)
    async def scan(request: Request, token: Token = None):
        try:
            return await request.app.state.service.scan(token)
        except Refused:
            raise
        except Exception as exc:
            raise Refused(503, "scan_failed", str(exc)) from exc

    @app.post("/control/label-info", response_model=LabelInfo, responses=ERRORS)
    async def label_info(request: Request, token: Token = None):
        """Explicit RFID/paper query; no feed or print. Status only exposes the cached snapshot."""
        return await request.app.state.service.label_info(token)

    @app.post("/control/power-info", response_model=PowerInfo, responses=ERRORS)
    async def power_info(request: Request, token: Token = None):
        """Explicit claimed model, firmware and shutdown-setting read; no print."""
        return await request.app.state.service.power(token)

    @app.post("/control/set-power", response_model=PowerInfo, responses=ERRORS)
    async def set_power(body: PowerSetting, request: Request, token: Token = None):
        """Set a B1 shutdown index once and verify readback. Does not guarantee no sleep."""
        return await request.app.state.service.power(token, body)

    @app.post("/control/connect", response_model=ActionResult, responses=ERRORS)
    async def connect(request: Request, token: Token = None):
        await request.app.state.service.connect(token)
        return ActionResult(message="Connected; no label printed")

    @app.post("/control/disconnect", response_model=ActionResult, responses=ERRORS)
    async def disconnect(request: Request, token: Token = None):
        await request.app.state.service.disconnect(token)
        return ActionResult(message="Disconnected; this is not a physical stop command")

    @app.post(
        "/control/print",
        status_code=202,
        response_model=Job,
        responses={**ERRORS, 400: {"model": Refusal}, 413: {"model": Refusal}},
    )
    async def print_label(body: PrintRequest, request: Request, token: Token = None):
        """Accept an authorized SDK job. Acceptance does not mean physical completion."""
        try:
            return request.app.state.service.submit(body, token)
        except ValueError as exc:
            raise Refused(400, "invalid_image", str(exc)) from exc

    @app.post("/control/reconcile", response_model=Job, responses=ERRORS)
    async def reconcile(body: ReconcileRequest, request: Request, token: Token = None):
        """Operator observation only. Never retransmits the job or changes the printer."""
        return request.app.state.service.reconcile(body, token)

    @app.get("/templates", response_model=list[TemplateInfo])
    def templates():
        """Named label layouts and their field schemas. No printer I/O."""
        return [
            TemplateInfo(
                name=t.name,
                description=t.description,
                revised=t.revised,
                min_width_px=t.min_width_px,
                min_height_px=t.min_height_px,
                fields_schema=t.fields.model_json_schema(),
            )
            for t in TEMPLATES.values()
        ]

    @app.post(
        "/templates/{name}/render",
        response_model=RenderedLabel,
        responses={400: {"model": Refusal}, 404: {"model": Refusal}},
    )
    def render(name: str, body: RenderRequest):
        """Render a preview for human review. Needs no claim and never contacts the printer.

        The returned label is prepared only: review the PNG, then submit its ``request``
        once through the claimed ``printer.print`` under an approved execution context.
        """
        if name not in TEMPLATES:
            raise Refused(404, "not_found", "Template not found")
        try:
            label = render_template(
                settings,
                name,
                body.fields,
                body.width_mm,
                body.length_mm,
                copies=body.copies,
                density=body.density,
            )
        except ValidationError as exc:
            detail = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'fields'}: {e['msg']}" for e in exc.errors()
            )
            raise Refused(400, "invalid_fields", detail) from exc
        except ValueError as exc:
            raise Refused(400, "invalid_label", str(exc)) from exc
        return RenderedLabel(template=name, approval_sha256=label.digest(), label=label)

    @app.get("/agent-docs", response_class=PlainTextResponse)
    def guide():
        return PlainTextResponse(
            files("niimbot_server").joinpath("agent-guide.md").read_text(),
            media_type="text/markdown",
        )

    @app.get("/llms.txt", response_class=PlainTextResponse)
    def index():
        return (
            "# Niimbot server\n- [Guide](/agent-docs)\n"
            "- [OpenAPI](/openapi.json)\n- [Swagger](/docs)\n- [Label templates](/templates)\n"
        )

    @app.get("/docs/agent")
    def agent_documentation():
        return {
            "documentation_version": "1.0",
            "equipment_kind": "other",
            "model": settings.model_name,
            "protocol_version": "1.2",
            "scope": "Single experimental label printer",
            "links": {
                "guide": "/agent-docs",
                "openapi": "/openapi.json",
                "templates": "/templates",
            },
            "agent_boundary": [
                "Use lab-skills and authorized plans; claims are not approval",
                "Never retry an uncertain print or reconcile without a human",
            ],
        }

    @app.get("/plans/actions")
    def actions():
        # Discovery only; this service does not yet implement the device-run plan executor.
        return {
            "actions": [
                {
                    "action": "printer.print",
                    "idempotent": True,
                    "args_schema": PrintRequest.model_json_schema(),
                    "description": "Job-ID deduplication; never repeat a physical print",
                },
            ]
        }

    return app
