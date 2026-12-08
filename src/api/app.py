import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field

from src.adapters.memory import InMemoryJobApplicationRepository
from src.domain.model import (
    BusinessInvariantError,
    CompatibilityScore,
    InvalidCompatibilityScoreError,
    InvalidStateTransitionError,
    JobApplication,
)



class CreateApplicationPayload(BaseModel):
    application_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    vacancy_id: str = Field(min_length=1)
    score: int = Field(ge=0, le=100)


    threshold: int = Field(default=50, ge=0, le=100)



class TransitionPayload(BaseModel):
    action: str = Field(min_length=1)


    cover_letter: str | None = None



def _build_application(payload: CreateApplicationPayload) -> JobApplication:
    score_obj = CompatibilityScore(payload.score)
    try:
        return JobApplication(
            application_id=payload.application_id,
            candidate_id=payload.candidate_id,
            vacancy_id=payload.vacancy_id,
            score=score_obj,
            min_threshold=payload.threshold,
        )
    except TypeError:
        return JobApplication(
            application_id=payload.application_id,
            candidate_id=payload.candidate_id,
            vacancy_id=payload.vacancy_id,
            score=score_obj,


        )



def _get_stored_application(repo: Any, application_id: str) -> JobApplication | None:
    if hasattr(repo, "get_by_id"):
        return repo.get_by_id(application_id)
    if hasattr(repo, "get"):
        return repo.get(application_id)


    raise AttributeError("Repository must implement 'get_by_id' or 'get'")



def _save_application(repo: Any, application: JobApplication) -> None:
    if hasattr(repo, "save"):
        repo.save(application)
    elif hasattr(repo, "add"):
        repo.add(application)
    else:


        raise AttributeError("Repository must implement 'save' or 'add'")



def _serialize_application(item: JobApplication) -> dict[str, Any]:
    raw_status = getattr(item, "status", None)
    status_val = raw_status.value if hasattr(raw_status, "value") else str(raw_status)
    raw_score = getattr(item, "score", 0)
    if hasattr(raw_score, "value"):
        score_val = int(raw_score.value)
    elif hasattr(raw_score, "score"):
        score_val = int(raw_score.score)
    else:
        score_val = int(raw_score)
    return {
        "application_id": item.application_id,
        "candidate_id": item.candidate_id,
        "vacancy_id": getattr(item, "vacancy_id", ""),
        "score": score_val,
        "status": status_val,
        "cover_letter": getattr(item, "cover_letter", None),


    }

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "path"],
)
BOT_UP = Gauge("bot_up", "Whether the Telegram bot loop is active")
BOT_MESSAGES_TOTAL = Counter(
    "bot_messages_handled_total",
    "Total Telegram messages handled",
    ["command_or_type"],
)



def create_app(repo: Any | None = None) -> FastAPI:
    app = FastAPI(title="AI Career Agent Bot — JobApplication API", version="0.1.0")
    repository = repo if repo is not None else InMemoryJobApplicationRepository()
    @app.post("/applications", status_code=201)

    def create_application(payload: CreateApplicationPayload) -> dict[str, Any]:
        try:
            application = _build_application(payload)
        except (InvalidCompatibilityScoreError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_application(repository, application)
        return _serialize_application(application)
    @app.get("/applications/{application_id}", status_code=200)

    def get_application(application_id: str) -> dict[str, Any]:
        item = _get_stored_application(repository, application_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Application not found")
        return _serialize_application(item)
    @app.post("/applications/{application_id}/transitions", status_code=200)

    def transition_application(application_id: str, payload: TransitionPayload) -> dict[str, Any]:
        item = _get_stored_application(repository, application_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Application not found")
        try:
            if payload.action == "prepare":
                letter = payload.cover_letter or ""
                if hasattr(item, "prepare_submission"):
                    item.prepare_submission(letter)
                elif hasattr(item, "mark_ready_to_send"):
                    item.mark_ready_to_send(letter)
                else:
                    raise HTTPException(status_code=500, detail="Prepare method not found on JobApplication")
            elif payload.action == "submit":
                item.submit()
            else:
                raise HTTPException(status_code=422, detail=f"Unsupported action: {payload.action}")
        except (InvalidStateTransitionError, BusinessInvariantError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        _save_application(repository, item)
        return _serialize_application(item)
    @app.middleware("http")

    async def observability_middleware(request: Request, call_next):
        start = time.perf_counter()
        path = request.url.path
        try:
            response = await call_next(request)
            status = str(response.status_code)
            return response
        except Exception:
            status = "500"
            raise
        finally:
            elapsed = time.perf_counter() - start
            HTTP_REQUESTS_TOTAL.labels(
                method=request.method, path=path, status=status
            ).inc()
            HTTP_REQUEST_DURATION.labels(method=request.method, path=path).observe(elapsed)
    @app.get("/health", status_code=200)

    def healthcheck() -> dict[str, str]:
        return {"status": "ok"}
    @app.get("/metrics")

    def metrics() -> PlainTextResponse:
        return PlainTextResponse(
            content=generate_latest().decode("utf-8"),
            media_type=CONTENT_TYPE_LATEST,
        )


    return app

app = create_app()