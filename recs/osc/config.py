import math
import ntpath
import tomllib
from pathlib import Path

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from reccy.configuration.units import Seconds
from reccy.paths import legal_filename

OscArgument = str | int | float | bool


class Command(BaseModel):
    path: str
    args: list[OscArgument] = Field(default_factory=list)
    on_start: bool = False
    record_success: bool = True

    model_config = ConfigDict(frozen=True)

    @field_validator('path')
    @classmethod
    def validate_path(cls, value: str) -> str:
        if not value.startswith('/') or '\0' in value:
            raise ValueError('must start with / and contain no NUL')
        return value

    @field_validator('args')
    @classmethod
    def validate_args(cls, args: list[OscArgument]) -> list[OscArgument]:
        for arg in args:
            if isinstance(arg, int) and not -(2**31) <= arg < 2**31:
                raise ValueError('OSC integers must fit in signed 32 bits')
            if isinstance(arg, float) and (
                not math.isfinite(arg) or abs(arg) > 2**128 - 2**104
            ):
                raise ValueError('OSC floats must fit in finite 32-bit floats')
            if isinstance(arg, str) and '\0' in arg:
                raise ValueError('OSC strings must contain no NUL')
        return args


class Poll(Command):
    period: Seconds

    @field_validator('period')
    @classmethod
    def validate_period(cls, value: float) -> float:
        if value <= 0:
            raise ValueError('must be positive')
        return value


class Subscription(Command):
    resubscribe_period: Seconds
    record_success: bool = False

    @field_validator('resubscribe_period')
    @classmethod
    def validate_resubscribe_period(cls, value: float) -> float:
        if value <= 0:
            raise ValueError('must be positive')
        return value


class Node(BaseModel):
    name: str
    host: str | None = None
    port: int | None = None
    bind_port: int = 0
    commands: list[Command] = Field(default_factory=list)
    polls: list[Poll] = Field(default_factory=list)
    subscriptions: list[Subscription] = Field(default_factory=list)

    model_config = ConfigDict(frozen=True)

    @field_validator('name')
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value or value != legal_filename(value) or ntpath.isreserved(value):
            raise ValueError('must be a non-empty portable filename')
        return value

    @field_validator('port', 'bind_port')
    @classmethod
    def validate_port(cls, value: int | None) -> int | None:
        if value is not None and not 0 <= value <= 65_535:
            raise ValueError('must be between 0 and 65535')
        return value

    @model_validator(mode='after')
    def validate_endpoint(self) -> 'Node':
        has_outbound = self.commands or self.polls or self.subscriptions
        if (self.host is None) != (self.port is None):
            raise ValueError('host and port must be supplied together')
        if has_outbound and (self.host is None or self.port is None):
            raise ValueError('host and port are required for outbound OSC messages')
        return self


class Nodes(BaseModel):
    nodes: list[Node]

    model_config = ConfigDict(frozen=True)

    @model_validator(mode='after')
    def validate_names(self) -> 'Nodes':
        names = [node.name for node in self.nodes]
        if len(names) != len(set(names)):
            raise ValueError('node names must be unique')
        return self


def load(path: Path) -> list[Node]:
    try:
        value = tomllib.loads(path.read_text())
        return Nodes.model_validate(value).nodes
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise ValueError(f'Invalid OSC configuration {path}: {error}') from None
