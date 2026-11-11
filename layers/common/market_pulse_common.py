"""
market_pulse_common — shared utilities for the MarketPulse Lambda stack.

Competency-matrix item shape (DynamoDB, SK="PROFILE#current"):
{
    "PK":  "USER#yaroslav",
    "SK":  "PROFILE#current",
    "competency_matrix": {
        "python":    {"level": "L5", "verified": false, "verified_at": null},
        "aws":       {"level": "L4", "verified": false, "verified_at": null},
        "langgraph": {"level": "L1", "verified": false, "verified_at": null}
    },
    "market_hot":   ["docker", "kubernetes"],
    "market_niche": ["rust", "erlang"],
    "updated_at":   "2024-01-15T10:00:00+00:00"
}

SkillLevel scale:
  L0 — no exposure       L3 — intermediate
  L1 — aware / learning  L4 — advanced
  L2 — basic             L5 — expert (assigned by /set_profile expert:)
                         L6 — principal / thought leader
"""

import json
from decimal import Decimal
from enum import Enum
from typing import Optional

import boto3
from botocore.config import Config

# Paces DynamoDB scan/write loops to match the table's provisioned capacity (1 RCU / 1 WCU)
DYNAMODB_REQUEST_INTERVAL_SECONDS = 1

# Multiple stream-triggered or concurrent invocations can write to the table at once, so
# retry generously (adaptive mode backs off based on observed throttling) instead of giving
# up after boto3's default handful of attempts.
DYNAMODB_RETRY_CONFIG = Config(retries={"max_attempts": 20, "mode": "adaptive"})

class SkillLevel(str, Enum):
    """Proficiency level for a skill entry in the competency matrix."""

    L0 = "L0"  # No exposure
    L1 = "L1"  # Aware / actively learning
    L2 = "L2"  # Basic proficiency
    L3 = "L3"  # Intermediate
    L4 = "L4"  # Advanced
    L5 = "L5"  # Expert (default for /set_profile expert:)
    L6 = "L6"  # Principal / thought leader


# Minimum level considered "expert" for gap-analysis purposes
_EXPERT_THRESHOLD = SkillLevel.L4

# Minimum level required to be considered "not a market gap" for a hot skill.
# Both MarketDataAggregatorFunction and WeeklyDigestFunction must read from this constant.
REQUIRED_LEVEL_MARKET = SkillLevel.L3

# Level assigned by /set_profile expert: and /learned
LEVEL_EXPERT = SkillLevel.L5
# Level assigned by /set_profile learning:
LEVEL_LEARNING = SkillLevel.L1


def make_skill_entry(
    level: SkillLevel,
    verified: bool = False,
    verified_at: Optional[str] = None,
) -> dict:
    """Return a new skill-entry dict suitable for writing to DynamoDB."""
    return {"level": level.value, "verified": verified, "verified_at": verified_at}


def is_expert_skill(entry: dict) -> bool:
    """True when the skill's level is at or above the expert threshold (>= L4)."""
    return entry.get("level", SkillLevel.L0.value) >= _EXPERT_THRESHOLD.value


def is_learning_skill(entry: dict) -> bool:
    """True when the skill is in the active-learning range (L1 <= level < L4)."""
    level = entry.get("level", SkillLevel.L0.value)
    return SkillLevel.L1.value <= level < _EXPERT_THRESHOLD.value


def get_expert_skills(competency_matrix: dict) -> set[str]:
    """Return slugs of all skills with level >= L4 from the competency matrix."""
    return {slug for slug, entry in competency_matrix.items() if is_expert_skill(entry)}


def get_learning_skills(competency_matrix: dict) -> set[str]:
    """Return slugs of all skills with L1 <= level < L4 from the competency matrix."""
    return {slug for slug, entry in competency_matrix.items() if is_learning_skill(entry)}


def compute_market_gaps(
    competency_matrix: dict,
    market_hot: set[str],
    required_level: SkillLevel = REQUIRED_LEVEL_MARKET,
) -> set[str]:
    """Return market_hot skills where the user's level is below required_level (or skill is absent)."""
    gaps = set()
    for slug in market_hot:
        entry = competency_matrix.get(slug, {})
        level = entry.get("level", SkillLevel.L0.value)
        if level < required_level.value:
            gaps.add(slug)
    return gaps


_ssm_client = boto3.client("ssm")
_lambda_client = boto3.client("lambda")


def get_secret(param_name: str) -> str:
    """Fetch a SecureString parameter value from SSM Parameter Store."""
    return _ssm_client.get_parameter(Name=param_name, WithDecryption=True)["Parameter"]["Value"]


def slugify(value: str) -> str:
    """Convert a name into a key-safe slug for use in a partition key (lowercase, hyphenated)."""
    import re
    # Replace punctuation (anything not alphanumeric, space, or hyphen) with a space so
    # adjacent words separated only by punctuation (e.g. "foo(bar)") get a separator.
    spaced = re.sub(r"[^\w\s-]", " ", value.lower())
    return re.sub(r"[-\s]+", "-", spaced).strip("-")


def _json_default(obj: object) -> int | float | str:
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def notify_telegram(
    notifier_function_name: str,
    chat_id,
    text: str,
    parse_mode: str | None = None,
    message_thread_id: int | None = None,
) -> None:
    """Fire-and-forget a Telegram message through the shared notifier lambda."""
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id

    _lambda_client.invoke(
        FunctionName=notifier_function_name,
        InvocationType="Event",
        Payload=json.dumps(payload, default=_json_default),
    )
