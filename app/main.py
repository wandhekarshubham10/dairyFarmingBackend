from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.authentication.routes import router as auth_router
from app.config import settings
from app.database.mongo import client, ensure_indexes
from app.files.routes import router as files_router
from app.farms.routes import router as farms_router
from app.notifications.routes import router as notifications_router
from app.reports.routes import router as reports_router
from app.resources.routes import dashboard_router, router as resources_router
from app.users.routes import router as users_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await ensure_indexes()
    except Exception:
        logger.exception("MongoDB initialization failed")
        app.state.database_ready = False
    else:
        app.state.database_ready = True
    yield
    await client.close()


app = FastAPI(title='Dairy Farm Management API', version='1.0.0', lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins,
    allow_origin_regex=(
        r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
        if settings.environment != "production"
        else None
    ),
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)
app.include_router(auth_router, prefix='/api/v1')
app.include_router(farms_router, prefix='/api/v1')
app.include_router(notifications_router, prefix='/api/v1')
app.include_router(users_router, prefix='/api/v1')
app.include_router(resources_router, prefix='/api/v1')
app.include_router(dashboard_router, prefix='/api/v1')
app.include_router(files_router, prefix='/api/v1')
app.include_router(reports_router, prefix='/api/v1')


@app.get('/api/v1/health', status_code=status.HTTP_200_OK)
async def health():
    database_ready = getattr(app.state, 'database_ready', False)
    if not database_ready:
        return JSONResponse(
            content={'status': 'degraded', 'database_ready': False},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return {'status': 'ok', 'database_ready': True}
