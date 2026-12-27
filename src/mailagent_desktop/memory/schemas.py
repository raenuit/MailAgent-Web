from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


Category = Literal["profile", "preference", "goal", "instruction"]


class MemoryDraft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True,
                              frozen=True, hide_input_in_errors=True)

    title: str = Field(min_length=1, max_length=100)
    category: Category
    content: str = Field(min_length=1, max_length=16384)


class MemoryRecord(MemoryDraft):
    id: int
    source: Literal["manual", "ai"]
    revision: int
    created_at: datetime
    updated_at: datetime


class MemorySwitch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    enabled: bool
    revision: int = Field(ge=1)


class MemoryChange(MemorySwitch):
    confirmed_base_url: str | None = Field(default=None, min_length=1, max_length=512)


class MemoryOverview(BaseModel):
    base_url: str | None
    settings: MemorySwitch
    items: list[MemoryRecord]
    archived: list[MemoryRecord]
    used_bytes: int
    limit_bytes: int
