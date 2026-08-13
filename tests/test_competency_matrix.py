"""Tests for the new competency-matrix schema helpers and ProfileCommandsFunction."""

import json
import sys
import types
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Stub out AWS SDK so market_pulse_common can be imported without credentials
# ---------------------------------------------------------------------------
_boto3_stub = types.ModuleType("boto3")
_boto3_stub.client = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)

sys.path.insert(0, "layers/common")

from market_pulse_common import (  # noqa: E402
    LEVEL_EXPERT,
    LEVEL_LEARNING,
    REQUIRED_LEVEL_MARKET,
    SkillLevel,
    _json_default,
    compute_market_gaps,
    get_expert_skills,
    get_learning_skills,
    is_expert_skill,
    is_learning_skill,
    make_skill_entry,
    notify_telegram,
    slugify,
)


# ---------------------------------------------------------------------------
# SkillLevel helpers
# ---------------------------------------------------------------------------


class TestSkillLevel:
    def test_string_comparison_ordering(self) -> None:
        assert SkillLevel.L0 < SkillLevel.L4
        assert SkillLevel.L4 <= SkillLevel.L5
        assert SkillLevel.L6 > SkillLevel.L3

    def test_level_expert_and_learning_values(self) -> None:
        assert LEVEL_EXPERT == SkillLevel.L5
        assert LEVEL_LEARNING == SkillLevel.L1


class TestMakeSkillEntry:
    def test_defaults(self) -> None:
        entry = make_skill_entry(SkillLevel.L3)
        assert entry == {"level": "L3", "verified": False, "verified_at": None}

    def test_verified_entry(self) -> None:
        entry = make_skill_entry(SkillLevel.L5, verified=True, verified_at="2024-01-01T00:00:00+00:00")
        assert entry["verified"] is True
        assert entry["verified_at"] == "2024-01-01T00:00:00+00:00"

    def test_level_stored_as_string(self) -> None:
        entry = make_skill_entry(LEVEL_EXPERT)
        assert isinstance(entry["level"], str)
        assert entry["level"] == "L5"


class TestIsExpertSkill:
    @pytest.mark.parametrize("level", ["L4", "L5", "L6"])
    def test_expert_range_levels(self, level: str) -> None:
        assert is_expert_skill({"level": level}) is True

    @pytest.mark.parametrize("level", ["L0", "L1", "L2", "L3"])
    def test_below_expert_threshold(self, level: str) -> None:
        assert is_expert_skill({"level": level}) is False

    def test_missing_level_defaults_to_l0(self) -> None:
        assert is_expert_skill({}) is False


class TestIsLearningSkill:
    @pytest.mark.parametrize("level", ["L1", "L2", "L3"])
    def test_learning_range_levels(self, level: str) -> None:
        assert is_learning_skill({"level": level}) is True

    @pytest.mark.parametrize("level", ["L0", "L4", "L5", "L6"])
    def test_outside_learning_range(self, level: str) -> None:
        assert is_learning_skill({"level": level}) is False


class TestGetExpertSkills:
    def test_returns_slugs_at_or_above_l4(self) -> None:
        matrix = {
            "python": {"level": "L5"},
            "aws": {"level": "L4"},
            "langgraph": {"level": "L1"},
            "rust": {"level": "L0"},
        }
        assert get_expert_skills(matrix) == {"python", "aws"}

    def test_empty_matrix(self) -> None:
        assert get_expert_skills({}) == set()


class TestGetLearningSkills:
    def test_returns_slugs_l1_to_l3(self) -> None:
        matrix = {
            "python": {"level": "L5"},
            "langgraph": {"level": "L1"},
            "docker": {"level": "L3"},
            "rust": {"level": "L0"},
        }
        assert get_learning_skills(matrix) == {"langgraph", "docker"}

    def test_empty_matrix(self) -> None:
        assert get_learning_skills({}) == set()


