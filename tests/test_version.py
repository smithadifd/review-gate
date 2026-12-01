"""The package version must match the release version source."""
from pathlib import Path
import tomllib

import review_gate


ROOT = Path(__file__).resolve().parents[1]


def test_package_version_matches_pyproject():
    with (ROOT / "pyproject.toml").open("rb") as source:
        project = tomllib.load(source)

    assert review_gate.__version__ == project["project"]["version"]
