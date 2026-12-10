"""Musician identities and their recording-source assignments."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator
from ufor.base import Identifier


class SourceMusician(BaseModel):
    musician: Identifier
    channels: list[int] = Field(min_length=1)
    track_name: str | bool = True
    instrument: str | None = None

    @field_validator('channels')
    @classmethod
    def valid_channels(cls, channels: list[int]) -> list[int]:
        if any(channel <= 0 for channel in channels):
            raise ValueError('Musician channels must be positive')
        if channels != sorted(set(channels)):
            raise ValueError('Musician channels must be unique and ascending')
        return channels

    model_config = ConfigDict(frozen=True)


def replace_assignment(
    assignments: MusicianAssignments, source: str, assignment: SourceMusician
) -> None:
    previous = assignments.get(source, [])
    for name in {a.musician for a in previous}:
        remove_assignment(assignments, source, name, assignment.channels)
    assignments.setdefault(source, []).append(assignment)


def remove_assignment(
    assignments: MusicianAssignments, source: str, name: str, channels: list[int]
) -> None:
    remaining: list[SourceMusician] = []
    for assignment in assignments.get(source, []):
        if assignment.musician != name:
            remaining.append(assignment)
        elif channels and (
            kept := [c for c in assignment.channels if c not in channels]
        ):
            remaining.append(assignment.model_copy(update={'channels': kept}))
    if remaining:
        assignments[source] = remaining
    else:
        assignments.pop(source, None)


def _assignment_lists(value: object) -> object:
    if isinstance(value, dict):
        return {k: v if isinstance(v, list) else [v] for k, v in value.items()}
    return value


type MusicianAssignments = Annotated[
    dict[str, list[SourceMusician]], BeforeValidator(_assignment_lists)
]
