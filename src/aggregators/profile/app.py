import json
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
from market_pulse_common import DYNAMODB_REQUEST_INTERVAL_SECONDS, DYNAMODB_RETRY_CONFIG, compute_market_gaps

VACANCIES_TABLE = os.environ["VACANCIES_TABLE"]
USER_PK = os.environ["USER_PK"]

HOT_THRESHOLD_PERCENT = 15
NICHE_THRESHOLD_PERCENT = 5
WEEK = timedelta(days=7)

dynamodb = boto3.resource("dynamodb", config=DYNAMODB_RETRY_CONFIG)
table = dynamodb.Table(VACANCIES_TABLE)


def scan_with_prefix(prefix: str, cutoff: datetime) -> list[dict]:
    """Scan all items whose PK has the given prefix and were created since cutoff."""
    items = []
    scan_kwargs = {
        "FilterExpression": "begins_with(PK, :prefix) AND created_at >= :cutoff",
        "ExpressionAttributeValues": {":prefix": f"{prefix}#", ":cutoff": cutoff.isoformat()},
        "ProjectionExpression": "PK, SK, created_at",
    }

    while True:
        response = table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))

        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
        time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)

    return items


def compute_skill_frequencies(week_ago: datetime) -> tuple[set[str], set[str]]:
    """Return (market_hot, market_niche) skill slugs based on this week's mention frequency."""
    vacancies_this_week = {
        item["SK"] for item in scan_with_prefix("source", week_ago) if item["SK"].startswith("vacancy#")
    }
    total_vacancies = len(vacancies_this_week)
    if total_vacancies == 0:
        return set(), set()

    skill_items = scan_with_prefix("skill", week_ago)
    mentions: dict[str, int] = {}
    for item in skill_items:
        slug = item["PK"].split("#", 1)[1]
        mentions[slug] = mentions.get(slug, 0) + 1

    market_hot = set()
    market_niche = set()
    for slug, count in mentions.items():
        frequency_percent = count / total_vacancies * 100
        if frequency_percent > HOT_THRESHOLD_PERCENT:
            market_hot.add(slug)
        elif frequency_percent < NICHE_THRESHOLD_PERCENT:
            market_niche.add(slug)

    return market_hot, market_niche


def get_profile_item() -> dict:
    """Fetch the full user profile item from DynamoDB."""
    response = table.get_item(Key={"PK": USER_PK, "SK": "PROFILE#current"})
    return response.get("Item", {})


def save_market_trends(market_hot: set[str], market_niche: set[str], market_hot_gaps: set[str]) -> None:
    """Upsert market_hot/market_niche/market_hot_gaps as top-level fields on the user profile item."""
    now = datetime.now(timezone.utc).isoformat()

    update_expression = "SET updated_at = :updated_at"
    expression_values: dict = {":updated_at": now}

    if market_hot:
        update_expression += ", market_hot = :market_hot"
        expression_values[":market_hot"] = market_hot
    if market_niche:
        update_expression += ", market_niche = :market_niche"
        expression_values[":market_niche"] = market_niche
    if market_hot_gaps:
        update_expression += ", market_hot_gaps = :market_hot_gaps"
        expression_values[":market_hot_gaps"] = market_hot_gaps

    table.update_item(
        Key={"PK": USER_PK, "SK": "PROFILE#current"},
        UpdateExpression=update_expression,
        ExpressionAttributeValues=expression_values,
    )


def lambda_handler(event, context):
    print("Aggregating weekly market trends...")
    week_ago = datetime.now(timezone.utc) - WEEK

    market_hot, market_niche = compute_skill_frequencies(week_ago)

    profile = get_profile_item()
    matrix = profile.get("competency_matrix", {})
    market_hot_gaps = compute_market_gaps(matrix, market_hot)

    save_market_trends(market_hot, market_niche, market_hot_gaps)

    print(f"market_hot={sorted(market_hot)} market_niche={sorted(market_niche)} market_hot_gaps={sorted(market_hot_gaps)}")
    return {"statusCode": 200, "body": json.dumps("Market trends updated")}
