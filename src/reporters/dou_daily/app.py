"""Daily DOU vacancy digest Lambda — fires at 22:00 Kyiv time each day."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Attr, Key
from market_pulse_common import DYNAMODB_REQUEST_INTERVAL_SECONDS, DYNAMODB_RETRY_CONFIG, notify_telegram

VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
TELEGRAM_GROUP_CHAT_ID = os.environ["TELEGRAM_GROUP_CHAT_ID"]
# Optional topic id inside a forum supergroup; empty means the group's General thread.
TELEGRAM_GROUP_THREAD_ID = int(os.environ["TELEGRAM_GROUP_THREAD_ID"]) if os.environ.get("TELEGRAM_GROUP_THREAD_ID") else None
NOTIFIER_FUNCTION_NAME = os.environ["NOTIFIER_FUNCTION_NAME"]

KYIV_TZ = ZoneInfo("Europe/Kyiv")
TELEGRAM_MAX_CHARS = 4096
SOURCE = "dou"
MAX_STACK_SKILLS = 5

dynamodb = boto3.resource("dynamodb", config=DYNAMODB_RETRY_CONFIG)
table = dynamodb.Table(VACANCIES_TABLE)


def previous_kyiv_day_window() -> tuple[str, str]:
    """Return (start_iso, end_iso) UTC ISO timestamps bracketing yesterday's Kyiv calendar day.

    The digest runs in the morning, so it covers the day that just ended.
    """
    now_kyiv = datetime.now(KYIV_TZ)
    end_kyiv = now_kyiv.replace(hour=0, minute=0, second=0, microsecond=0)
    start_kyiv = end_kyiv - timedelta(days=1)
    return (
        start_kyiv.astimezone(timezone.utc).isoformat(),
        end_kyiv.astimezone(timezone.utc).isoformat(),
    )


def fetch_todays_vacancies() -> list[dict]:
    """Return all DOU vacancies whose created_at falls within today's Kyiv calendar day."""
    start_utc, end_utc = previous_kyiv_day_window()

    vacancies: list[dict] = []
    query_kwargs: dict = {
        "KeyConditionExpression": (
            Key("PK").eq(f"source#{SOURCE}") & Key("SK").begins_with("vacancy#")
        ),
        "FilterExpression": Attr("created_at").gte(start_utc) & Attr("created_at").lt(end_utc),
    }

    while True:
        response = table.query(**query_kwargs)
        vacancies.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        query_kwargs["ExclusiveStartKey"] = last_key
        time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)

    return vacancies


def build_summary(vacancy: dict) -> str:
    """Build a one-line summary from existing VacancyAnalysis fields — no LLM call."""
    if vacancy.get("status") != "PROCESSED":
        return "_(аналіз очікується)_"

    seniority: str = vacancy.get("seniority", "")
    english: str = vacancy.get("english_level", "")
    skills: list[str] = vacancy.get("skills", [])

    parts: list[str] = []
    if seniority:
        parts.append(seniority)
    if english and english.lower() != "not specified":
        parts.append(f"English {english}")
    if skills:
        parts.append(f"стек: {', '.join(skills[:MAX_STACK_SKILLS])}")

    return ", ".join(parts) if parts else "_(деталі відсутні)_"


def format_entry(index: int, vacancy: dict) -> str:
    """Format a single vacancy as a numbered Telegram block."""
    title = vacancy.get("title", "Без назви")
    # Strip tracking query params (e.g. ?utm_source=jobsrss) — the underscore in
    # "utm_source" is parsed as a Markdown italic marker by Telegram, and an odd
    # number of vacancies in one message leaves one unmatched, causing the whole
    # sendMessage call to fail with "can't parse entities" (see STR-190).
    url = vacancy.get("url", "").split("?")[0]
    summary = build_summary(vacancy)
    return f"{index}. *{title}*\n{summary}\n🔗 {url}"


def build_messages(vacancies: list[dict], date_label: str) -> list[str]:
    """
    Assemble the digest into ≤4096-char Telegram messages, never splitting mid-vacancy.
    """
    header = f"📋 *Дайджест DOU-вакансій за {date_label}* ({len(vacancies)} вакансій)\n"
    entries = [format_entry(i + 1, v) for i, v in enumerate(vacancies)]

    messages: list[str] = []
    current = header
    for entry in entries:
        block = "\n\n" + entry
        if len(current) + len(block) > TELEGRAM_MAX_CHARS:
            messages.append(current.strip())
            current = entry
        else:
            current += block

    if current.strip():
        messages.append(current.strip())

    return messages


def lambda_handler(event: dict, context: object) -> dict:
    print("Starting daily DOU vacancy digest...")

    vacancies = fetch_todays_vacancies()

    if not vacancies:
        print("No DOU vacancies scraped today — skipping digest.")
        return {"statusCode": 200, "body": json.dumps("No vacancies today")}

    date_label = (datetime.now(KYIV_TZ) - timedelta(days=1)).strftime("%d.%m.%Y")
    messages = build_messages(vacancies, date_label)

    for msg in messages:
        notify_telegram(
            NOTIFIER_FUNCTION_NAME,
            TELEGRAM_GROUP_CHAT_ID,
            msg,
            parse_mode="Markdown",
            message_thread_id=TELEGRAM_GROUP_THREAD_ID,
        )

    print(f"Daily digest sent: {len(vacancies)} vacancies in {len(messages)} message(s).")
    return {"statusCode": 200, "body": json.dumps(f"Digest sent: {len(vacancies)} vacancies")}
