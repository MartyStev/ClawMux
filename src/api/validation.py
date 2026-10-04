"""Shared request-field types for the control-plane API."""

from typing import Annotated

from pydantic import Field

MAX_TEXT_CHARS = 32_000

ExternalUserId = Annotated[str, Field(min_length=1, max_length=128)]
ProviderName = Annotated[str, Field(min_length=1, max_length=32)]
MessageText = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
SessionKey = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9:_.\-]+$")]
