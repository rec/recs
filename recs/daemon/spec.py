"""RECS_SERVICE identifies the background recorder for reccy service commands."""

from pathlib import Path

from reccy.services import spec

RECS_SERVICE = spec.load(Path(__file__).with_name('service.toml'))
