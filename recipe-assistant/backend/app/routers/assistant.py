from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.inventory import InventoryItem
from app.models.person import Person
from app.schemas.recipe import (
    RecipeImageRequest,
    RecipeImageResponse,
    RecipeListResponse,
    RecipeRequest,
)
from app.services.ai_images import generate_recipe_image
from app.services.ai_recipes import get_recipe_suggestions

router = APIRouter()


# No GET: each call costs a request to Claude, and any web page can set off a GET
# (see app/same_origin.py).
@router.post("/recipes", response_model=RecipeListResponse)
async def recipe_suggestions(req: RecipeRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(InventoryItem.name).where(InventoryItem.quantity > 0)
    )
    ingredients = [row[0] for row in result.all()]

    if not ingredients:
        raise HTTPException(status_code=400, detail="Keine Lebensmittel im Inventar gefunden.")

    # Load preferences for selected persons
    preferences: list[str] = []
    if req.person_ids:
        persons_result = await db.execute(select(Person).where(Person.id.in_(req.person_ids)))
        for person in persons_result.scalars().all():
            if person.preferences.strip():
                preferences.append(f"{person.name}: {person.preferences}")

    recipes = await get_recipe_suggestions(ingredients, preferences)
    return RecipeListResponse(recipes=recipes)


@router.post("/recipe-image", response_model=RecipeImageResponse)
async def recipe_image(req: RecipeImageRequest):
    if not req.generate_image:
        return RecipeImageResponse(image_url=None)

    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Kein Rezeptname angegeben.")

    url = await generate_recipe_image(req.name)
    return RecipeImageResponse(image_url=url)
