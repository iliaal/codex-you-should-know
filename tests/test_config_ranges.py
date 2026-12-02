import re
from dataclasses import fields
from pathlib import Path

import pytest

from you_should_know.config import Config, ConfigError, load_config

README = Path(__file__).resolve().parent.parent / "README.md"
ROW = re.compile(r"^\| `(\w+)` \| (\d+) to (\d+) \|$", re.MULTILINE)
INTEGER_SETTINGS = sorted(field.name for field in fields(Config) if field.type in (int, int | None))


def documented_ranges() -> dict[str, tuple[int, int]]:
    return {name: (int(low), int(high)) for name, low, high in ROW.findall(README.read_text())}


def test_readme_documents_a_range_for_every_integer_setting():
    assert sorted(documented_ranges()) == INTEGER_SETTINGS


@pytest.mark.parametrize("name", INTEGER_SETTINGS)
def test_documented_range_matches_validation(tmp_path, name):
    low, high = documented_ranges()[name]
    for value in (low, high):
        (tmp_path / "config.toml").write_text(f"{name} = {value}\n")
        assert getattr(load_config(tmp_path), name) == value
    for value in (low - 1, high + 1):
        (tmp_path / "config.toml").write_text(f"{name} = {value}\n")
        message = f"{name} must be an integer between {low} and {high}"
        with pytest.raises(ConfigError, match=message):
            load_config(tmp_path)
