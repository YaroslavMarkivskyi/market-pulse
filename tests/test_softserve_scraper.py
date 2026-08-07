"""Tests for the SoftServe vacancy scraper."""

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_boto3_stub = types.ModuleType("boto3")
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)


@pytest.fixture()
def softserve_app(monkeypatch: pytest.MonkeyPatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "scrapers" / "softserve"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "layers" / "common"))

    monkeypatch.setenv("VACANCIES_TABLE", "test-table")
    monkeypatch.setenv("SOFTSERVE_VACANCIES_URL", "https://career.softserveinc.com/en-us/vacancies")
    monkeypatch.setenv("MAX_PAGES", "3")

    import importlib

    sys.modules.pop("app", None)
    import app as softserve_module  # noqa: PLC0415

    importlib.reload(softserve_module)
    return softserve_module


def test_parse_listing_cards_skips_pagination_and_keeps_detail_links(softserve_app) -> None:
    html = """
    <html><body>
      <a href="/en-us/vacancies/senior-python-engineer-12345">
        <h2>Senior Python Engineer</h2>
      </a>
      <a href="/en-us/vacancies/page-2"><h2>Page 2</h2></a>
      <a href="/en-us/vacancies/data-engineer-99999"><h2>Data Engineer</h2></a>
    </body></html>
    """

    cards = softserve_app.parse_listing_cards(html)

    assert [card["key"] for card in cards] == ["senior-python-engineer-12345", "data-engineer-99999"]
    assert cards[0]["title"] == "Senior Python Engineer"


def test_build_raw_text_keeps_softserve_sections(softserve_app) -> None:
    html = """
    <html><body>
      <main>
        <h1>Senior Python Engineer</h1>
        <h2>ABOUT THE ROLE</h2>
        <p>Build Python services on GCP.</p>
        <h2>RESPONSIBILITIES</h2>
        <ul>
          <li>Develop Python pipelines</li>
          <li>Work with SQL</li>
        </ul>
        <h2>REQUIREMENTS</h2>
        <ul>
          <li>Python</li>
          <li>Upper-intermediate English</li>
        </ul>
        <h2>Role Summary</h2>
        <div>Direction Engineering & Technology Subdirection Data & Analytics Tech level Senior</div>
        <h2>Apply Now</h2>
      </main>
    </body></html>
    """

    raw_text = softserve_app.build_raw_text(html)

    assert "Senior Python Engineer" in raw_text
    assert "ABOUT THE ROLE" in raw_text
    assert "Build Python services on GCP." in raw_text
    assert "RESPONSIBILITIES" in raw_text
    assert "Develop Python pipelines" in raw_text
    assert "REQUIREMENTS" in raw_text
    assert "Upper-intermediate English" in raw_text
    assert "ROLE SUMMARY" in raw_text


def test_should_keep_vacancy_matches_title_or_body(softserve_app) -> None:
    assert softserve_app.should_keep_vacancy("Senior Python Engineer", "anything") is True
    assert softserve_app.should_keep_vacancy("Senior Engineer", "Requires Python and SQL") is True
    assert softserve_app.should_keep_vacancy("Senior Engineer", "No match") is False


def test_is_blocked_response_detects_incapsula_challenge(softserve_app) -> None:
    html = """
    <html>
      <head><meta name="robots" content="noindex,nofollow"></head>
      <body>
        <h1>PLEASE STAND BY</h1>
        <h2>Additional security check is required</h2>
      </body>
    </html>
    """

    assert softserve_app.is_blocked_response(html) is True
    assert softserve_app.is_blocked_response("<html><body><h1>Jobs</h1></body></html>") is False