"""The input of every assistant tool, checked by Pydantic before the tool runs.

The tool definitions take their input_schema from these models. Bounds that
belong to a single call are checked here; the bounds of proposal lines
(counts, quantities, lengths) are checked line by line by the proposal tools,
so that one bad line does not throw away the good ones.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


class NoArgs(BaseModel):
    pass


class DescribeSchemaArgs(BaseModel):
    views: list[str] = Field(default=[], max_length=6)


class SelectArgs(BaseModel):
    sql: str
    purpose: str


class NeedsArgs(BaseModel):
    start: date
    end: date
    include_proposed: bool = False


class ConsumptionArgs(BaseModel):
    days: int = Field(default=42, ge=1, le=180)
    product: str | None = None


class CatFoodArgs(BaseModel):
    days: int = Field(default=14, ge=1, le=60)


class HistoryArgs(BaseModel):
    count: int = Field(default=4, ge=1, le=12)


class SearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=80)
    limit: int = Field(default=8, ge=1, le=20)


class CartLineIn(BaseModel):
    picnic_id: str
    count: int
    reason: str


class ProposeCartArgs(BaseModel):
    title: str
    lines: list[CartLineIn]


class PlanEntryIn(BaseModel):
    day: date
    slot: Literal["frueh", "mittag", "abend"]
    title: str
    dish_id: int | None = None
    servings: int | None = None
    person_ids: list[int] | None = Field(
        default=None, description="Wer mitisst: weglassen = alle, leere Liste = niemand."
    )
    note: str = ""


class ProposePlanArgs(BaseModel):
    summary: str
    entries: list[PlanEntryIn]


class StockChangeIn(BaseModel):
    barcode: str
    new_quantity: int
    reason: str


class ProposeStockArgs(BaseModel):
    summary: str
    changes: list[StockChangeIn]


class ProposeRuleArgs(BaseModel):
    min_quantity: int
    target_quantity: int
    reason: str
    barcode: str | None = None
    picnic_id: str | None = None
