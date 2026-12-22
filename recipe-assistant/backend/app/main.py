import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.database import Base, async_session, engine
from app.routers import (
    assistant,
    cats,
    dashboard,
    groomer,
    inventory,
    persons,
    picnic,
    planner,
    storage,
    tracked_products,
)
from app.same_origin import SameOriginOnly
from app.services.ass3_link import ensure_log_output, start_ass3_link
from app.services.assistant.cart_fill import end_interrupted_fills, stop_fills
from app.services.cart_claim import CartConflict
from app.services.groomer.runner import cancel_runs, groom_forever
from app.services.image_backfill import get_image_backfill
from app.services.picnic.client import PicnicAPIError, PicnicReauthRequired
from app.services.restock_queue import get_api_queue
from app.services.restock_schedule import reconcile_forever


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_log_output()
    # In dev mode with SQLite: auto-create tables
    if "sqlite" in get_settings().database_url:
        from app.models import (  # noqa: F401
            InventoryItem,
            StorageLocation,
            ChatMessage,
            InventoryLog,
            Person,
            PicnicProduct,
            PicnicDeliveryImport,
            PicnicEanLink,
            TrackedProduct,
            CatFood,
            CatFeeding,
            Dish,
            DishIngredient,
            MealPlanEntry,
            GroomLog,
            AssistantThread,
            AssistantTurn,
            AssistantMessage,
            AssistantProposal,
            PicnicDelivery,
            PicnicDeliveryLine,
            LinkOperation,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    carts_task = asyncio.create_task(end_interrupted_fills(async_session))
    settings = get_settings()
    restock_task = None
    if settings.picnic_email and settings.picnic_password:
        restock_task = asyncio.create_task(reconcile_forever())
    ass3_task = start_ass3_link(settings)  # None unless ass3_url and ass3_token are set
    groom_task = None
    if settings.groomer_enabled:
        groom_task = asyncio.create_task(groom_forever())
    yield
    for task in (carts_task, restock_task, ass3_task, groom_task):
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    await cancel_runs()  # runs started by hand ("Jetzt pflegen")
    await get_image_backfill().aclose()
    await get_api_queue().aclose()
    await stop_fills()


app = FastAPI(title="Recipe Assistant API", version="2.0.0", lifespan=lifespan)
app.add_middleware(SameOriginOnly)


@app.exception_handler(PicnicAPIError)
async def picnic_api_error(_: Request, exc: PicnicAPIError) -> JSONResponse:
    # Surfaced via "error" so the frontend's request() shows the text as-is.
    return JSONResponse(
        status_code=502,
        content={"detail": {"error": f"Picnic hat die Anfrage abgelehnt: {exc.message or exc.code}"}},
    )


@app.exception_handler(PicnicReauthRequired)
async def picnic_reauth_required(_: Request, __: PicnicReauthRequired) -> JSONResponse:
    # What the routers that catch it say, for those that don't (cart, slots, search ...).
    return JSONResponse(status_code=503, content={"detail": {"error": "picnic_reauth_required"}})


@app.exception_handler(CartConflict)
async def cart_conflict(_: Request, exc: CartConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": {"error": str(exc)}})


app.include_router(inventory.router, prefix="/api/inventory", tags=["inventory"])
app.include_router(storage.router, prefix="/api/storage-locations", tags=["storage"])
app.include_router(assistant.router, prefix="/api/assistant", tags=["assistant"])
app.include_router(persons.router, prefix="/api/persons", tags=["persons"])
app.include_router(picnic.router, prefix="/api/picnic", tags=["picnic"])
app.include_router(
    tracked_products.router,
    prefix="/api/tracked-products",
    tags=["tracked-products"],
)
app.include_router(dashboard.router, prefix="/api/dashboard", tags=["dashboard"])
app.include_router(cats.router, prefix="/api/cats", tags=["cats"])
app.include_router(planner.router, prefix="/api/planner", tags=["planner"])
app.include_router(groomer.router, prefix="/api/groomer", tags=["groomer"])

# Serve frontend static files in production
FRONTEND_DIR = Path(__file__).parent.parent.parent / "frontend" / "build"
if FRONTEND_DIR.exists():

    @app.get("/{full_path:path}")
    async def spa_fallback(request: Request, full_path: str):
        """Serve index.html for all non-API routes (SPA routing)."""
        file_path = (FRONTEND_DIR / full_path).resolve()
        if file_path.is_relative_to(FRONTEND_DIR) and file_path.is_file():
            return FileResponse(file_path)
        return FileResponse(FRONTEND_DIR / "index.html")
