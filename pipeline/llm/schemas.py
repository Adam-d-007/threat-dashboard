"""What the model must return for a regional assessment, validated with pydantic
(monitor.ai.tasks checks Claude's answer with AssessmentOut)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DriverOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text_en: str = Field(max_length=400)
    text_sk: str = Field(max_length=400)
    event_ids: list[str] = Field(default_factory=list, max_length=10)


class AssessmentOut(BaseModel):
    """What the LLM returns for one region's assessment."""

    model_config = ConfigDict(extra="ignore")
    level: int = Field(ge=1, le=4)
    position: Literal["low", "mid", "high"]
    confidence: Literal["low", "medium", "high"]
    drivers: list[DriverOut] = Field(default_factory=list, max_length=5)
    what_changed_en: str = Field(max_length=600)
    what_changed_sk: str = Field(max_length=600)
