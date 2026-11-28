from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field

Amount = Annotated[float, Field(gt=0, le=100000)]


class FoodRequest(BaseModel):
    name: str = Field(min_length=1)
    unit: str = ""
    amounts: list[Amount] = Field(min_length=1, max_length=5)


class FoodResponse(BaseModel):
    id: int
    name: str
    unit: str
    amounts: list[float]


class FeedingCreate(BaseModel):
    food_id: int
    amount: Amount
    # Omitted = now. Given = backdated entry from the web page.
    fed_at: datetime | None = None


class FeedingResponse(BaseModel):
    id: int
    food: str
    amount: float
    unit: str
    fed_at: datetime  # UTC, with offset
    seconds_ago: int


class FoodTotal(BaseModel):
    food: str
    unit: str
    amount: float
    count: int


class StatusResponse(BaseModel):
    foods: list[FoodResponse]
    last: FeedingResponse | None
    today: list[FoodTotal]
