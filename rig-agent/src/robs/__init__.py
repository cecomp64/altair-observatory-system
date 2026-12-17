"""robs: the rig agent. Syncs Hub targets into NINA Target Scheduler and
reports acquisition progress and session events (docs/SYSTEM_ARCHITECTURE.md §8.3).
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("remote-observatory-worker")  # from pyproject.toml; never hard-code it here
except PackageNotFoundError:  # running from a source tree that isn't installed
    __version__ = "0+unknown"
