from fastapi import APIRouter, FastAPI
from pydantic import BaseModel


class HealthResponse(BaseModel):
    service: str
    status: str


api = APIRouter(prefix="/api")


@api.get("/health", summary="Check API health")
async def health() -> HealthResponse:
    return HealthResponse(service="resolve-ai", status="ok")


app = FastAPI(title="ResolveAI API")
app.include_router(api)
