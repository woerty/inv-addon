from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field


class StorageLocationCreate(BaseModel):
    location_name: str


class StorageLocationResponse(BaseModel):
    id: int
    name: str

    model_config = {"from_attributes": True}


class InventoryItemResponse(BaseModel):
    id: int
    barcode: str
    name: str
    quantity: int
    category: str
    storage_location: StorageLocationResponse | None = None
    expiration_date: date | None = None
    image_url: str | None = None
    is_pinned: bool = False
    include_in_sheet: bool = False
    added_date: datetime
    updated_date: datetime

    model_config = {"from_attributes": True}


class BarcodeAddRequest(BaseModel):
    barcode: str
    storage_location: str | None = None
    expiration_date: date | None = None


class BarcodeRemoveRequest(BaseModel):
    barcode: str


class InventoryUpdateRequest(BaseModel):
    """Only what is sent changes. expiration_date: null takes the date away."""

    name: str | None = None
    category: str | None = None
    quantity: int | None = Field(default=None, ge=0)
    # The amount on the screen when the new one was chosen: if the stock is
    # another by now, nothing is changed (409 quantity_changed).
    seen_quantity: int | None = None
    storage_location: str | None = None
    expiration_date: date | None = None
    include_in_sheet: bool | None = None


class ScanOutRequest(BaseModel):
    barcode: str


class ScanInRequest(BaseModel):
    barcode: str
    storage_location_id: int | None = None


class CustomProductCreate(BaseModel):
    name: str
    category: str | None = None
    storage_location: str | None = None
    quantity: int = 0
