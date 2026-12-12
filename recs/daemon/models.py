from pydantic import BaseModel, Field

from recs.base.errors import ErrorRecord


class DaemonStatus(BaseModel):
    client_count: int = 0
    errors: list[ErrorRecord] = Field(default_factory=list)
    external_ipc_error: str | None = None
    gui_ipc_error: str | None = None
    rows: list[dict[str, object]] = Field(default_factory=list)
    recording: bool = False
    updated_at: float = 0.0
