"""Use CliCfg for the recording options accepted by the recs command."""

from typing import Annotated, cast

import tyro

from recs.base import pyproject
from recs.cfg.cfg import Cfg

INTRO = f"""  {pyproject.message()}
============================================="""
LINES = (
    INTRO,
    'Why should there be a record button at all?',
    'I wanted to digitize a huge number of cassettes and LPs, so I wanted a '
    + 'program that ran in the background and recorded everything except quiet.',
    'Nothing like that existed so I wrote it.  Free, open-source, configurable.',
    'Full documentation here: https://github.com/rec/recs',
    'With no subcommand, recs starts recording. '
    'sessions ROOT lists recordings; session COMMAND manages one recording; '
    'record check PATH validates a recording document and its media.',
    'offset ROOT SECONDS corrects session wall times and timestamp-based paths.',
    'control pause/resume affect capture; control stop/continue affect playback. '
    'project manages saved recording projects; mute manages a machine-wide '
    'microphone exclusion; --profiles loads per-device JSON defaults.',
    'readiness inspects a project or configuration without recording; '
    'preflight checks a running daemon.',
)
HELP = '\n\n'.join(LINES)

CliCfg = cast(type[Cfg], Annotated[Cfg, tyro.conf.OmitArgPrefixes])
