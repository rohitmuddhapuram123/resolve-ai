import os

from fastapi import APIRouter, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.database import DatabaseUnavailable
from backend.read_api import ReadError, database_error, identity_router, read_error, router, validation_error


class HealthResponse(BaseModel):
    service: str
    status: str


api = APIRouter(prefix="/api")


@api.get("/health", summary="Check API health")
async def health() -> HealthResponse:
    return HealthResponse(service="resolve-ai", status="ok")


def create_app() -> FastAPI:
    app = FastAPI(title="ResolveAI API")
    origins = [
        "https://resolve-ai-seven-black.vercel.app",
        "https://resolve-9kppz74np-sarvanisreegandham-9907.vercel.app",
    ]
    if os.environ.get("RESOLVEAI_ENABLE_LOCAL_FRONTEND") == "true":
        origins.extend(("http://localhost:5173", "http://127.0.0.1:5173"))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET"],
        allow_headers=["Authorization", "Accept"],
    )
    app.include_router(api)
    app.include_router(router, prefix="/api")
    app.include_router(identity_router, prefix="/api")
    app.add_exception_handler(ReadError, read_error)
    app.add_exception_handler(DatabaseUnavailable, database_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    return app


app = create_app()
