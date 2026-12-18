from contextlib import asynccontextmanager
from hmac import compare_digest

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from kubernetes.config.config_exception import ConfigException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from app.api import cluster, metrics, ai, health, actions, audit, incidents
from app.core.config import settings
from app.core.database import init_db
from app.core.monitor import start_monitor, stop_monitor


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize database tables on startup
    await init_db()
    start_monitor()
    yield
    stop_monitor()


app = FastAPI(
    title=settings.app_name,
    description="AI-powered Kubernetes operations platform",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "backend"])


@app.exception_handler(ConfigException)
@app.exception_handler(Urllib3HTTPError)
async def cluster_unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "Kubernetes cluster is not configured or unreachable"})


def require_api_token(
    credentials: HTTPAuthorizationCredentials | None = Security(HTTPBearer(auto_error=False)),
) -> None:
    expected = settings.k8pilot_api_token.get_secret_value()
    if expected and (
        credentials is None or not compare_digest(credentials.credentials.encode(), expected.encode())
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API token",
            headers={"WWW-Authenticate": "Bearer"},
        )


api = APIRouter(prefix="/api", dependencies=[Depends(require_api_token)])
api.include_router(cluster.router)
api.include_router(metrics.router)
api.include_router(ai.router)
api.include_router(actions.router)
api.include_router(audit.router)
api.include_router(incidents.router)

app.include_router(health.router)
app.include_router(api)


@app.get("/")
def root():
    return {"app": settings.app_name, "version": "0.1.0"}
