"""Tests for the /profile command handler (STR-175)."""
import json
import os
import sys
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
# Scenario 1: mix of verified and unverified skills
# ---------------------------------------------------------------------------

def test_profile_shows_level_and_verified_status() -> None:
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

    # Both sections present
    assert "Верифіковані навички" in reply
    assert "Самостійно вказані" in reply
    # Verified skills with levels
    assert "python" in reply
    assert "L5" in reply
    assert "aws" in reply
    assert "L4" in reply
    # Unverified skills with levels
    assert "langgraph" in reply
    assert "L1" in reply
    assert "rust" in reply
    assert "L2" in reply
    # Old binary labels must not appear
    assert "Expert:" not in reply
    assert "Learning:" not in reply


def test_profile_verified_and_unverified_are_in_separate_sections() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                "langgraph": {"level": "L1", "verified": False, "verified_at": None},
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    verified_idx = reply.index("Верифіковані навички")
    unverified_idx = reply.index("Самостійно вказані")
    python_idx = reply.index("python")
    langgraph_idx = reply.index("langgraph")

    # python (verified) must appear between the two section headers
    assert verified_idx < python_idx < unverified_idx
    # langgraph (unverified) must appear after the unverified section header
    assert langgraph_idx > unverified_idx


# ---------------------------------------------------------------------------
# Scenario 2: profile never set (no DynamoDB item)
# ---------------------------------------------------------------------------

def test_profile_never_set() -> None:
    table = _make_table({})
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "/set_profile" in reply
    assert "Верифіковані навички" not in reply


# ---------------------------------------------------------------------------
# Scenario 3: malformed / partial skill entries degrade gracefully
# ---------------------------------------------------------------------------

def test_profile_malformed_skill_entry_treated_as_unverified_l1() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "docker": {},  # missing level and verified entirely
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    # Must not raise; skill appears in unverified section at L1
    assert "docker" in reply
    assert "L1" in reply
    assert "Самостійно вказані" in reply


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

    # Profile header present, both sections show empty dash
    assert "Верифіковані навички" in reply
    assert "Самостійно вказані" in reply
    assert "—" in reply


# ---------------------------------------------------------------------------
# Scenario 4: old binary output is fully absent
# ---------------------------------------------------------------------------

def test_no_old_binary_labels_in_output() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
                "langgraph": {"level": "L1", "verified": False, "verified_at": None},
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "🏆 Expert:" not in reply
    assert "📚 Learning:" not in reply


def test_profile_only_verified_skills_shows_dash_for_unverified() -> None:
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

    assert "python" in reply
    assert "L5" in reply
    unverified_idx = reply.index("Самостійно вказані")
    # dash appears after the unverified section header
    assert "—" in reply[unverified_idx:]


def test_profile_only_unverified_skills_shows_dash_for_verified() -> None:
    table = _make_table({
        "Item": {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "langgraph": {"level": "L1", "verified": False, "verified_at": None},
            },
        }
    })
    mod = _import_profile_app(table)

    reply = mod.handle_profile()

    assert "langgraph" in reply
    assert "L1" in reply
    verified_idx = reply.index("Верифіковані навички")
    unverified_idx = reply.index("Самостійно вказані")
    # dash appears between the two section headers (in the verified section)
    assert "—" in reply[verified_idx:unverified_idx]


# ---------------------------------------------------------------------------
# Routing: /profile is wired to ProfileCommandsFunction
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
