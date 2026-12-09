"""The machine API (contracts/api.openapi.yaml) as a FastAPI application.

Every read goes through the shared ``Queries`` implementation and every graph
through ``Graphs``; the only write is the acknowledge call, which needs the
``X-Requested-By: crewdash`` header. Errors are RFC 9457 problem documents whose
detail never repeats a data value. The event stream uses FastAPI's native
server-sent events: ``EventSourceResponse`` with ``ServerSentEvent``,
an id per event, ``Last-Event-ID`` from the request header (or the
``last_event_id`` query parameter), fed from an ``ingested_at`` cursor.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import datetime
from importlib import metadata
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, cast

from fastapi import Body, FastAPI, Header, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from crewdash.queries.client import StoreUnavailable
from crewdash.queries.timefmt import iso_required, parse_query_time, utcnow
from crewdash.serve.middleware import GuardMiddleware

if TYPE_CHECKING:
    from contracts.interfaces import Graphs, Queries, StreamType

LOG = logging.getLogger(__name__)

RUN_KEY: Final[str] = r"^[0-9a-f]{16}$"
SESSION_ID: Final[str] = r"^[A-Za-z0-9_-]{1,128}$"
STEP_ID: Final[str] = r"^(?:run|step-\d{2,})$"
FINDING_UID: Final[str] = r"^[0-9a-f]{64}$"
ANALYTIC_UID: Final[str] = r"^DET-\d{2}$"
CURSOR: Final[str] = r"^\d{13}-\d+$"
STREAM_TYPES: Final[str] = (
    r"^(detection|run|session|health|canary)(,(detection|run|session|health|canary))*$"
)
ACK_BY: Final[str] = r"^[A-Za-z0-9 ._@-]{1,64}$"
PROBLEM_TYPE: Final[str] = "application/problem+json"
TITLES: Final[dict[int, str]] = {
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    500: "Internal Server Error",
    503: "Service Unavailable",
}
STREAM_BATCH: Final[int] = 200


class AckBody(BaseModel):
    """Body of the acknowledge call (AckRequest); every key is optional."""

    model_config = ConfigDict(extra="forbid")
    acknowledged_by: Annotated[str, Field(pattern=ACK_BY)] = "operator"


def problem(status: int, detail: str) -> JSONResponse:
    """Return an RFC 9457 problem response; ``detail`` never holds data values."""
    return JSONResponse(
        {
            "type": "about:blank",
            "title": TITLES.get(status, "Error"),
            "status": status,
            "detail": detail,
        },
        status_code=status,
        media_type=PROBLEM_TYPE,
    )


def app_version() -> str:
    """Return the app version: package metadata, else ``$CREWDASH_VERSION``.

    The app image runs crewdash from PYTHONPATH without installing it, so its
    Dockerfile sets ``CREWDASH_VERSION``; "unknown" when neither is available.
    """
    try:
        return metadata.version("crewdash")
    except metadata.PackageNotFoundError:
        return os.environ.get("CREWDASH_VERSION", "").strip() or "unknown"


def _not_found(what: str) -> HTTPException:
    """Return a 404 naming the kind of resource, never its id."""
    return HTTPException(status_code=404, detail=f"No such {what}.")


def _checked_time(value: str | None, name: str) -> str | None:
    """Validate a date-time query parameter; raise 400 when it does not parse."""
    if value is None:
        return None
    try:
        parse_query_time(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {name}.") from exc
    return value


def _checked_window(
    since: str | None, until: str | None
) -> tuple[str | None, str | None]:
    """Validate a since/until pair; raise 400 when since is after until."""
    since = _checked_time(since, "since")
    until = _checked_time(until, "until")
    if since and until and parse_query_time(since) > parse_query_time(until):
        raise HTTPException(status_code=400, detail="since is after until.")
    return since, until


def _mermaid(source: str, filename: str) -> PlainTextResponse:
    """Return Mermaid source as a text attachment (the filename is built from ids)."""
    return PlainTextResponse(
        source,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _install_errors(app: FastAPI) -> None:
    """Map every error to an RFC 9457 problem document."""

    async def on_validation(_: Request, exc: Exception) -> JSONResponse:
        names = []
        if isinstance(exc, RequestValidationError):
            for error in exc.errors():
                location = [str(part) for part in error.get("loc", ())]
                names.append(".".join(location))
        detail = "Invalid parameter: " + ", ".join(sorted(set(names))) if names else ""
        return problem(400, detail or "Invalid request.")

    async def on_http(_: Request, exc: Exception) -> JSONResponse:
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        detail = exc.detail if isinstance(exc, HTTPException) else ""
        return problem(status, str(detail) or TITLES.get(status, "Error"))

    async def on_store(_: Request, exc: Exception) -> JSONResponse:
        LOG.warning("store unavailable: %s", type(exc).__name__)
        return problem(503, "The store is unavailable; try again shortly.")

    async def on_error(_: Request, exc: Exception) -> JSONResponse:
        LOG.exception("unhandled error", exc_info=exc)
        return problem(500, "Unexpected server error.")

    app.add_exception_handler(RequestValidationError, on_validation)
    app.add_exception_handler(HTTPException, on_http)
    app.add_exception_handler(StoreUnavailable, on_store)
    app.add_exception_handler(Exception, on_error)


# pylint: disable-next=too-many-arguments,too-many-locals,too-many-statements
def create_app(
    queries: Queries,
    graphs: Graphs,
    *,
    allowed_hosts: Iterable[str],
    port: int,
    version: str | None = None,
    clock: Callable[[], datetime] = utcnow,
    stream_poll_seconds: float = 1.0,
    stream_max_polls: int | None = None,
) -> Any:
    """Build the API application.

    ``allowed_hosts`` and ``port`` drive the Host allowlist (Settings
    ``allowed_hosts`` and ``ports.api``). ``stream_max_polls`` ends the event
    stream after that many store polls; production leaves it None (endless).
    """
    api = FastAPI(
        title="crew-dash machine API",
        version=version or app_version(),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    _install_errors(api)
    served_version = version or app_version()

    @api.get("/v1/health")
    def get_health() -> dict[str, str]:
        return {
            "status": "ok",
            "version": served_version,
            "time": iso_required(clock()),
        }

    @api.get("/v1/overview")
    def get_overview() -> Any:
        return queries.overview()

    @api.get("/v1/stats")
    def get_stats(since: str | None = None, until: str | None = None) -> Any:
        since, until = _checked_window(since, until)
        return queries.stats(since=since, until=until)

    @api.get("/v1/workflows")
    def list_workflows() -> Any:
        return queries.workflows()

    @api.get("/v1/workflows/{workflow_key}")
    def get_workflow(workflow_key: Annotated[str, Path(pattern=RUN_KEY)]) -> Any:
        found = queries.workflow(workflow_key)
        if found is None:
            raise _not_found("workflow")
        return found

    @api.get("/v1/runs")
    def list_runs(  # pylint: disable=too-many-arguments
        *,
        project: Annotated[str | None, Query(max_length=512)] = None,
        workflow: Annotated[str | None, Query(max_length=512)] = None,
        status: (
            Literal["running", "complete", "blocked", "failed", "abandoned"] | None
        ) = None,
        since: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Any:
        return queries.runs(
            project=project,
            workflow=workflow,
            status=status,
            since=_checked_time(since, "since"),
            limit=limit,
            offset=offset,
        )

    def require_run(run_key: str) -> Any:
        found = queries.run(run_key)
        if found is None:
            raise _not_found("run")
        return found

    def require_session(session_id: str) -> Any:
        found = queries.session(session_id)
        if found is None:
            raise _not_found("session")
        return found

    @api.get("/v1/runs/{run_key}")
    def get_run(run_key: Annotated[str, Path(pattern=RUN_KEY)]) -> Any:
        return require_run(run_key)

    @api.get("/v1/runs/{run_key}/run.json")
    def get_run_document(run_key: Annotated[str, Path(pattern=RUN_KEY)]) -> Any:
        document = queries.run_document(run_key)
        if document is None:
            raise _not_found("run")
        return document

    @api.get("/v1/runs/{run_key}/events")
    def list_run_events(
        run_key: Annotated[str, Path(pattern=RUN_KEY)],
        after: Annotated[int | None, Query(ge=0)] = None,
        limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    ) -> Any:
        require_run(run_key)
        return queries.run_events(run_key, after=after, limit=limit)

    @api.get("/v1/runs/{run_key}/steps")
    def list_run_steps(run_key: Annotated[str, Path(pattern=RUN_KEY)]) -> Any:
        require_run(run_key)
        return queries.steps(run_key)

    @api.get("/v1/runs/{run_key}/steps/{step_id}/timeline")
    def get_step_timeline(
        run_key: Annotated[str, Path(pattern=RUN_KEY)],
        step_id: Annotated[str, Path(pattern=STEP_ID)],
    ) -> Any:
        found = queries.step_timeline(run_key, step_id)
        if found is None:
            raise _not_found("step")
        return found

    @api.get("/v1/runs/{run_key}/efficiency")
    def get_run_efficiency(run_key: Annotated[str, Path(pattern=RUN_KEY)]) -> Any:
        found = queries.efficiency(run_key)
        if found is None:
            raise _not_found("run")
        return found

    @api.get("/v1/runs/{run_key}/sessions")
    def list_run_sessions(run_key: Annotated[str, Path(pattern=RUN_KEY)]) -> Any:
        require_run(run_key)
        return queries.run_sessions(run_key)

    def run_graph(run_key: str, kind: str) -> Any:
        run = require_run(run_key)
        steps = queries.steps(run_key)
        if kind == "declared":
            return graphs.declared_graph(run, steps)
        return graphs.observed_graph(run, steps)

    @api.get("/v1/runs/{run_key}/graphs/{kind}.json")
    def get_run_graph(
        run_key: Annotated[str, Path(pattern=RUN_KEY)],
        kind: Literal["declared", "observed"],
    ) -> Any:
        return run_graph(run_key, kind)

    @api.get("/v1/runs/{run_key}/graphs/{kind}.mmd")
    def get_run_graph_mermaid(
        run_key: Annotated[str, Path(pattern=RUN_KEY)],
        kind: Literal["declared", "observed"],
    ) -> PlainTextResponse:
        source = graphs.render_mermaid(run_graph(run_key, kind))
        return _mermaid(source, f"{kind}-{run_key}.mmd")

    @api.get("/v1/sessions")
    def list_sessions(  # pylint: disable=too-many-arguments
        *,
        state: Literal["active", "idle", "ended"] | None = None,
        run_key: Annotated[str | None, Query(pattern=RUN_KEY)] = None,
        attributed: bool | None = None,
        since: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Any:
        return queries.sessions(
            state=state,
            run_key=run_key,
            attributed=attributed,
            since=_checked_time(since, "since"),
            limit=limit,
            offset=offset,
        )

    @api.get("/v1/sessions/{session_id}")
    def get_session(session_id: Annotated[str, Path(pattern=SESSION_ID)]) -> Any:
        return require_session(session_id)

    @api.get("/v1/sessions/{session_id}/agents")
    def list_session_agents(
        session_id: Annotated[str, Path(pattern=SESSION_ID)],
    ) -> Any:
        require_session(session_id)
        return queries.agent_links(session_id)

    @api.get("/v1/sessions/{session_id}/tools")
    def list_session_tools(
        session_id: Annotated[str, Path(pattern=SESSION_ID)],
        agent_id: Annotated[str | None, Query(max_length=256)] = None,
    ) -> Any:
        require_session(session_id)
        return queries.tool_calls(session_id, agent_id=agent_id)

    def session_graph(session_id: str) -> Any:
        session = require_session(session_id)
        links = queries.agent_links(session_id)
        tools = queries.tool_calls(session_id)
        return graphs.session_tree(session, links, tools)

    @api.get("/v1/sessions/{session_id}/graphs/tree.json")
    def get_session_tree(session_id: Annotated[str, Path(pattern=SESSION_ID)]) -> Any:
        return session_graph(session_id)

    @api.get("/v1/sessions/{session_id}/graphs/tree.mmd")
    def get_session_tree_mermaid(
        session_id: Annotated[str, Path(pattern=SESSION_ID)],
    ) -> PlainTextResponse:
        source = graphs.render_mermaid(session_graph(session_id))
        return _mermaid(source, f"tree-{session_id}.mmd")

    @api.get("/v1/detections")
    def list_detections(  # pylint: disable=too-many-arguments
        *,
        severity: Literal["info", "low", "medium", "high"] | None = None,
        status: Annotated[str | None, Query(max_length=64)] = None,
        analytic_uid: Annotated[str | None, Query(pattern=ANALYTIC_UID)] = None,
        acknowledged: bool | None = None,
        run_key: Annotated[str | None, Query(pattern=RUN_KEY)] = None,
        session_id: Annotated[str | None, Query(max_length=128)] = None,
        since: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Any:
        return queries.detections(
            severity=severity,
            status=status,
            analytic_uid=analytic_uid,
            acknowledged=acknowledged,
            run_key=run_key,
            session_id=session_id,
            since=_checked_time(since, "since"),
            limit=limit,
            offset=offset,
        )

    @api.get("/v1/detections/summary")
    def summarize_detections(  # pylint: disable=too-many-arguments
        *,
        status: Annotated[str | None, Query(max_length=64)] = None,
        analytic_uid: Annotated[str | None, Query(pattern=ANALYTIC_UID)] = None,
        acknowledged: bool | None = None,
        run_key: Annotated[str | None, Query(pattern=RUN_KEY)] = None,
        session_id: Annotated[str | None, Query(max_length=128)] = None,
        since: str | None = None,
    ) -> Any:
        return queries.detection_summary(
            status=status,
            analytic_uid=analytic_uid,
            acknowledged=acknowledged,
            run_key=run_key,
            session_id=session_id,
            since=_checked_time(since, "since"),
        )

    @api.get("/v1/detections/{finding_uid}")
    def get_detection(finding_uid: Annotated[str, Path(pattern=FINDING_UID)]) -> Any:
        found = queries.detection(finding_uid)
        if found is None:
            raise _not_found("detection")
        return found

    @api.post("/v1/detections/{finding_uid}/ack")
    def acknowledge_detection(
        finding_uid: Annotated[str, Path(pattern=FINDING_UID)],
        x_requested_by: Annotated[str | None, Header(alias="X-Requested-By")] = None,
        body: Annotated[AckBody | None, Body()] = None,
    ) -> Any:
        if x_requested_by != "crewdash":
            raise HTTPException(
                status_code=403,
                detail="The X-Requested-By: crewdash header is required.",
            )
        writer: Any = queries
        found = writer.acknowledge_detection(
            finding_uid,
            acknowledged_by=(body.acknowledged_by if body else "operator"),
        )
        if found is None:
            raise _not_found("detection")
        return found

    @api.get("/v1/catalog")
    def list_catalog() -> Any:
        return queries.catalog()

    @api.get("/v1/health/pipeline")
    def get_pipeline_health() -> Any:
        return queries.pipeline_health()

    @api.get("/v1/health/graphs/services.json")
    def get_services_graph() -> Any:
        return graphs.services_graph(queries.pipeline_health())

    @api.get("/v1/health/graphs/services.mmd")
    def get_services_graph_mermaid() -> PlainTextResponse:
        graph = graphs.services_graph(queries.pipeline_health())
        return _mermaid(graphs.render_mermaid(graph), "services.mmd")

    @api.get("/v1/stream", response_class=EventSourceResponse)
    async def stream_events(
        request: Request,
        last_event_id_header: Annotated[
            str | None, Header(alias="Last-Event-ID", pattern=CURSOR)
        ] = None,
        last_event_id: Annotated[str | None, Query(pattern=CURSOR)] = None,
        types: Annotated[str | None, Query(pattern=STREAM_TYPES)] = None,
    ) -> AsyncIterator[ServerSentEvent]:
        cursor = last_event_id_header or last_event_id
        wanted: tuple[StreamType, ...] | None = None
        if types:
            wanted = cast("tuple[StreamType, ...]", tuple(types.split(",")))
        polls = 0
        while True:
            fetch = functools.partial(
                queries.stream_events, after=cursor, types=wanted, limit=STREAM_BATCH
            )
            try:
                events = await run_in_threadpool(fetch)
            except StoreUnavailable:
                events = []
                yield ServerSentEvent(comment="store unavailable; retrying")
            for event in events:
                cursor = event["id"]
                yield ServerSentEvent(data=event, event=event["type"], id=event["id"])
            polls += 1
            if stream_max_polls is not None and polls >= stream_max_polls:
                return
            if await request.is_disconnected():
                return
            if len(events) < STREAM_BATCH:
                await asyncio.sleep(stream_poll_seconds)

    return GuardMiddleware(api, allowed_hosts, port)
