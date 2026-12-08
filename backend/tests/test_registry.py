import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.sources.registry import SourceSpec, load_registry

REPO_SOURCES = Path(os.environ["SOURCES_FILE"])


@pytest.mark.skipif(not REPO_SOURCES.exists(), reason="config/sources.yaml not mounted")
def test_repo_registry_is_valid():
    specs = load_registry(REPO_SOURCES)
    assert specs["the_flight_deal"].effective_enabled()
    # Paid / credentialed sources stay off without keys.
    assert not specs["seats_aero"].effective_enabled()
    assert not specs["serpapi"].effective_enabled()  # enabled in YAML, but no SERPAPI_API_KEY in tests


def test_literal_secret_rejected():
    with pytest.raises(ValidationError):
        SourceSpec(name="x", category="flights", type="api", auth="sk_live_abc")


def test_poll_floor():
    with pytest.raises(ValidationError):
        SourceSpec(name="x", category="flights", type="rss", poll_minutes=5)


def test_credentials_enable_source(monkeypatch):
    s = SourceSpec(name="x", category="flights", type="api", enabled=True, auth="env:TD_TEST_KEY")
    assert not s.effective_enabled()
    monkeypatch.setenv("TD_TEST_KEY", "value")
    assert s.effective_enabled()


def test_manual_only_never_enabled():
    assert not SourceSpec(name="x", category="flights", type="web", enabled=True, status="manual_only").effective_enabled()


def test_bad_id(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text("sources:\n  'bad id!':\n    name: x\n    category: flights\n    type: rss\n")
    with pytest.raises(ValueError):
        load_registry(p)
