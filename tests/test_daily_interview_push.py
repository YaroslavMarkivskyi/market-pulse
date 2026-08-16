"""Tests for DailyInterviewPushFunction (STR-188)."""

import importlib
import importlib.util
import json
import os
import sys
import time
import types
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Stub AWS SDK so it imports without real credentials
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "layers", "common"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "schedulers", "daily_interview_push"))

_MODULE_PATH = os.path.join(
    os.path.dirname(__file__), "..", "src", "schedulers", "daily_interview_push", "app.py"
)

_ENV = {
    "VACANCIES_TABLE": "test-table",
    "USER_PK": "USER#test",
    "TELEGRAM_CHAT_ID": "999",
    "TPV_INTERVIEW_FUNCTION_NAME": "test-tpv-fn",
}


def _import_push(mock_table: MagicMock, mock_lambda_client: MagicMock) -> Any:
    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table
    spec = importlib.util.spec_from_file_location("daily_push_app", _MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, _ENV):
        with patch("boto3.resource", return_value=mock_resource):
            with patch("boto3.client", return_value=mock_lambda_client):
                spec.loader.exec_module(mod)
    mod.table = mock_table
    mod.lambda_client = mock_lambda_client
    return mod


def _session_item(expired: bool = False) -> dict:
    ttl = int(time.time()) + (-60 if expired else 3600)
    return {
        "PK": "USER#test", "SK": "INTERVIEW#SESSION",
        "skill": "python", "chat_id": 999, "turn_count": 1, "turns": [], "ttl": ttl,
    }


def _profile_with(
    matrix: dict | None = None,
    market_hot: list[str] | None = None,
) -> dict:
    item: dict = {"PK": "USER#test", "SK": "PROFILE#current"}
    if matrix is not None:
        item["competency_matrix"] = matrix
    if market_hot is not None:
        item["market_hot"] = market_hot
    return item


# ---------------------------------------------------------------------------
# Concurrency guard
# ---------------------------------------------------------------------------

class TestConcurrencyGuard:
    def test_skips_when_active_session_exists(self) -> None:
        table = MagicMock()
        table.get_item.side_effect = [
            {"Item": _session_item()},  # session check → active
        ]
        lc = MagicMock()
        mod = _import_push(table, lc)

        result = mod.lambda_handler({}, None)

        lc.invoke.assert_not_called()
        assert result["statusCode"] == 200
        assert "skipped" in result["body"]

    def test_proceeds_when_session_expired(self) -> None:
        matrix = {"python": {"level": "L2"}}
        table = MagicMock()
        table.get_item.side_effect = [
            {"Item": _session_item(expired=True)},  # session check → expired
            {"Item": _profile_with(matrix=matrix)},  # profile read
        ]
        lc = MagicMock()
        mod = _import_push(table, lc)

        with patch.object(mod, "_pick_skill", return_value="python"):
            result = mod.lambda_handler({}, None)

        lc.invoke.assert_called_once()
        assert result["statusCode"] == 200

    def test_proceeds_when_no_session(self) -> None:
        matrix = {"python": {"level": "L2"}}
        table = MagicMock()
        table.get_item.side_effect = [
            {},  # session check → no item
            {"Item": _profile_with(matrix=matrix)},
        ]
        lc = MagicMock()
        mod = _import_push(table, lc)

        with patch.object(mod, "_pick_skill", return_value="python"):
            result = mod.lambda_handler({}, None)

        lc.invoke.assert_called_once()


# ---------------------------------------------------------------------------
# Empty profile
# ---------------------------------------------------------------------------

class TestEmptyProfile:
    def test_no_send_when_both_pools_empty(self) -> None:
        table = MagicMock()
        table.get_item.side_effect = [
            {},  # no active session
            {"Item": _profile_with(matrix={}, market_hot=[])},
        ]
        lc = MagicMock()
        mod = _import_push(table, lc)

        result = mod.lambda_handler({}, None)

        lc.invoke.assert_not_called()
        assert result["statusCode"] == 200
        assert "empty profile" in result["body"]

    def test_no_send_when_profile_missing(self) -> None:
        table = MagicMock()
        table.get_item.side_effect = [
            {},  # no active session
            {},  # no profile item
        ]
        lc = MagicMock()
        mod = _import_push(table, lc)

        result = mod.lambda_handler({}, None)

        lc.invoke.assert_not_called()


# ---------------------------------------------------------------------------
# Pool selection
# ---------------------------------------------------------------------------

