"""Closed, read-only intent schema returned by the LLM interpreter."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

IntentName = Literal[
    "help",
    "chart",
    "search",
    "song_info",
    "top_voters",
    "playlists",
    "playlist_info",
    "unsupported",
]
ChartTab = Literal["trending", "new", "top"]
SongTarget = Literal["query", "reply"]


class CommandIntent(BaseModel):
    """Only these read-only intents exist; there is no mutation intent."""

    model_config = ConfigDict(extra="ignore")

    intent: IntentName
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    tab: Optional[ChartTab] = None
    limit: Optional[int] = Field(default=None, ge=1, le=10)
    query: Optional[str] = Field(default=None, max_length=160)
    target: Optional[SongTarget] = None
    owner: Optional[str] = Field(default=None, max_length=120)
    mine: bool = False

    @field_validator("query", "owner", mode="before")
    @classmethod
    def _clean_text(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        cleaned = " ".join(value.split()).strip()
        return cleaned or None

    @model_validator(mode="after")
    def _required_fields(self) -> "CommandIntent":
        if self.intent == "chart" and self.tab is None:
            self.tab = "trending"
        if self.intent in {"search", "playlist_info"} and not self.query:
            raise ValueError(f"{self.intent} requires a query")
        if self.intent == "song_info":
            if self.target is None:
                if self.query:
                    self.target = "query"
                else:
                    raise ValueError(
                        "song_info requires target='reply' or target='query' with query"
                    )
            if self.target == "query" and not self.query:
                raise ValueError("song_info target='query' requires a query")
        return self