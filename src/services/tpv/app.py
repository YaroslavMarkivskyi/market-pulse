"""TPV interview Lambda — handles /learned <skill> and free-text interview turns."""

import json
import os
import time
from datetime import datetime, timezone
from typing import Optional

import boto3
from market_pulse_common import SkillLevel, get_secret, make_skill_entry, notify_telegram, slugify
from openai import OpenAI
from pydantic import BaseModel, Field

VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
USER_PK = os.environ["USER_PK"]
NOTIFIER_FUNCTION_NAME = os.environ["NOTIFIER_FUNCTION_NAME"]
OPENAI_API_KEY_PARAM = os.environ["OPENAI_API_KEY_PARAM"]
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o")

SESSION_TTL_SECONDS = 3600  # 60 minutes (raised in STR-188 to cover proactive daily push)
MAX_TURNS = 15

_SESSION_KEY = {"PK": USER_PK, "SK": "INTERVIEW#SESSION"}
_PROFILE_KEY = {"PK": USER_PK, "SK": "PROFILE#current"}

_VALID_VERDICTS = {v.value for v in SkillLevel}

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(VACANCIES_TABLE)
openai_client = OpenAI(api_key=get_secret(OPENAI_API_KEY_PARAM))


def _build_system_prompt(skill: str) -> str:
    return (
        f"You are a rigorous technical interviewer assessing a developer's real proficiency in {skill}.\n"
        "Determine their true skill level through open-ended questions — never multiple choice.\n\n"
        "Proficiency scale:\n"
        "L0 — no real exposure (knows the name, nothing else)\n"
        "L1 — aware / actively learning (tutorials, side reading only)\n"
        "L2 — basic (toy/pet projects, understands fundamentals)\n"
        "L3 — intermediate (professional use, explains trade-offs)\n"
        "L4 — advanced (deep knowledge, architectural decisions in production)\n"
        "L5 — expert (significant production experience, mentors others, contributes to ecosystem)\n"
        "L6 — principal / thought leader (defines best practices, widely recognized)\n\n"
        "Rules:\n"
        "- Ask ONE open-ended question at a time. Probe deeper when answers are vague or buzzword-heavy.\n"
        "- Set is_final=true only when you have enough signal to assign a level confidently.\n"
        "- Be honest: if the developer clearly lacks real understanding, assign L0 or L1. Do NOT soften.\n"
        "- When is_final=true, verdict must be exactly one of: L0 L1 L2 L3 L4 L5 L6.\n"
        "- justification must be 1-2 sentences explaining why that level was chosen.\n"
        "- All messages to the user must be in Ukrainian.\n"
    )


class InterviewResponse(BaseModel):
    message: str = Field(description="Message to show the user — a question or a verdict message in Ukrainian")
    is_final: bool = Field(description="True when you have enough signal and the interview is concluded")
    verdict: Optional[str] = Field(
        default=None,
        description="Proficiency level: L0, L1, L2, L3, L4, L5, or L6 — set only when is_final=true",
    )
    justification: Optional[str] = Field(
        default=None,
        description="1-2 sentences explaining the verdict — set only when is_final=true",
    )


def _call_llm(skill: str, turns: list[dict], force_final: bool = False) -> InterviewResponse:
    messages: list[dict] = [{"role": "system", "content": _build_system_prompt(skill)}]
    messages.extend(turns)
    if force_final:
        messages.append({
            "role": "system",
            "content": (
                "The interview has reached the maximum number of exchanges. "
                "You MUST now provide your final assessment. "
                "Set is_final=true and provide verdict and justification based on everything gathered."
            ),
        })
    completion = openai_client.chat.completions.parse(
        model=OPENAI_MODEL,
        messages=messages,
        response_format=InterviewResponse,
    )
    return completion.choices[0].message.parsed


def _now_epoch() -> int:
    return int(time.time())


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save_session(skill: str, chat_id: int, turn_count: int, turns: list[dict]) -> None:
    table.put_item(
        Item={
            **_SESSION_KEY,
            "skill": skill,
            "chat_id": chat_id,
            "turn_count": turn_count,
            "turns": turns,
            "ttl": _now_epoch() + SESSION_TTL_SECONDS,
        }
    )