class TestPickSkill:
    def _make_mod(self) -> Any:
        table = MagicMock()
        lc = MagicMock()
        return _import_push(table, lc)

    def test_returns_none_when_both_pools_empty(self) -> None:
        mod = self._make_mod()
        profile = _profile_with(matrix={}, market_hot=[])
        assert mod._pick_skill(profile) is None

    def test_returns_skill_from_pool_b_when_pool_a_empty(self) -> None:
        mod = self._make_mod()
        matrix = {"python": {"level": "L4"}}
        # market_hot is empty → pool_a (critical_gaps) empty, pool_b has python
        profile = _profile_with(matrix=matrix, market_hot=[])

        with patch("random.random", return_value=0.0):  # tries pool_a first
            skill = mod._pick_skill(profile)

        assert skill == "python"  # fell back to pool_b

    def test_returns_skill_from_pool_a_when_pool_b_would_be_chosen_but_empty(self) -> None:
        mod = self._make_mod()
        # pool_b (all matrix skills) empty, pool_a (gaps) has a gap
        profile = _profile_with(matrix={}, market_hot=["docker"])

        with patch("random.random", return_value=0.9):  # tries pool_b first
            skill = mod._pick_skill(profile)

        assert skill == "docker"  # fell back to pool_a

    def test_picks_from_pool_a_critical_gaps(self) -> None:
        mod = self._make_mod()
        matrix = {"python": {"level": "L4"}}  # python not a gap
        market_hot = ["docker"]  # docker missing → gap
        profile = _profile_with(matrix=matrix, market_hot=market_hot)

        with patch("random.random", return_value=0.0):  # selects pool_a
            with patch("random.choice", side_effect=lambda lst: lst[0]):
                skill = mod._pick_skill(profile)

        assert skill == "docker"

    def test_picks_from_pool_b_all_skills(self) -> None:
        mod = self._make_mod()
        matrix = {"python": {"level": "L4"}, "docker": {"level": "L4"}}
        # market_hot with skills already at L4 → no gaps → pool_a empty
        profile = _profile_with(matrix=matrix, market_hot=["python"])

        with patch("random.random", return_value=0.9):  # selects pool_b
            with patch("random.choice", side_effect=lambda lst: lst[0]):
                skill = mod._pick_skill(profile)

        assert skill in {"docker", "python"}

    def test_skill_below_required_level_is_a_gap(self) -> None:
        mod = self._make_mod()
        # L2 < L3 (REQUIRED_LEVEL_MARKET) → should be in critical_gaps
        matrix = {"kubernetes": {"level": "L2"}}
        profile = _profile_with(matrix=matrix, market_hot=["kubernetes"])

        with patch("random.random", return_value=0.0):  # selects pool_a
            with patch("random.choice", side_effect=lambda lst: lst[0]):
                skill = mod._pick_skill(profile)

        assert skill == "kubernetes"


# ---------------------------------------------------------------------------
# Lambda invocation payload
# ---------------------------------------------------------------------------

class TestInvocationPayload:
    def test_invokes_tpv_with_correct_payload(self) -> None:
        matrix = {"python": {"level": "L2"}}
        table = MagicMock()
        table.get_item.side_effect = [
            {},  # no session
            {"Item": _profile_with(matrix=matrix)},
        ]
        lc = MagicMock()
        mod = _import_push(table, lc)

        with patch.object(mod, "_pick_skill", return_value="python"):
            mod.lambda_handler({}, None)

        lc.invoke.assert_called_once()
        call_kwargs = lc.invoke.call_args.kwargs
        assert call_kwargs["FunctionName"] == "test-tpv-fn"
        assert call_kwargs["InvocationType"] == "Event"
        payload = json.loads(call_kwargs["Payload"])
        assert payload["chat_id"] == 999
        assert payload["command"] == "learned"
        assert payload["args"] == "python"


# ---------------------------------------------------------------------------
# SESSION_TTL raised to 3600 in TpvInterviewFunction
# ---------------------------------------------------------------------------

class TestTtlRaisedTo3600:
    def test_session_ttl_is_3600(self) -> None:
        tpv_path = os.path.join(
            os.path.dirname(__file__), "..", "src", "services", "tpv", "app.py"
        )
        with open(tpv_path) as f:
            source = f.read()
        assert "SESSION_TTL_SECONDS = 3600" in source

    def test_expiry_message_mentions_60_minutes(self) -> None:
        tpv_path = os.path.join(
            os.path.dirname(__file__), "..", "src", "services", "tpv", "app.py"
        )
        with open(tpv_path) as f:
            source = f.read()
        assert "60 хв" in source
