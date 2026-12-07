import sys
from pathlib import Path

import pytest

# Ensure `src/` is importable even if the package wasn't installed editable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from butwhygarmin import db_setup  # noqa: E402


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    db_setup.init_db(path)
    return path
