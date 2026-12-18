from fastapi import FastAPI, Request

from app.api.routes import router
from app.core.config import Settings
from app.core.errors import register_exception_handlers
from app.core.rbac import ApiAccess

app = FastAPI(title="AdOps", docs_url=None, redoc_url=None, openapi_url=None)
app.state.settings = Settings()
register_exception_handlers(app)
app.add_middleware(ApiAccess)
app.include_router(router)


@app.get("/health")
async def health(request: Request) -> dict[str, str | None]:
    return {"status": "ok", "trace_id": request.state.trace_id, "policy_version": None}
