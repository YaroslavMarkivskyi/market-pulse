"""Daily proactive interview push — fires at 21:00 Kyiv time every day (STR-188).

Picks a random skill (50/50 from critical_gaps or the full competency_matrix)
and starts a TPV interview session by invoking TpvInterviewFunction, reusing the
same interview-start logic as /learned.
"""

import json
import os
import random
import time
from typing import Optional

import boto3
from market_pulse_common import compute_market_gaps

VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
USER_PK = os.environ["USER_PK"]
TELEGRAM_CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"])
TPV_INTERVIEW_FUNCTION_NAME = os.environ["TPV_INTERVIEW_FUNCTION_NAME"]

_PROFILE_KEY = {"PK": USER_PK, "SK": "PROFILE#current"}
_SESSION_KEY = {"PK": USER_PK, "SK": "INTERVIEW#SESSION"}

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(VACANCIES_TABLE)
lambda_client = boto3.client("lambda")


def _load_profile() -> dict:
    response = table.get_item(Key=_PROFILE_KEY)
    return response.get("Item", {})


def _has_active_session() -> bool:
    response = table.get_item(Key=_SESSION_KEY)
    item = response.get("Item")
    if item is None:
        return False
    return item.get("ttl", 0) >= int(time.time())


def _pick_skill(profile: dict) -> Optional[str]:
    matrix: dict = profile.get("competency_matrix", {})
    market_hot: set[str] = set(profile.get("market_hot", []))

    pool_a: list[str] = sorted(compute_market_gaps(matrix, market_hot))  # critical gaps
    pool_b: list[str] = sorted(matrix.keys())                             # all known skills

    if not pool_a and not pool_b:
        return None

    # 50/50 selection; fall back to the other pool if the chosen one is empty
    if random.random() < 0.5:
        chosen, fallback = pool_a, pool_b
    else:
        chosen, fallback = pool_b, pool_a

    if not chosen:
        chosen = fallback

    return random.choice(chosen)


def lambda_handler(event: dict, context: object) -> dict:
    if _has_active_session():
        print(f"[daily-push] active session exists for {USER_PK} — skipping today's push")
        return {"statusCode": 200, "body": json.dumps("skipped: active session")}

    profile = _load_profile()
    skill = _pick_skill(profile)

    if skill is None:
        print(f"[daily-push] no skills or gaps for {USER_PK} — nothing to send today")
        return {"statusCode": 200, "body": json.dumps("skipped: empty profile")}

    print(f"[daily-push] starting interview for skill='{skill}' chat_id={TELEGRAM_CHAT_ID}")
    lambda_client.invoke(
        FunctionName=TPV_INTERVIEW_FUNCTION_NAME,
        InvocationType="Event",
        Payload=json.dumps({"chat_id": TELEGRAM_CHAT_ID, "command": "learned", "args": skill}),
    )

    return {"statusCode": 200, "body": json.dumps(f"started: {skill}")}
