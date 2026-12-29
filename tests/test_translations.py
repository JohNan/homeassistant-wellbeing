"""Tests for translation file parity and integrity."""

import json
import re
from pathlib import Path

import pytest

TRANSLATIONS_DIR = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "wellbeing"
    / "translations"
)
PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")
KEY_REF_RE = re.compile(r"\[%key:[^\]]+%\]")


def _flatten(data: dict, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in data.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(_flatten(value, dotted))
        else:
            out[dotted] = value
    return out


def _load_translation_files() -> list[Path]:
    return sorted(TRANSLATIONS_DIR.glob("*.json"))


EN_DATA = json.loads((TRANSLATIONS_DIR / "en.json").read_text(encoding="utf-8"))
EN_FLAT = _flatten(EN_DATA)


def test_en_required_config_flow_keys():
    """English reference translation defines all active config/reauth/options keys."""
    assert set(EN_DATA["config"]["step"]["user"]["data"]) >= {
        "api_key",
        "access_token",
        "refresh_token",
        "stream",
    }
    assert set(EN_DATA["config"]["step"]["reauth_validate"]["data"]) >= {
        "api_key",
        "access_token",
        "refresh_token",
    }
    assert set(EN_DATA["options"]["step"]["user"]["data"]) >= {
        "scan_interval",
        "stream",
    }


@pytest.mark.parametrize(
    "path",
    _load_translation_files(),
    ids=lambda p: p.name,
)
def test_translation_matches_en_schema_and_placeholders(path: Path):
    """Every locale file is valid UTF-8 JSON without BOM and matches en.json."""
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), (
        f"{path.name} must not contain UTF-8 BOM"
    )

    data = json.loads(raw.decode("utf-8"))
    assert isinstance(data, dict)

    flat = _flatten(data)
    missing = sorted(set(EN_FLAT) - set(flat))
    extra = sorted(set(flat) - set(EN_FLAT))
    assert not missing, f"{path.name} missing keys: {missing}"
    assert not extra, f"{path.name} extra/obsolete keys: {extra}"

    for key, en_value in EN_FLAT.items():
        value = flat[key]
        assert isinstance(value, str) and value.strip(), (
            f"{path.name} key '{key}' must be a non-empty string"
        )
        assert isinstance(en_value, str)
        assert set(PLACEHOLDER_RE.findall(value)) == set(
            PLACEHOLDER_RE.findall(en_value)
        ), f"{path.name} key '{key}' placeholder mismatch"
        assert set(KEY_REF_RE.findall(value)) == set(KEY_REF_RE.findall(en_value)), (
            f"{path.name} key '{key}' key reference mismatch"
        )
