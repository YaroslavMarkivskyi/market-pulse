"""
One-time migration: Phase 1 binary expert/learning lists → Phase 2 skill→level map.

Data shape before (Phase 1):
    competency_matrix: {
        "expert":   ["python", "aws"],
        "learning": ["langgraph"]
    }

Data shape after (Phase 2):
    competency_matrix: {
        "python":    {"level": "L4", "verified": false, "verified_at": null},
        "aws":       {"level": "L4", "verified": false, "verified_at": null},
        "langgraph": {"level": "L1", "verified": false, "verified_at": null}
    }

Level assignments:
    expert list  → L4 (advanced, placeholder — user verifies via /learned)
    learning list → L1 (aware / actively learning)

Idempotency:
    Skills that already have a new-format entry (dict with "level") are never
    overwritten regardless of whether the entry was written by a previous
    migration run or by /set_profile / /learned.

Backup & rollback:
    Before writing any changes, the pre-migration item is copied to
    SK="PROFILE#backup_v1" (conditional — never overwrites an existing backup).

    Rollback procedure:
        1. Fetch the backup:
               aws dynamodb get-item \
                   --table-name market_pulse_vacancies \
                   --key '{"PK": {"S": "USER#yaroslav"}, "SK": {"S": "PROFILE#backup_v1"}}'
        2. Restore it to SK=PROFILE#current:
               aws dynamodb put-item \
                   --table-name market_pulse_vacancies \
                   --item '<backup item JSON with SK changed to "PROFILE#current">'
        3. Optionally delete the backup key when satisfied the rollback is stable.

Usage (standalone):
    VACANCIES_TABLE=market_pulse_vacancies python migrations/migrate_v1_to_v2.py
    VACANCIES_TABLE=market_pulse_vacancies python migrations/migrate_v1_to_v2.py --dry-run

Usage (Lambda):
    Invoke MigrateV1ToV2Function with payload {} or {"dry_run": true}.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import Any

import boto3
from botocore.exceptions import ClientError

# Support running as a standalone script without an installed layer
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "layers", "common"))

from market_pulse_common import (
    DYNAMODB_REQUEST_INTERVAL_SECONDS,
    DYNAMODB_RETRY_CONFIG,
    SkillLevel,
    make_skill_entry,
)

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

PROFILE_SK = "PROFILE#current"
BACKUP_SK = "PROFILE#backup_v1"

# Migration placeholder levels (not the same as LEVEL_EXPERT which is L5)
_MIGRATION_LEVEL_EXPERT = SkillLevel.L4
_MIGRATION_LEVEL_LEARNING = SkillLevel.L1


# ---------------------------------------------------------------------------
# Detection helpers
# ---------------------------------------------------------------------------

def _is_collection(value: Any) -> bool:
    """True when value is a list or set — i.e. the old Phase 1 format."""
    return isinstance(value, (list, set, frozenset))


def needs_migration(competency_matrix: dict) -> bool:
    """Return True when the matrix still has old-format expert/learning list keys."""
    return _is_collection(competency_matrix.get("expert")) or _is_collection(
        competency_matrix.get("learning")
    )


# ---------------------------------------------------------------------------
# Core migration logic
# ---------------------------------------------------------------------------

def build_new_entries(competency_matrix: dict, already_present: set[str]) -> dict[str, dict]:
    """
    Derive new-format skill entries from old expert/learning lists.

    Skips any slug already in already_present (idempotent — never overwrites).
    """
    new_entries: dict[str, dict] = {}

    for slug in competency_matrix.get("expert") or []:
        if slug not in already_present:
            new_entries[slug] = make_skill_entry(_MIGRATION_LEVEL_EXPERT)

    for slug in competency_matrix.get("learning") or []:
        if slug not in already_present and slug not in new_entries:
            new_entries[slug] = make_skill_entry(_MIGRATION_LEVEL_LEARNING)

    return new_entries


def migrate_item(table: Any, item: dict, dry_run: bool = False) -> bool:
    """
    Migrate one profile item in place. Returns True when migration was applied.

    Steps:
      1. Check whether old-format keys are present — if not, skip.
      2. Write backup (conditional — no-op if backup already exists).
      3. Replace competency_matrix with the merged new-format map.
    """
    pk: str = item["PK"]
    matrix: dict = item.get("competency_matrix") or {}

    if not needs_migration(matrix):
        logger.info("%s: already migrated, skipping", pk)
        return False

    # Collect new-format entries that are already present
    existing_new_format: dict[str, dict] = {
        slug: entry
        for slug, entry in matrix.items()
        if isinstance(entry, dict) and "level" in entry
    }

    new_entries = build_new_entries(matrix, set(existing_new_format))

    if not new_entries:
        logger.info("%s: nothing to migrate (all skills already present)", pk)
        return False

    if dry_run:
        logger.info("%s: [dry-run] would add entries: %s", pk, list(new_entries))
        return True

    _write_backup(table, item)
    _apply_migration(table, pk, existing_new_format, new_entries)
    logger.info("%s: migrated %d skill(s)", pk, len(new_entries))
    return True


def _write_backup(table: Any, item: dict) -> None:
    """Conditionally write a backup of the pre-migration item."""
    pk: str = item["PK"]
    backup_item = {**item, "SK": BACKUP_SK}
    try:
        table.put_item(
            Item=backup_item,
            ConditionExpression="attribute_not_exists(PK) AND attribute_not_exists(SK)",
        )
        logger.info("%s: backup written to %s", pk, BACKUP_SK)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("%s: backup already exists, leaving it intact", pk)
        else:
            raise


def _apply_migration(
    table: Any,
    pk: str,
    existing_new_format: dict,
    new_entries: dict,
) -> None:
    """Overwrite competency_matrix with merged skill→level entries, dropping list keys."""
    merged = {**existing_new_format, **new_entries}
    table.update_item(
        Key={"PK": pk, "SK": PROFILE_SK},
        UpdateExpression="SET competency_matrix = :matrix",
        ExpressionAttributeValues={":matrix": merged},
    )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def run_migration(table_name: str, dry_run: bool = False) -> dict[str, int]:
    """
    Scan the table for all PROFILE#current items and migrate each one.

    Returns a summary dict with keys: scanned, migrated, skipped.
    """
    dynamodb = boto3.resource("dynamodb", config=DYNAMODB_RETRY_CONFIG)
    table = dynamodb.Table(table_name)

    counts: dict[str, int] = {"scanned": 0, "migrated": 0, "skipped": 0}
    scan_kwargs: dict = {
        "FilterExpression": "SK = :sk",
        "ExpressionAttributeValues": {":sk": PROFILE_SK},
    }

    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get("Items", []):
            counts["scanned"] += 1
            if migrate_item(table, item, dry_run=dry_run):
                counts["migrated"] += 1
                if not dry_run:
                    time.sleep(DYNAMODB_REQUEST_INTERVAL_SECONDS)
            else:
                counts["skipped"] += 1

        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key

    return counts


def lambda_handler(event: dict, context: object) -> dict:
    """Lambda entry point — invoke manually once to execute the migration."""
    table_name = os.environ["VACANCIES_TABLE"]
    dry_run: bool = bool(event.get("dry_run", False))
    counts = run_migration(table_name, dry_run=dry_run)
    logger.info("Migration finished: %s", counts)
    return {"statusCode": 200, "body": counts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Migrate Phase 1 binary expert/learning lists to Phase 2 skill→level entries."
    )
    parser.add_argument("--dry-run", action="store_true", help="Log changes without writing to DynamoDB")
    parser.add_argument(
        "--table",
        default=os.environ.get("VACANCIES_TABLE", "market_pulse_vacancies"),
        help="DynamoDB table name (default: $VACANCIES_TABLE or market_pulse_vacancies)",
    )
    args = parser.parse_args()
    result = run_migration(args.table, dry_run=args.dry_run)
    print(result)
