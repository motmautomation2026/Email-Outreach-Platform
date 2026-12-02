from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints


class ProfileOut(BaseModel):
    id: UUID
    display_name: str | None
    email: str | None


class ProfileUpdateIn(BaseModel):
    # extra="forbid": the client never names whose profile it is changing.
    model_config = ConfigDict(extra="forbid")

    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
