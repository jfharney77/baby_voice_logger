"""Event schema: the Pydantic models and the JSON schema Claude's tool must follow."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

EventType = Literal["feed", "diaper", "sleep_start", "sleep_end", "pump", "med", "note"]


class ExtractedEvent(BaseModel):
    """One event exactly as Claude returns it from the record_event tool (flat fields)."""

    type: EventType
    at: datetime
    confidence: float = Field(ge=0, le=1)
    replaces_id: int | None = None

    method: Literal["breast", "bottle"] | None = None
    side: Literal["L", "R", "both"] | None = None
    oz: float | None = Field(default=None, gt=0, le=40)
    minutes: float | None = Field(default=None, gt=0, le=600)
    wet: bool | None = None
    dirty: bool | None = None
    med_name: str | None = None
    dose_text: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.at.tzinfo is None:
            raise ValueError("'at' must include a UTC offset")
        if self.type == "med" and not self.med_name:
            raise ValueError("a med event needs med_name")
        if self.type == "note" and not self.note:
            raise ValueError("a note event needs note text")
        return self

    def details(self) -> dict:
        """Nested details in the shape SPEC.md stores, keeping only what was said."""
        if self.type == "feed":
            d = {"method": self.method, "side": self.side, "oz": self.oz, "minutes": self.minutes}
        elif self.type == "diaper":
            d = {"wet": self.wet, "dirty": self.dirty}
        elif self.type == "pump":
            d = {"side": self.side, "oz": self.oz, "minutes": self.minutes}
        elif self.type == "med":
            d = {"name": self.med_name, "dose_text": self.dose_text}
        else:
            d = {}
        d["note"] = self.note
        return {k: v for k, v in d.items() if v is not None}


class ExtractedEvents(BaseModel):
    events: list[ExtractedEvent]


RECORD_EVENT_TOOL = {
    "name": "record_event",
    "description": (
        "Record the baby-care events the caregiver just described. Call this exactly once "
        "per utterance with every event in it. Pass an empty list when the utterance "
        "contains nothing to log."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["events"],
        "properties": {
            "events": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "at", "confidence"],
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["feed", "diaper", "sleep_start", "sleep_end", "pump", "med", "note"],
                        },
                        "at": {
                            "type": "string",
                            "description": "When it happened: ISO 8601 with the caregiver's UTC offset, e.g. 2026-11-24T02:10:00-05:00",
                        },
                        "confidence": {
                            "type": "number",
                            "description": "0 to 1: how sure you are this event matches what was said",
                        },
                        "replaces_id": {
                            "type": "integer",
                            "description": "Only for corrections: the id of the recent event this one replaces. Send the full corrected event.",
                        },
                        "method": {"type": "string", "enum": ["breast", "bottle"], "description": "feed only"},
                        "side": {"type": "string", "enum": ["L", "R", "both"], "description": "feed or pump"},
                        "oz": {"type": "number", "description": "feed or pump: ounces"},
                        "minutes": {"type": "number", "description": "feed or pump: duration in minutes"},
                        "wet": {"type": "boolean", "description": "diaper only"},
                        "dirty": {"type": "boolean", "description": "diaper only"},
                        "med_name": {"type": "string", "description": "med only: the name as said"},
                        "dose_text": {"type": "string", "description": "med only: the dose in the caregiver's own words"},
                        "note": {"type": "string", "description": "free text for note events, or an extra remark on any event"},
                    },
                },
            }
        },
    },
}
