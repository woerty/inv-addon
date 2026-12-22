import asyncio
import re
from contextlib import asynccontextmanager, suppress
from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from app.config import get_settings
from app.database import Base, async_session, engine
from app.routers import (
    assistant,
    assistant_threads,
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
from app.services.assistant.hub import hub
from app.services.assistant.loop import end_interrupted_turns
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
    turns_task = asyncio.create_task(end_interrupted_turns(async_session))
    settings = get_settings()
    restock_task = None
    if settings.picnic_email and settings.picnic_password:
        restock_task = asyncio.create_task(reconcile_forever())
    ass3_task = start_ass3_link(settings)  # None unless ass3_url and ass3_token are set
    groom_task = None
    if settings.groomer_enabled:
        groom_task = asyncio.create_task(groom_forever())
    yield
    # First what starts something by itself. Then what still has to write how it ended,
    # for whoever looks after the restart: supervisord kills what takes longer than 10 s.
    # What the rest loses is made up for, by the next run or the next press of a button.
    for task in (carts_task, turns_task, restock_task, ass3_task, groom_task):
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    await hub.close()
    await stop_fills()
    await cancel_runs()  # runs started by hand ("Jetzt pflegen")
    await get_api_queue().aclose()
    await get_image_backfill().aclose()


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
app.include_router(assistant_threads.router, prefix="/api/assistant", tags=["assistant"])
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

# --- The built frontend ---

#: Looked up per request, so tests can point it elsewhere.
FRONTEND_DIR = Path(__file__).parent.parent.parent / "frontend" / "build"

_INGRESS_PATH = re.compile(r"/[A-Za-z0-9_\-/]*")


def render_index(request: Request) -> str:
    """index.html with the app's base path as its <base href>.

    The page is the same for every route, and its relative asset paths, the
    router and the API client all start from document.baseURI. Without the
    element that is the address of the route, so reloading a sub-page would
    look for everything below it. Home Assistant's ingress names the prefix it
    serves the app under in X-Ingress-Path; everywhere else the app is at "/".
    """
    path = request.headers.get("X-Ingress-Path", "")
    # "//name" fits the pattern, but the browser would take it for a host.
    if not _INGRESS_PATH.fullmatch(path) or path.startswith("//"):
        path = "/"
    base = escape(path.rstrip("/") + "/")
    page = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    return page.replace("<head>", f'<head>\n    <base href="{base}">', 1)


@app.get("/{full_path:path}")
async def spa_fallback(request: Request, full_path: str):
    """A file of the built frontend, else index.html (routing is the browser's)."""
    if full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404)  # no such endpoint: not a page either
    root = FRONTEND_DIR.resolve()
    index = root / "index.html"
    file_path = (root / full_path).resolve()
    if file_path != index and file_path.is_relative_to(root) and file_path.is_file():
        return FileResponse(file_path)
    if not index.is_file():
        raise HTTPException(status_code=404)  # no frontend built (dev server, tests)
    # It names the hashed assets of this build, so it must be asked for again.
    return HTMLResponse(render_index(request), headers={"Cache-Control": "no-cache"})
