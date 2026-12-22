from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Slot = Literal["frueh", "mittag", "abend"]

#: Longest stretch one request may cover (plan view, need, assistant).
MAX_RANGE_DAYS = 62


def _stripped(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("darf nicht leer sein")
    return value


# --- Dishes ---


class IngredientIn(BaseModel):
    name: str
    amount: str = ""
    staple: bool = False
    picnic_id: str | None = None
    picnic_name: str | None = None
    packs: float = Field(default=1.0, gt=0, le=50)
    #: Who linked the product, as the dish form got it: "auto", "unsure",
    #: "manual", "none" (no product wanted) or "new"; None = not said.
    link_state: str | None = None

    _name = field_validator("name")(_stripped)

    @field_validator("amount")
    @classmethod
    def _amount(cls, value: str) -> str:
        return value.strip()


class IngredientOut(BaseModel):
    id: int
    name: str
    amount: str
    staple: bool
    picnic_id: str | None
    picnic_name: str | None
    packs: float
    #: "new" (open for the groomer), "auto", "unsure" (groomer, please check),
    #: "manual" (a person) or "none" (no product wanted or found).
    link_state: str

    model_config = {"from_attributes": True}


class DishIn(BaseModel):
    name: str
    description: str = ""
    instructions: str = ""
    servings: int = Field(default=2, ge=1, le=50)
    ingredients: list[IngredientIn] = Field(default_factory=list, max_length=80)

    _name = field_validator("name")(_stripped)


class DishOut(BaseModel):
    id: int
    name: str
    description: str
    instructions: str
    servings: int
    draft: bool
    ingredients: list[IngredientOut]

    model_config = {"from_attributes": True}


# --- Plan ---


class EntryIn(BaseModel):
    day: date
    slot: Slot
    dish_id: int | None = None
    #: Required without a dish; with one it defaults to the dish's name.
    title: str | None = None
    #: None = everybody in the household.
    person_ids: list[int] | None = None
    note: str = ""
    servings: int | None = Field(default=None, ge=1, le=50)

    @model_validator(mode="after")
    def _dish_or_title(self) -> EntryIn:
        if self.dish_id is None and not (self.title or "").strip():
            raise ValueError("Eintrag braucht ein Gericht oder einen Titel")
        return self


class EntryUpdate(BaseModel):
    """Partial update; only the fields sent are changed."""

    day: date | None = None
    slot: Slot | None = None
    #: Place within the target cell; omitted = at the end when the cell changes.
    index: int | None = Field(default=None, ge=0)
    title: str | None = None
    person_ids: list[int] | None = None
    note: str | None = None
    servings: int | None = Field(default=None, ge=1, le=50)


class EntryCopy(BaseModel):
    day: date
    slot: Slot


class EntryOut(BaseModel):
    id: int
    day: date
    slot: Slot
    position: int
    dish_id: int | None
    title: str
    note: str
    servings: int | None
    proposed: bool
    person_ids: list[int]


class ProposalsRequest(BaseModel):
    """Accept or discard proposals: the listed ones, or all in the range."""

    start: date
    end: date
    ids: list[int] | None = None


# --- Shopping need ---


class NeedUse(BaseModel):
    title: str
    day: date
    packs: float


class StockHint(BaseModel):
    name: str
    quantity: int


class NeedItem(BaseModel):
    picnic_id: str
    name: str
    unit_quantity: str | None = None
    image_url: str | None = None
    price_cents: int | None = None
    #: Packs the planned dishes use, fractions summed.
    packs: float
    #: `packs` rounded up to whole packs.
    needed: int
    stock: int
    in_cart: int
    incoming: int
    #: needed - stock - in_cart - incoming, never below 0.
    missing: int
    uses: list[NeedUse]
    #: Stock that sounds like the ingredient but is another product.
    similar_stock: list[StockHint] = []
    #: An ingredient counted here was linked by the groomer, which asks to check it.
    unsure: bool = False
    #: Rows in `stock` that count as this product through a groomer's "counts
    #: as" link (REWE carrots for Picnic carrots).
    equivalent_stock: list[StockHint] = []


class UnlinkedNeed(BaseModel):
    """An ingredient without a Picnic product: it can't be counted or bought."""

    name: str
    ingredient_ids: list[int]
    amounts: list[str]
    uses: list[NeedUse]
    similar_stock: list[StockHint] = []
    #: The groomer will still look for a product: at least one of these
    #: ingredients is `new`. False when all are `none` (nothing found, or a
    #: person removed the product).
    auto_pending: bool = False


class NeedsResponse(BaseModel):
    start: date
    end: date
    items: list[NeedItem]
    unlinked: list[UnlinkedNeed]
    #: Entries counted, and entries skipped because they have no dish.
    entries: int
    entries_without_dish: int
    #: False when cart and open orders could not be read; then both count as 0.
    picnic_live: bool
    picnic_error: str | None = None


class CartLine(BaseModel):
    picnic_id: str
    count: int = Field(ge=1, le=30)


class ToCartRequest(BaseModel):
    items: list[CartLine] = Field(min_length=1, max_length=60)


class ToCartFailure(BaseModel):
    picnic_id: str
    error: str


class ToCartResponse(BaseModel):
    added: list[CartLine]
    failed: list[ToCartFailure]


class IngredientLink(BaseModel):
    #: None removes the link.
    picnic_id: str | None
    picnic_name: str | None = None
    packs: float = Field(default=1.0, gt=0, le=50)
    #: Also link every other unlinked ingredient of the same name.
    same_name: bool = True


class LinkSuggestion(BaseModel):
    picnic_id: str
    name: str
    unit_quantity: str | None = None
    image_url: str | None = None
    price_cents: int | None = None
    #: True when another dish already uses this product for the ingredient.
    used_before: bool = False


# --- Planning assistant ---


class AssistantTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class AssistantRequest(BaseModel):
    start: date
    end: date
    message: str
    #: Earlier wishes and replies of this planning session, oldest first.
    history: list[AssistantTurn] = Field(default_factory=list, max_length=40)

    _message = field_validator("message")(_stripped)


class AssistantResponse(BaseModel):
    reply: str
    added: int
    removed: int
    new_dishes: int
    #: What of the model's answer was not applied, in the household's language.
    skipped: list[str]
