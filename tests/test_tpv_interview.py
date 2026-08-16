"""Tests for the TPV interview Lambda (STR-109)."""

import importlib
import importlib.util
import os
import sys
import time
import types
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

# ---------------------------------------------------------------------------
# Stub AWS SDK and openai so they import without real credentials / packages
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

_pydantic_stub = types.ModuleType("pydantic")


class _FieldStub:
    def __init__(self, *args, **kwargs):
        pass


class _BaseModelStub:
    pass


_pydantic_stub.BaseModel = _BaseModelStub
_pydantic_stub.Field = _FieldStub
sys.modules.setdefault("pydantic", _pydantic_stub)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "layers", "common"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "services", "tpv"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_interview_response(
    message: str = "What is your experience with kubernetes?",
    is_final: bool = False,
    verdict: str | None = None,
    justification: str | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.message = message
    resp.is_final = is_final
    resp.verdict = verdict
    resp.justification = justification
    return resp


def _make_openai_completion(response: MagicMock) -> MagicMock:
    choice = MagicMock()
    choice.message.parsed = response
    completion = MagicMock()
    completion.choices = [choice]
    return completion


def _import_tpv(mock_table: MagicMock, mock_openai_parse: MagicMock) -> Any:
    env = {
        "VACANCIES_TABLE": "test-table",
        "USER_PK": "USER#test",
        "NOTIFIER_FUNCTION_NAME": "test-notifier",
        "OPENAI_API_KEY_PARAM": "/test/openai-key",
        "OPENAI_MODEL": "gpt-4o",
    }
    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table

    mock_openai_instance = MagicMock()
    mock_openai_instance.chat.completions.parse = mock_openai_parse
    _openai_stub.OpenAI = MagicMock(return_value=mock_openai_instance)

    tpv_path = os.path.join(
        os.path.dirname(__file__), "..", "src", "services", "tpv", "app.py"
    )
    spec = importlib.util.spec_from_file_location("tpv_app", tpv_path)
    tpv_mod = importlib.util.module_from_spec(spec)

    with patch.dict(os.environ, env):
        with patch("boto3.resource", return_value=mock_resource):
            with patch("market_pulse_common.get_secret", return_value="fake-key"):
                spec.loader.exec_module(tpv_mod)

    tpv_mod.table = mock_table
    tpv_mod.openai_client = mock_openai_instance
    return tpv_mod


# ---------------------------------------------------------------------------
# Scenario 1: /learned starts the interview, sends the first question
# ---------------------------------------------------------------------------

class TestStartInterview:
    def test_start_creates_session_and_notifies(self) -> None:
        table = MagicMock()
        first_question = _make_interview_response(message="Tell me about your kubernetes experience.")
        parse = MagicMock(return_value=_make_openai_completion(first_question))

        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod._start_interview("kubernetes", chat_id=42)

        table.put_item.assert_called_once()
        item = table.put_item.call_args.kwargs["Item"]
        assert item["skill"] == "kubernetes"
        assert item["chat_id"] == 42
        assert item["turn_count"] == 1
        assert item["turns"] == [{"role": "assistant", "content": first_question.message}]
        assert "ttl" in item

        mock_notify.assert_called_once()
        notify_args = mock_notify.call_args[0]
        assert notify_args[1] == 42
        assert "kubernetes" in notify_args[2]
        assert first_question.message in notify_args[2]

    def test_empty_skill_name_sends_error(self) -> None:
        table = MagicMock()
        parse = MagicMock()
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod.lambda_handler({"chat_id": 42, "command": "learned", "args": "  "}, None)

        parse.assert_not_called()
        table.put_item.assert_not_called()
        mock_notify.assert_called_once()
        assert "kubernetes" in mock_notify.call_args[0][2]

    def test_start_overwrites_existing_session(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {
            "Item": {
                "PK": "USER#test", "SK": "INTERVIEW#SESSION",
                "skill": "docker", "chat_id": 42,
                "turn_count": 3, "turns": [], "ttl": int(time.time()) + 600,
            }
        }
        first_q = _make_interview_response(message="What do you know about kubernetes?")
        parse = MagicMock(return_value=_make_openai_completion(first_q))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram"):
            mod.lambda_handler({"chat_id": 42, "command": "learned", "args": "kubernetes"}, None)

        item = table.put_item.call_args.kwargs["Item"]
        assert item["skill"] == "kubernetes"
        assert item["turn_count"] == 1


# ---------------------------------------------------------------------------
# Scenario 1 & 3: interview concludes naturally with a verdict
# ---------------------------------------------------------------------------

class TestConcludeInterview:
    def _active_session(self) -> dict:
        return {
            "PK": "USER#test", "SK": "INTERVIEW#SESSION",
            "skill": "kubernetes",
            "chat_id": 99,
            "turn_count": 3,
            "turns": [
                {"role": "assistant", "content": "Question 1?"},
                {"role": "user", "content": "Answer 1"},
                {"role": "assistant", "content": "Question 2?"},
            ],
            "ttl": int(time.time()) + 600,
        }

    def test_verdict_written_to_profile_on_conclusion(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {"Item": self._active_session()}

        verdict_resp = _make_interview_response(
            message="Verdict message", is_final=True, verdict="L3", justification="Good intermediate knowledge."
        )
        parse = MagicMock(return_value=_make_openai_completion(verdict_resp))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod.lambda_handler({"chat_id": 99, "text": "I've used kubernetes in prod"}, None)

        assert table.update_item.call_count == 2
        update_kwargs = table.update_item.call_args_list[-1].kwargs
        assert update_kwargs["Key"] == {"PK": "USER#test", "SK": "PROFILE#current"}
        entry = update_kwargs["ExpressionAttributeValues"][":entry"]
        assert entry["level"] == "L3"
        assert entry["verified"] is True
        assert entry["verified_at"] is not None
        assert entry["justification"] == "Good intermediate knowledge."

    def test_session_deleted_after_verdict(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {"Item": self._active_session()}

        verdict_resp = _make_interview_response(
            message="Done", is_final=True, verdict="L2", justification="Basic usage."
        )
        parse = MagicMock(return_value=_make_openai_completion(verdict_resp))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram"):
            mod.lambda_handler({"chat_id": 99, "text": "some answer"}, None)

        table.delete_item.assert_called_once_with(Key={"PK": "USER#test", "SK": "INTERVIEW#SESSION"})

    def test_verdict_l0_stored_honestly(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {"Item": self._active_session()}

        verdict_resp = _make_interview_response(
            message="L0 verdict", is_final=True, verdict="L0", justification="Only buzzwords, no depth."
        )
        parse = MagicMock(return_value=_make_openai_completion(verdict_resp))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod.lambda_handler({"chat_id": 99, "text": "kubernetes is a container orchestrator"}, None)

        update_kwargs = table.update_item.call_args.kwargs
        entry = update_kwargs["ExpressionAttributeValues"][":entry"]
        assert entry["level"] == "L0"
        assert entry["verified"] is True

        notify_text = mock_notify.call_args[0][2]
        assert "L0" in notify_text

    def test_session_updated_when_not_final(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {"Item": self._active_session()}

        follow_up = _make_interview_response(message="Can you explain pod networking?", is_final=False)
        parse = MagicMock(return_value=_make_openai_completion(follow_up))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod.lambda_handler({"chat_id": 99, "text": "I set up a cluster"}, None)

        table.update_item.assert_not_called()
        table.delete_item.assert_not_called()
        table.put_item.assert_called_once()

        item = table.put_item.call_args.kwargs["Item"]
        assert item["turn_count"] == 4
        assert {"role": "user", "content": "I set up a cluster"} in item["turns"]
        assert {"role": "assistant", "content": follow_up.message} in item["turns"]

        mock_notify.assert_called_once()
        assert mock_notify.call_args[0][2] == follow_up.message


# ---------------------------------------------------------------------------
# Scenario 2: force final at MAX_TURNS
# ---------------------------------------------------------------------------

class TestForceFinal:
    def test_force_final_flag_at_max_turns(self) -> None:
        table = MagicMock()
        session = {
            "PK": "USER#test", "SK": "INTERVIEW#SESSION",
            "skill": "docker", "chat_id": 7,
            "turn_count": 14,  # next exchange = turn 15 = MAX_TURNS
            "turns": [{"role": "assistant", "content": "q"}] * 14,
            "ttl": int(time.time()) + 600,
        }
        table.get_item.return_value = {"Item": session}

        forced_verdict = _make_interview_response(
            message="Final verdict forced", is_final=True, verdict="L2", justification="Enough info."
        )
        parse = MagicMock(return_value=_make_openai_completion(forced_verdict))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram"):
            mod.lambda_handler({"chat_id": 7, "text": "final answer"}, None)

        call_kwargs = parse.call_args.kwargs
        messages = call_kwargs["messages"]
        force_msg = next((m for m in messages if m["role"] == "system" and "maximum" in m["content"]), None)
        assert force_msg is not None, "force-final system message must be injected"

        assert table.update_item.call_count == 2
        entry = table.update_item.call_args_list[-1].kwargs["ExpressionAttributeValues"][":entry"]
        assert entry["level"] == "L2"


# ---------------------------------------------------------------------------
# Scenario 4: no active session — plain-text message is silently ignored
# ---------------------------------------------------------------------------

class TestNoActiveSession:
    def test_no_session_message_ignored(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {}  # item not found

        parse = MagicMock()
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            result = mod.lambda_handler({"chat_id": 42, "text": "hello"}, None)

        parse.assert_not_called()
        mock_notify.assert_not_called()
        assert result["statusCode"] == 200

    def test_expired_session_notifies_user(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {
            "Item": {
                "PK": "USER#test", "SK": "INTERVIEW#SESSION",
                "skill": "rust", "chat_id": 42,
                "turn_count": 1, "turns": [],
                "ttl": int(time.time()) - 60,  # expired
            }
        }

        parse = MagicMock()
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod.lambda_handler({"chat_id": 42, "text": "hello"}, None)

        parse.assert_not_called()
        mock_notify.assert_called_once()
        notify_text = mock_notify.call_args[0][2]
        assert "прострочена" in notify_text
        assert "/learned" in notify_text


# ---------------------------------------------------------------------------
# Telegram bot: /learned now routes to TpvInterviewFunction
# ---------------------------------------------------------------------------

def _import_bot_app(
    profile_fn: str = "profile-fn",
    tpv_fn: str = "tpv-fn",
    chat_id: str = "12345",
    secret: str = "secret",
) -> Any:
    env = {
        "USER_PK": "USER#test",
        "TELEGRAM_WEBHOOK_SECRET_PARAM": "/param",
        "TELEGRAM_CHAT_ID": chat_id,
        "PROFILE_COMMANDS_FUNCTION_NAME": profile_fn,
        "TPV_INTERVIEW_FUNCTION_NAME": tpv_fn,
    }
    with patch.dict(os.environ, env):
        with patch("market_pulse_common.get_secret", return_value=secret):
            with patch("boto3.client", return_value=MagicMock()):
                import importlib
                import src.bots.telegram.app as bot_mod
                importlib.reload(bot_mod)
    return bot_mod


# ---------------------------------------------------------------------------
# STR-178: stray-dash slug sanitization (Bug 1) + two-call DynamoDB fix (Bug 2)
# ---------------------------------------------------------------------------


class TestSlugSanitization:
    def test_stray_dash_prefix_stripped_before_interview_starts(self) -> None:
        """'/learned - gunicorn' must start an interview for 'gunicorn', not '--gunicorn'."""
        table = MagicMock()
        first_q = _make_interview_response(message="Tell me about gunicorn.")
        parse = MagicMock(return_value=_make_openai_completion(first_q))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram") as mock_notify:
            mod.lambda_handler({"chat_id": 42, "command": "learned", "args": "- gunicorn"}, None)

        item = table.put_item.call_args.kwargs["Item"]
        assert item["skill"] == "gunicorn"
        notify_text = mock_notify.call_args[0][2]
        assert "gunicorn" in notify_text
        assert "--gunicorn" not in notify_text

    def test_double_dash_prefix_stripped(self) -> None:
        table = MagicMock()
        parse = MagicMock(return_value=_make_openai_completion(
            _make_interview_response(message="Q?")
        ))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram"):
            mod.lambda_handler({"chat_id": 1, "command": "learned", "args": "-- gunicorn"}, None)

        item = table.put_item.call_args.kwargs["Item"]
        assert item["skill"] == "gunicorn"


    def test_parentheses_and_commas_stripped_from_slug(self) -> None:
        """'threads(mutex, queue)' must produce 'threads-mutex-queue', not 'threads(mutex,-queue)'."""
        table = MagicMock()
        parse = MagicMock(return_value=_make_openai_completion(
            _make_interview_response(message="Q?")
        ))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram"):
            mod.lambda_handler({"chat_id": 1, "command": "learned", "args": "threads(mutex, queue)"}, None)

        item = table.put_item.call_args.kwargs["Item"]
        assert item["skill"] == "threads-mutex-queue"

    def test_slug_no_leading_trailing_punctuation(self) -> None:
        from market_pulse_common import slugify
        assert slugify("(optional) typing") == "optional-typing"
        assert slugify("rust, go") == "rust-go"
        assert slugify("threads(mutex, queue)") == "threads-mutex-queue"



class TestVerdictWriteTwoUpdateCalls:
    """Bug 2: _write_verdict_to_profile must use two separate update_item calls."""

    def _active_session(self) -> dict:
        return {
            "PK": "USER#test", "SK": "INTERVIEW#SESSION",
            "skill": "gunicorn",
            "chat_id": 7,
            "turn_count": 3,
            "turns": [{"role": "assistant", "content": "Q?"}],
            "ttl": int(time.time()) + 600,
        }

    def test_verdict_write_uses_two_separate_update_item_calls(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {"Item": self._active_session()}

        verdict_resp = _make_interview_response(
            message="Done", is_final=True, verdict="L3", justification="Solid knowledge."
        )
        parse = MagicMock(return_value=_make_openai_completion(verdict_resp))
        mod = _import_tpv(table, parse)

        with patch.object(mod, "notify_telegram"):
            mod.lambda_handler({"chat_id": 7, "text": "I run it in prod"}, None)

        assert table.update_item.call_count == 2, (
            "Expected two update_item calls: one to ensure competency_matrix exists, "
            "one to write the nested skill entry"
        )
        first_call = table.update_item.call_args_list[0].kwargs
        second_call = table.update_item.call_args_list[1].kwargs

        # First call initialises the parent map
        assert "if_not_exists(competency_matrix" in first_call["UpdateExpression"]
        assert "#sk" not in first_call.get("ExpressionAttributeNames", {})

        # Second call writes only the nested entry
        assert "competency_matrix.#sk" in second_call["UpdateExpression"]
        assert "if_not_exists" not in second_call["UpdateExpression"]
        assert second_call["ExpressionAttributeNames"]["#sk"] == "gunicorn"
        entry = second_call["ExpressionAttributeValues"][":entry"]
        assert entry["level"] == "L3"
        assert entry["verified"] is True


class TestTelegramBotRouting:
    def test_learned_routes_to_tpv_not_profile(self) -> None:
        bot_mod = _import_bot_app()
        assert bot_mod.COMMAND_ROUTES["learned"] == "tpv-fn"
        assert bot_mod.COMMAND_ROUTES["profile"] == "profile-fn"
        assert bot_mod.COMMAND_ROUTES["set_profile"] == "profile-fn"

    def test_plain_text_dispatched_to_tpv_function(self) -> None:
        import json
        bot_mod = _import_bot_app(chat_id="55555", secret="sec", tpv_fn="tpv-lambda")
        bot_mod.telegram_webhook_secret = "sec"
        lambda_client = MagicMock()
        bot_mod.lambda_client = lambda_client

        event = {
            "headers": {"x-telegram-bot-api-secret-token": "sec"},
            "body": json.dumps({
                "message": {
                    "chat": {"id": 55555},
                    "text": "I know kubernetes very well",
                }
            }),
        }
        result = bot_mod.lambda_handler(event, None)

        assert result["statusCode"] == 200
        lambda_client.invoke.assert_called_once()
        invoke_kwargs = lambda_client.invoke.call_args.kwargs
        assert invoke_kwargs["FunctionName"] == "tpv-lambda"
        payload = json.loads(invoke_kwargs["Payload"])
        assert payload["chat_id"] == 55555
        assert payload["text"] == "I know kubernetes very well"