class TestComputeMarketGaps:
    def test_skill_absent_from_matrix_is_a_gap(self) -> None:
        assert compute_market_gaps({}, {"kubernetes"}) == {"kubernetes"}

    @pytest.mark.parametrize("level", ["L0", "L1", "L2"])
    def test_skill_below_l3_is_a_gap(self, level: str) -> None:
        matrix = {"docker": {"level": level}}
        assert compute_market_gaps(matrix, {"docker"}) == {"docker"}

    def test_skill_at_l3_is_not_a_gap(self) -> None:
        matrix = {"docker": {"level": "L3"}}
        assert compute_market_gaps(matrix, {"docker"}) == set()

    @pytest.mark.parametrize("level", ["L4", "L5", "L6"])
    def test_skill_above_l3_is_not_a_gap(self, level: str) -> None:
        matrix = {"python": {"level": level}}
        assert compute_market_gaps(matrix, {"python"}) == set()

    def test_empty_matrix_all_market_hot_are_gaps(self) -> None:
        market_hot = {"python", "docker", "kubernetes"}
        assert compute_market_gaps({}, market_hot) == market_hot

    def test_mixed_matrix_returns_only_below_threshold(self) -> None:
        matrix = {
            "python": {"level": "L5"},
            "docker": {"level": "L3"},
            "kubernetes": {"level": "L2"},
        }
        market_hot = {"python", "docker", "kubernetes", "rust"}
        assert compute_market_gaps(matrix, market_hot) == {"kubernetes", "rust"}

    def test_custom_required_level_override(self) -> None:
        matrix = {"python": {"level": "L3"}}
        assert compute_market_gaps(matrix, {"python"}, required_level=SkillLevel.L4) == {"python"}
        assert compute_market_gaps(matrix, {"python"}, required_level=SkillLevel.L3) == set()

    def test_default_required_level_is_l3(self) -> None:
        assert REQUIRED_LEVEL_MARKET == SkillLevel.L3


# ---------------------------------------------------------------------------
# ProfileCommandsFunction — handle_set_profile / handle_learned
# ---------------------------------------------------------------------------


def _make_table_mock(existing_matrix: dict | None = None) -> MagicMock:
    mock_table = MagicMock()
    item = {"PK": "USER#test", "SK": "PROFILE#current", "competency_matrix": existing_matrix} if existing_matrix is not None else None
    mock_table.get_item.return_value = {"Item": item} if item is not None else {}
    return mock_table


@pytest.fixture()
def profile_app(monkeypatch: pytest.MonkeyPatch):
    """Import src/services/profile/app with AWS calls stubbed out."""
    sys.path.insert(0, "src/services/profile")

    # Stub environment variables
    monkeypatch.setenv("VACANCIES_TABLE", "test-table")
    monkeypatch.setenv("USER_PK", "USER#test")
    monkeypatch.setenv("NOTIFIER_FUNCTION_NAME", "test-notifier")

    # Stub boto3.resource so the module-level `table` object is a mock
    mock_table = _make_table_mock()
    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table
    _boto3_stub.resource = MagicMock(return_value=mock_resource)

    import importlib

    import app as profile_module  # noqa: PLC0415

    importlib.reload(profile_module)
    profile_module.table = mock_table
    return profile_module, mock_table


