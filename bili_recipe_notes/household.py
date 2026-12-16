from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .data_paths import state_dir
from .storage import atomic_write_json, file_lock, read_json


class Member(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=40)
    likes: str = Field(default='', max_length=300)
    dislikes: str = Field(default='', max_length=300)
    avoid: str = Field(default='', max_length=300)
    attending: bool = True


DishId = Annotated[str, Field(min_length=1, max_length=128)]
Day = Annotated[list[DishId], Field(max_length=12)]


class Household(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: int = Field(ge=0)
    people: int = Field(default=2, ge=1, le=24)
    tastes: str = Field(default='', max_length=300)
    avoid: str = Field(default='', max_length=300)
    pantry: str = Field(default='', max_length=3000)
    members: list[Member] = Field(default_factory=list, max_length=24)
    start: str = Field(default_factory=lambda: date.today().isoformat(), pattern=r'^\d{4}-\d{2}-\d{2}$')
    days: list[Day] = Field(default_factory=lambda: [[] for index in range(7)], min_length=7, max_length=7)

    @field_validator('start')
    @classmethod
    def valid_date(cls, value: str) -> str:
        return date.fromisoformat(value).isoformat()


def load_household(root: Path) -> Household:
    path = state_dir(root) / 'household.json'
    if not path.is_file():
        return Household(version=0)
    return Household.model_validate(read_json(path, expected_type=dict))


def save_household(root: Path, plan: Household) -> Household | None:
    path = state_dir(root) / 'household.json'
    with file_lock(path):
        if load_household(root).version != plan.version:
            return None
        saved = plan.model_copy(update={'version': plan.version + 1})
        atomic_write_json(path, saved.model_dump())
        return saved
