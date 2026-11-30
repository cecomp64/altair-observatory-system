"""The example altair.yaml in SPEC §5 loads as written, so a copy of it works."""

import re
from pathlib import Path

from altair import config

SPEC = Path(__file__).resolve().parents[1] / "docs" / "SPEC.md"


def test_the_spec_example_config_loads(tmp_path):
    section = SPEC.read_text(encoding="utf-8").split("## 5. Configuration", 1)[1]
    example = re.search(r"```yaml\n(.*?)```", section, re.S).group(1)
    path = tmp_path / "altair.yaml"
    path.write_text(example, encoding="utf-8")

    loaded = config.load(path)

    # An unquoted `on:` is YAML 1.1's true, not the key "on".
    assert loaded.notifications.on == ["success", "partial", "failure", "issue_opened", "issue_resolved"]
