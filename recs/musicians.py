"""Musician identities and their recording-source assignments."""

from __future__ import annotations

from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
)
from reccy.configuration.validators import non_empty_string
from reccy.entities import Musician


class SourceMusician(BaseModel):
    musician: Annotated[str, AfterValidator(non_empty_string)]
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


def rename_assignments(
    assignments: MusicianAssignments, names: dict[str, str]
) -> MusicianAssignments:
    return {
        source: [
            _rename_assignment(a, names[a.musician]) if a.musician in names else a
            for a in tracks
        ]
        for source, tracks in assignments.items()
    }


def name_keyed_musicians(
    musicians: dict[str, Musician], assignments: MusicianAssignments
) -> tuple[dict[str, Musician], MusicianAssignments]:
    names = {k: m.display_name for k, m in musicians.items() if m.display_name}
    if not names:
        return musicians, assignments
    updated = {}
    for key, musician in musicians.items():
        name = names.get(key, key)
        if name in updated:
            raise ValueError(f'Musician already exists: {name}')
        updated[name] = musician.model_copy(update={'name': name, 'display_name': ''})
    return updated, rename_assignments(assignments, names)


def _rename_assignment(assignment: SourceMusician, name: str) -> SourceMusician:
    label = assignment.track_name
    if isinstance(label, str):
        prefix, separator, instrument = label.partition(' · ')
        if prefix == assignment.musician:
            label = name + separator + instrument
    return assignment.model_copy(update={'musician': name, 'track_name': label})


def _assignment_lists(value: object) -> object:
    if isinstance(value, dict):
        return {k: v if isinstance(v, list) else [v] for k, v in value.items()}
    return value


type MusicianAssignments = Annotated[
    dict[str, list[SourceMusician]], BeforeValidator(_assignment_lists)
]