class TestHandleSetProfile:
    def test_all_skills_stored_at_l1_regardless_of_section(self, profile_app) -> None:
        module, table = profile_app
        module.handle_set_profile("expert: [python, aws]")

        calls = table.update_item.call_args_list
        # First call initialises the map; second call writes the entries
        assert len(calls) == 2
        set_call_kwargs = calls[1].kwargs
        assert "competency_matrix" in set_call_kwargs["UpdateExpression"]
        for val in set_call_kwargs["ExpressionAttributeValues"].values():
            assert val["level"] == "L1"
            assert val["verified"] is False
            assert val["verified_at"] is None

    def test_learning_skills_written_with_l1(self, profile_app) -> None:
        module, table = profile_app
        module.handle_set_profile("learning: [langgraph]")

        calls = table.update_item.call_args_list
        set_call_kwargs = calls[1].kwargs
        for val in set_call_kwargs["ExpressionAttributeValues"].values():
            assert val["level"] == "L1"

    def test_mixed_sections_all_get_l1(self, profile_app) -> None:
        module, table = profile_app
        module.handle_set_profile("expert: [python] | learning: [rust]")

        calls = table.update_item.call_args_list
        assert len(calls) == 2
        values = calls[1].kwargs["ExpressionAttributeValues"]
        levels = {v["level"] for v in values.values()}
        assert levels == {"L1"}

    def test_profile_fetched_before_writing(self, profile_app) -> None:
        module, table = profile_app
        module.handle_set_profile("expert: [python]")
        table.get_item.assert_called_once()

    def test_no_valid_section_returns_error_message(self, profile_app) -> None:
        module, table = profile_app
        result = module.handle_set_profile("garbage input")
        assert "Формат" in result
        table.update_item.assert_not_called()

    def test_success_message_returned(self, profile_app) -> None:
        module, table = profile_app
        result = module.handle_set_profile("expert: [python]")
        assert "✅" in result

    def test_verified_skill_not_overwritten(self, profile_app) -> None:
        module, table = profile_app
        # aws is already verified at L4
        table.get_item.return_value = {
            "Item": {
                "PK": "USER#test",
                "SK": "PROFILE#current",
                "competency_matrix": {
                    "aws": {"level": "L4", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                },
            }
        }
        result = module.handle_set_profile("expert: [aws, python]")

        # Only python should be written (aws is verified)
        write_call = table.update_item.call_args_list[-1].kwargs
        written_slugs = list(write_call["ExpressionAttributeNames"].values())
        assert "python" in written_slugs
        assert "aws" not in written_slugs

        # Message informs about the skipped verified skill
        assert "aws" in result
        assert "✅" in result

    def test_all_verified_skills_nothing_written(self, profile_app) -> None:
        module, table = profile_app
        table.get_item.return_value = {
            "Item": {
                "PK": "USER#test",
                "SK": "PROFILE#current",
                "competency_matrix": {
                    "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                },
            }
        }
        result = module.handle_set_profile("expert: [python]")

        table.update_item.assert_not_called()
        assert "верифіковані" in result.lower()
        assert "python" in result


class TestHandleLearned:
    def test_skill_written_with_l5(self, profile_app) -> None:
        module, table = profile_app
        module.handle_learned("langgraph")

        calls = table.update_item.call_args_list
        assert len(calls) == 2
        entry_vals = calls[1].kwargs["ExpressionAttributeValues"]
        assert any(v["level"] == "L5" for v in entry_vals.values())

    def test_empty_skill_name_returns_error(self, profile_app) -> None:
        module, table = profile_app
        result = module.handle_learned("   ")
        assert "навичку" in result.lower() or "вкажи" in result.lower()
        table.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# STR-178: slugify sanitization (Bug 1)
# ---------------------------------------------------------------------------


class TestSlugify:
    def test_plain_skill_name(self) -> None:
        assert slugify("gunicorn") == "gunicorn"

    def test_strips_leading_dash_artifact(self) -> None:
        assert slugify("- gunicorn") == "gunicorn"

    def test_strips_multiple_leading_dashes(self) -> None:
        assert slugify("-- gunicorn") == "gunicorn"

    def test_strips_trailing_dash(self) -> None:
        assert slugify("gunicorn -") == "gunicorn"

    def test_multi_word_hyphenated(self) -> None:
        assert slugify("multi word skill") == "multi-word-skill"

    def test_whitespace_only_returns_empty(self) -> None:
        assert slugify("   ") == ""

    def test_leading_dash_only_returns_empty(self) -> None:
        assert slugify("-") == ""


# ---------------------------------------------------------------------------
# STR-178: Decimal JSON serialization in notify_telegram (Bug 3)
# ---------------------------------------------------------------------------


class TestDecimalJsonDefault:
    def test_integer_decimal_serializes_as_int(self) -> None:
        assert _json_default(Decimal("3")) == 3
        assert isinstance(_json_default(Decimal("3")), int)

    def test_fractional_decimal_serializes_as_float(self) -> None:
        result = _json_default(Decimal("3.14"))
        assert abs(result - 3.14) < 1e-9
        assert isinstance(result, float)

    def test_non_decimal_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            _json_default(object())


class TestNotifyTelegramDecimal:
    def test_decimal_chat_id_does_not_raise(self) -> None:
        mock_lambda = MagicMock()
        with patch("market_pulse_common._lambda_client", mock_lambda):
            notify_telegram("notifier-fn", Decimal("55555"), "hello")

        mock_lambda.invoke.assert_called_once()
        payload_str = mock_lambda.invoke.call_args.kwargs["Payload"]
        payload = json.loads(payload_str)
        assert payload["chat_id"] == 55555
        assert payload["text"] == "hello"
