from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, computed_field


class EmailSummary(BaseModel):
    id: int
    email_account_id: int
    account_email: str
    sender: str | None
    subject: str | None
    received_at: datetime
    attachment_count: int = 0
    snippet: str | None = None
    ref: str | None = Field(default=None, exclude=True)


class EmailDetail(EmailSummary):
    recipients: list[str]
    body_text: str | None
    body_error: Literal["too_large", "missing", "parse_error"] | None

    @computed_field
    @property
    def body_status(self) -> Literal["ready", "empty", "pending", "failed"]:
        if self.body_text is not None:
            return "ready" if self.body_text else "empty"
        return "failed" if self.body_error else "pending"


class SearchCoverage(BaseModel):
    account_id: int
    email: str
    status: str
    checked: int
    missing: int


class EmailPage(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[EmailSummary]
    coverage: list[SearchCoverage] | None = None
    search_id: str | None = None
