import json
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import boto3
import requests
from botocore.config import Config
from openai import OpenAI

# Config is read from the environment (12-factor: config in env, not in code)
VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
OPENAI_API_KEY_PARAM = os.environ["OPENAI_API_KEY_PARAM"]
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
TELEGRAM_BOT_TOKEN_PARAM = os.environ["TELEGRAM_BOT_TOKEN_PARAM"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

TOP_N = 5
WEEK = timedelta(days=7)

# Paces scan pages to match the table's provisioned capacity (1 RCU)
DYNAMODB_REQUEST_INTERVAL_SECONDS = 1
DYNAMODB_RETRY_CONFIG = Config(retries={"max_attempts": 20, "mode": "adaptive"})

SYSTEM_INSTRUCTION = (
    "You are a mentor for a Middle/Senior Python engineer who is tracking market trends "
    "and developing their skill set. You are given JSON with this week's top skills mentioned in real "
    "DOU job vacancies ('foundation') and skills whose mentions grew the most vs. the prior week "
    "('movers') extracted from real vacancy postings.\n\n"
    "Write a short weekly market digest in Ukrainian, formatted for Telegram (legacy Markdown: "
    "*bold*, _italic_, no headers). Structure, in this order:\n"
    "🧱 *Фундамент (Топ-5)* — the baseline skills, one line, just a reminder they're core.\n"
    "🚀 *Висхідні тренди* — the movers, with brief context on why this matters.\n"
    "🎯 *Фокус тижня* — pick ONE specific technology from movers (prefer something new or niche, "
    "not something generic like Python/Docker) and give one concrete, actionable one-week learning "
    "task for it.\n\n"
    "Be concise and punchy, no fluff. If movers is empty, say there isn't enough data yet to see "
    "trends and skip that section and the focus-of-week section."
)

dynamodb = boto3.resource("dynamodb", config=DYNAMODB_RETRY_CONFIG)
table = dynamodb.Table(VACANCIES_TABLE)
ssm_client = boto3.client("ssm")


def get_secret(param_name: str) -> str:
    """Fetch a SecureString parameter value from SSM Parameter Store."""
    return ssm_client.get_parameter(Name=param_name, WithDecryption=True)["Parameter"]["Value"]


openai_client = OpenAI(api_key=get_secret(OPENAI_API_KEY_PARAM))
telegram_bot_token = get_secret(TELEGRAM_BOT_TOKEN_PARAM)


def scan_tag_counts(prefix: str) -> tuple[Counter, Counter]:
    """Count tag mentions (by slug) created in the last 7 and the prior 7 days."""
    now = datetime.now(timezone.utc)
    two_weeks_ago = now - 2 * WEEK

    this_week: Counter = Counter()
    last_week: Counter = Counter()

    scan_kwargs = {
        "FilterExpression": "begins_with(PK, :prefix) AND created_at >= :cutoff",
        "ExpressionAttributeValues": {
            ":prefix": f"{prefix}#",
            ":cutoff": two_weeks_ago.isoformat(),
        },
        "ProjectionExpression": "PK, created_at",
    }

    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get("Items", []):
            slug = item["PK"].split("#", 1)[1]
            created_at = datetime.fromisoformat(item["created_at"])
            if created_at >= now - WEEK:
                this_week[slug] += 1
            else:
                last_week[slug] += 1

        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
        time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)

    return this_week, last_week


def compute_foundation(this_week: Counter) -> list[tuple[str, int]]:
    """Top skills by raw count this week — the steady baseline."""
    return this_week.most_common(TOP_N)


def compute_movers(this_week: Counter, last_week: Counter) -> list[tuple[str, int]]:
    """Skills whose mention count grew the most vs. the prior week."""
    deltas = {slug: count - last_week.get(slug, 0) for slug, count in this_week.items()}
    rising = [(slug, delta) for slug, delta in deltas.items() if delta > 0]
    rising.sort(key=lambda pair: pair[1], reverse=True)
    return rising[:TOP_N]


def generate_digest(foundation: list[tuple[str, int]], movers: list[tuple[str, int]]) -> str:
    """Ask the LLM to turn the raw stats into a Telegram-ready digest."""
    payload = {
        "foundation": [{"skill": slug, "mentions": count} for slug, count in foundation],
        "movers": [{"skill": slug, "growth": delta} for slug, delta in movers],
    }
    completion = openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_INSTRUCTION},
            {"role": "user", "content": json.dumps(payload)},
        ],
    )
    return completion.choices[0].message.content


def send_telegram_message(text: str) -> None:
    """Deliver the digest to Telegram via the Bot API."""
    response = requests.post(
        f"https://api.telegram.org/bot{telegram_bot_token}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"},
        timeout=10,
    )
    response.raise_for_status()


def lambda_handler(event, context):
    print("Aggregating weekly skill trends...")
    this_week, last_week = scan_tag_counts("skill")

    if not this_week:
        message = "Ще замало даних для дайджесту цього тижня."
        print(message)
        send_telegram_message(message)
        return {"statusCode": 200, "body": json.dumps("No data yet")}

    foundation = compute_foundation(this_week)
    # Without any prior-week data, every skill trivially "grew from zero" —
    # that's a missing baseline, not a real trend, so report no movers instead.
    movers = compute_movers(this_week, last_week) if last_week else []

    digest = generate_digest(foundation, movers)
    send_telegram_message(digest)
    print("Weekly digest sent.")

    return {"statusCode": 200, "body": json.dumps("Digest sent")}
