"""Package metadata: the runtime version must match the packaged version."""

from __future__ import annotations

import re
from pathlib import Path

import shekel


def test_dunder_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(), re.MULTILINE)
    assert match is not None
    assert shekel.__version__ == match.group(1)
