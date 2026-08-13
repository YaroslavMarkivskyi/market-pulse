"""Tests for the /profile command handler (STR-108)."""
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Bootstrap: make the common layer importable without a real Lambda runtime
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "layers", "common"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_table(get_item_return: dict) -> MagicMock:
    table = MagicMock()
    table.get_item.return_value = get_item_return
    return table


def _import_profile_app(table: MagicMock):
    """Import (or re-import) the profile service app with env vars and boto3 patched."""
    env = {
        "VACANCIES_TABLE": "test_table",
        "USER_PK": "USER#test",
        "NOTIFIER_FUNCTION_NAME": "test-notifier",
    }

    dynamo_resource = MagicMock()
    dynamo_resource.Table.return_value = table

    with patch.dict(os.environ, env):
        with patch("boto3.resource", return_value=dynamo_resource):
            import importlib
            import src.services.profile.app as profile_mod
            importlib.reload(profile_mod)
            return profile_mod


# ---------------------------------------------------------------------------
# Scenario 1: both expert and learning lists filled
# ---------------------------------------------------------------------------

def test_profile_both_lists_filled() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                "aws": {"level": "L4", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                "langgraph": {"level": "L1", "verified": False, "verified_at": None},
                "rust": {"level": "L2", "verified": False, "verified_at": None},
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "Expert:" in reply
    assert "Learning:" in reply
    assert "python" in reply
    assert "aws" in reply
    assert "langgraph" in reply
    assert "rust" in reply
    assert "—" not in reply


# ---------------------------------------------------------------------------
# Scenario 2: only expert filled, learning is empty
# ---------------------------------------------------------------------------

def test_profile_only_expert_filled() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "Expert:" in reply
    assert "Learning:" in reply
    assert "python" in reply
    assert "—" in reply  # empty learning section shows dash


# ---------------------------------------------------------------------------
# Scenario 3: profile never set (no DynamoDB item)
# ---------------------------------------------------------------------------

def test_profile_never_set() -> None:
    table = _make_table({"Item": None})
    # DynamoDB returns {} (no "Item" key) when the item doesn't exist
    table.get_item.return_value = {}
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "/set_profile" in reply  # hint included


# ---------------------------------------------------------------------------
# Scenario 4: /profile is routed via COMMAND_ROUTES to ProfileCommandsFunction
# ---------------------------------------------------------------------------

def _import_bot_app(chat_id: str = "12345", secret: str = "secret") -> MagicMock:
    """Import (or re-import) the telegram bot app with env vars and AWS calls patched."""
    env = {
        "USER_PK": "USER#test",
        "TELEGRAM_WEBHOOK_SECRET_PARAM": "/param",
        "TELEGRAM_CHAT_ID": chat_id,
        "PROFILE_COMMANDS_FUNCTION_NAME": "profile-fn",
        "TPV_INTERVIEW_FUNCTION_NAME": "tpv-fn",
    }
    lambda_client = MagicMock()
    with patch.dict(os.environ, env):
        # get_secret is called at module level; patch via the common layer namespace
        with patch("market_pulse_common.get_secret", return_value=secret):
            with patch("boto3.client", return_value=lambda_client):
                import importlib
                import src.bots.telegram.app as bot_mod
                importlib.reload(bot_mod)
    return bot_mod


def test_profile_registered_in_command_routes() -> None:
    bot_mod = _import_bot_app()
    assert "profile" in bot_mod.COMMAND_ROUTES
    assert bot_mod.COMMAND_ROUTES["profile"] == "profile-fn"


def test_unauthorized_chat_id_ignored_for_profile() -> None:
    bot_mod = _import_bot_app(chat_id="99999", secret="webhook-secret")

    event = {
        "headers": {"x-telegram-bot-api-secret-token": "webhook-secret"},
        "body": json.dumps({
            "message": {
                "chat": {"id": 11111},  # not in allowed list
                "text": "/profile",
            }
        }),
    }
    result = bot_mod.lambda_handler(event, None)
    assert result["statusCode"] == 200
    assert json.loads(result["body"]) == "Ignored"


# ---------------------------------------------------------------------------
# Scenario 5: malformed DynamoDB item — missing competency_matrix attribute
# ---------------------------------------------------------------------------

def test_profile_missing_competency_matrix_attribute() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            # competency_matrix key is absent entirely
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "Expert:" in reply
    assert "Learning:" in reply
    assert "—" in reply  # both sections degrade to empty dash


def test_profile_skill_keyed_matrix_reads_correctly() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                # no learning-range skills
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "Expert:" in reply
    assert "python" in reply
    assert "Learning:" in reply
    assert "—" in reply  # no learning-range skills → dash
