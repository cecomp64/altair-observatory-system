"""Altair: automated astrophotography pre-processing (docs/SPEC.md).

This package currently implements the Hub integration of SPEC v0.8 (§17):
configuration, the SQLite catalog's Hub tables, target resolution, the
outbox, commands, config sync, reconciliation, previews and `altair index`.
The collector, storage engine, planner and PixInsight executor (SPEC phases
0-8) plug into the same catalog.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("altair")  # from pyproject.toml; never hard-code it here
except PackageNotFoundError:  # running from a source tree that isn't installed
    __version__ = "0+unknown"
