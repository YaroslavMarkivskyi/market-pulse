import json
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import boto3
from market_pulse_common import (
    DYNAMODB_REQUEST_INTERVAL_SECONDS,
    DYNAMODB_RETRY_CONFIG,
    compute_market_gaps,
    get_learning_skills,
    get_secret,
    notify_telegram,
)
from openai import OpenAI

# Config is read from the environment (12-factor: config in env, not in code)
VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
USER_PK = os.environ["USER_PK"]
OPENAI_API_KEY_PARAM = os.environ["OPENAI_API_KEY_PARAM"]
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
NOTIFIER_FUNCTION_NAME = os.environ["NOTIFIER_FUNCTION_NAME"]

TOP_N = 5
WEEK = timedelta(days=7)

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
    "trends and skip that section and the focus-of-week section.\n\n"
    "If 'gap_analysis' is present in the JSON, add a final section:\n"
    "🧭 *Gap-аналіз* — 'critical_gaps' are hot market skills the engineer neither knows nor is "
    "learning yet (call these out directly, this is the priority). 'smart_focus' are hot market "
    "skills already in their learning list (praise this as good prioritization). If both lists in "
    "gap_analysis are empty, skip this section entirely."
)

dynamodb = boto3.resource("dynamodb", config=DYNAMODB_RETRY_CONFIG)
table = dynamodb.Table(VACANCIES_TABLE)
openai_client = OpenAI(api_key=get_secret(OPENAI_API_KEY_PARAM))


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


def get_profile_item() -> dict:
    """Fetch the full user profile item from DynamoDB."""
    response = table.get_item(Key={"PK": USER_PK, "SK": "PROFILE#current"})
    return response.get("Item", {})


def compute_gaps(profile: dict) -> tuple[set[str], set[str]]:
    """
    critical_gaps: hot skills where level < REQUIRED_LEVEL_MARKET (L3), including absent/unverified.
    smart_focus: subset of critical_gaps already in the active-learning range (L1–L2).
    """
    matrix = profile.get("competency_matrix", {})
    market_hot = set(profile.get("market_hot", []))

    critical_gaps = compute_market_gaps(matrix, market_hot)
    learning = get_learning_skills(matrix)
    smart_focus = critical_gaps & learning
    return critical_gaps, smart_focus


def generate_digest(
    foundation: list[tuple[str, int]],
    movers: list[tuple[str, int]],
    gap_analysis: tuple[set[str], set[str]] | None,
) -> str:
    """Ask the LLM to turn the raw stats into a Telegram-ready digest."""
    payload = {
        "foundation": [{"skill": slug, "mentions": count} for slug, count in foundation],
        "movers": [{"skill": slug, "growth": delta} for slug, delta in movers],
    }
    if gap_analysis is not None:
        critical_gaps, smart_focus = gap_analysis
        payload["gap_analysis"] = {
            "critical_gaps": sorted(critical_gaps),
            "smart_focus": sorted(smart_focus),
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
    """Fire-and-forget the digest through the shared Telegram notifier."""
    notify_telegram(NOTIFIER_FUNCTION_NAME, TELEGRAM_CHAT_ID, text, parse_mode="Markdown")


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

    profile = get_profile_item()
    matrix = profile.get("competency_matrix", {})
    # Only run gap-analysis once the user has set at least one skill
    gap_analysis = compute_gaps(profile) if matrix else None

    digest = generate_digest(foundation, movers, gap_analysis)
    send_telegram_message(digest)
    print("Weekly digest sent.")

    return {"statusCode": 200, "body": json.dumps("Digest sent")}
