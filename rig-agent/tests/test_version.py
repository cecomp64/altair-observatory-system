import re
from pathlib import Path

from robs import __version__


def test_version_matches_pyproject():
    # No tomllib: the rig agent supports Python 3.10.
    pyproject = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert __version__ == re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
