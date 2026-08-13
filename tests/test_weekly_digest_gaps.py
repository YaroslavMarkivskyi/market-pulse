"""Tests for WeeklyDigestFunction (reporters/dou) level-based gap analysis (STR-176)."""

import sys
import types
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# Stub out AWS SDK and OpenAI so the module can be imported without credentials
# ---------------------------------------------------------------------------
_boto3_stub = types.ModuleType("boto3")
_boto3_stub.client = MagicMock(return_value=MagicMock())
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)

_openai_stub = types.ModuleType("openai")
_openai_stub.OpenAI = MagicMock()
sys.modules.setdefault("openai", _openai_stub)

sys.path.insert(0, "layers/common")

import importlib  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture()
def digest_app(monkeypatch: pytest.MonkeyPatch):
    sys.path.insert(0, "src/reporters/dou")

    monkeypatch.setenv("VACANCIES_TABLE", "test-table")
    monkeypatch.setenv("USER_PK", "USER#test")
    monkeypatch.setenv("OPENAI_API_KEY_PARAM", "/test/openai")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("NOTIFIER_FUNCTION_NAME", "notifier")

    sys.modules.pop("app", None)
    import app as digest_module  # noqa: PLC0415

    importlib.reload(digest_module)
    return digest_module


# ---------------------------------------------------------------------------
# compute_gaps — level-based AC tests
# ---------------------------------------------------------------------------


class TestComputeGaps:
    def test_skill_below_threshold_is_critical_gap(self, digest_app) -> None:
        """AC Scenario 1: skill at L1 < L3 threshold → appears in critical_gaps."""
        profile = {
            "competency_matrix": {"kubernetes": {"level": "L1", "verified": False}},
            "market_hot": ["kubernetes"],
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)
        assert "kubernetes" in critical_gaps

    def test_skill_at_threshold_not_a_gap(self, digest_app) -> None:
        """AC Scenario 2: skill at L3 meets required level → not in critical_gaps."""
        profile = {
            "competency_matrix": {"docker": {"level": "L3", "verified": False}},
            "market_hot": ["docker"],
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)
        assert "docker" not in critical_gaps

    def test_skill_above_threshold_not_a_gap(self, digest_app) -> None:
        """AC Scenario 2: skill at L4 exceeds required level → not in critical_gaps."""
        profile = {
            "competency_matrix": {"python": {"level": "L4", "verified": False}},
            "market_hot": ["python"],
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)
        assert "python" not in critical_gaps
        assert "python" not in smart_focus

    def test_unverified_skill_below_threshold_is_gap(self, digest_app) -> None:
        """AC Scenario 3: unverified, self-reported L2 < L3 → treated as gap (conservative)."""
        profile = {
            "competency_matrix": {"rust": {"level": "L2", "verified": False}},
            "market_hot": ["rust"],
        }
        critical_gaps, _ = digest_app.compute_gaps(profile)
        assert "rust" in critical_gaps

    def test_unverified_skill_at_threshold_not_a_gap(self, digest_app) -> None:
        """AC Scenario 3: unverified L3 self-reported level already implies threshold → not a gap."""
        profile = {
            "competency_matrix": {"fastapi": {"level": "L3", "verified": False}},
            "market_hot": ["fastapi"],
        }
        critical_gaps, _ = digest_app.compute_gaps(profile)
        assert "fastapi" not in critical_gaps

    def test_absent_skill_counted_as_gap(self, digest_app) -> None:
        """Skill missing from competency matrix entirely → treated as L0 → gap."""
        profile = {
            "competency_matrix": {},
            "market_hot": ["go"],
        }
        critical_gaps, _ = digest_app.compute_gaps(profile)
        assert "go" in critical_gaps

    def test_learning_skill_below_threshold_in_smart_focus(self, digest_app) -> None:
        """L1/L2 hot skill is both a critical gap AND in smart_focus (already being worked on)."""
        profile = {
            "competency_matrix": {"terraform": {"level": "L2", "verified": False}},
            "market_hot": ["terraform"],
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)
        assert "terraform" in critical_gaps
        assert "terraform" in smart_focus

    def test_absent_skill_not_in_smart_focus(self, digest_app) -> None:
        """Skill not in matrix at all → is a gap but NOT smart_focus (not being worked on)."""
        profile = {
            "competency_matrix": {},
            "market_hot": ["scala"],
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)
        assert "scala" in critical_gaps
        assert "scala" not in smart_focus

    def test_empty_market_hot_produces_no_gaps(self, digest_app) -> None:
        profile = {
            "competency_matrix": {"python": {"level": "L1"}},
            "market_hot": [],
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)
        assert critical_gaps == set()
        assert smart_focus == set()

    def test_mixed_skills(self, digest_app) -> None:
        """Multiple hot skills at various levels produce correct gap classification."""
        profile = {
            "competency_matrix": {
                "python": {"level": "L5"},   # above threshold → not a gap
                "docker": {"level": "L3"},   # at threshold → not a gap
                "kubernetes": {"level": "L2"},  # below threshold, learning → critical + smart
                "rust": {"level": "L0"},     # below threshold, not learning → critical only
            },
            "market_hot": ["python", "docker", "kubernetes", "rust", "go"],  # go is absent
        }
        critical_gaps, smart_focus = digest_app.compute_gaps(profile)

        assert "python" not in critical_gaps
        assert "docker" not in critical_gaps
        assert "kubernetes" in critical_gaps
        assert "kubernetes" in smart_focus
        assert "rust" in critical_gaps
        assert "rust" not in smart_focus
        assert "go" in critical_gaps
        assert "go" not in smart_focus