def _delete_session() -> None:
    table.delete_item(Key=_SESSION_KEY)


_SESSION_EXPIRED = object()  # sentinel: item existed but TTL has passed


def _load_session() -> Optional[dict]:
    response = table.get_item(Key=_SESSION_KEY)
    item = response.get("Item")
    if item is None:
        return None
    # Guard against items not yet purged after TTL expiry
    if item.get("ttl", 0) < _now_epoch():
        return _SESSION_EXPIRED  # type: ignore[return-value]
    return item


def _write_verdict_to_profile(skill: str, verdict: str, justification: Optional[str]) -> None:
    level = SkillLevel(verdict)
    entry = make_skill_entry(level, verified=True, verified_at=_now_iso())
    if justification:
        entry["justification"] = justification

    table.update_item(
        Key=_PROFILE_KEY,
        UpdateExpression="SET competency_matrix = if_not_exists(competency_matrix, :empty)",
        ExpressionAttributeValues={":empty": {}},
    )
    table.update_item(
        Key=_PROFILE_KEY,
        UpdateExpression="SET competency_matrix.#sk = :entry",
        ExpressionAttributeNames={"#sk": skill},
        ExpressionAttributeValues={":entry": entry},
    )


def _start_interview(skill: str, chat_id: int) -> None:
    response = _call_llm(skill, [])
    turns = [{"role": "assistant", "content": response.message}]
    _save_session(skill, chat_id, turn_count=1, turns=turns)
    notify_telegram(
        NOTIFIER_FUNCTION_NAME,
        chat_id,
        f"🎙 Починаємо інтерв'ю по *{skill}*.\n\n{response.message}",
        parse_mode="Markdown",
    )


def _continue_interview(session: dict, user_message: str) -> None:
    skill: str = session["skill"]
    chat_id: int = session["chat_id"]
    turn_count: int = session["turn_count"]
    turns: list[dict] = list(session.get("turns", []))

    turns.append({"role": "user", "content": user_message})
    new_turn_count = turn_count + 1
    force_final = new_turn_count >= MAX_TURNS

    response = _call_llm(skill, turns, force_final=force_final)
    turns.append({"role": "assistant", "content": response.message})

    verdict = response.verdict
    if response.is_final and verdict in _VALID_VERDICTS:
        _write_verdict_to_profile(skill, verdict, response.justification)
        _delete_session()
        notify_telegram(
            NOTIFIER_FUNCTION_NAME,
            chat_id,
            f"✅ Рівень по *{skill}*: *{verdict}*\n\n{response.justification or ''}",
            parse_mode="Markdown",
        )
    else:
        _save_session(skill, chat_id, new_turn_count, turns)
        notify_telegram(NOTIFIER_FUNCTION_NAME, chat_id, response.message)


def lambda_handler(event: dict, context: object) -> dict:
    """Expected events:
    - {"chat_id": int, "command": "learned", "args": "<skill_name>"}  — start interview
    - {"chat_id": int, "text": "<user reply>"}                        — continue interview
    """
    chat_id: int = event["chat_id"]
    command: Optional[str] = event.get("command")

    if command == "learned":
        skill = slugify(event.get("args", ""))
        if not skill:
            notify_telegram(NOTIFIER_FUNCTION_NAME, chat_id, "Вкажи назву навички: /learned kubernetes")
        else:
            _start_interview(skill, chat_id)
    else:
        user_message = event.get("text", "").strip()
        if user_message:
            session = _load_session()
            if session is _SESSION_EXPIRED:
                print(f"[tpv] session expired for chat_id={chat_id}, notifying user")
                notify_telegram(
                    NOTIFIER_FUNCTION_NAME,
                    chat_id,
                    "Сесія інтерв'ю прострочена (60 хв без відповіді). Почни заново: /learned <навичка>",
                )
            elif session is not None:
                _continue_interview(session, user_message)

    return {"statusCode": 200, "body": json.dumps("OK")}
