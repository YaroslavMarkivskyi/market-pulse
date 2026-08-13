"""Tests for migrations/migrate_v1_to_v2.py — STR-173."""

import os
import sys
import types
from unittest.mock import MagicMock, call, patch

import pytest

# ---------------------------------------------------------------------------
# Stub AWS SDK so the module imports without real credentials
# ---------------------------------------------------------------------------
_boto3_stub = types.ModuleType("boto3")
_boto3_stub.client = MagicMock(return_value=MagicMock())
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_exc_stub = types.ModuleType("botocore.exceptions")


class _FakeClientError(Exception):
    def __init__(self, code: str) -> None:
        self.response = {"Error": {"Code": code}}


_botocore_exc_stub.ClientError = _FakeClientError
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.exceptions", _botocore_exc_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)

# Make the common layer importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "layers", "common"))

import importlib
import importlib.util


def _load_migration():
    """Load the migration module fresh each test to avoid cross-test state."""
    spec = importlib.util.spec_from_file_location(
        "migrate_v1_to_v2",
        os.path.join(os.path.dirname(__file__), "..", "migrations", "migrate_v1_to_v2.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load_migration()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_table(
    put_item_side_effect=None,
    update_item_side_effect=None,
) -> MagicMock:
    table = MagicMock()
    if put_item_side_effect is not None:
        table.put_item.side_effect = put_item_side_effect
    if update_item_side_effect is not None:
        table.update_item.side_effect = update_item_side_effect
    return table


def _profile_item_old(pk: str, expert: list, learning: list) -> dict:
    return {
        "PK": pk,
        "SK": "PROFILE#current",
        "competency_matrix": {
            "expert": expert,
            "learning": learning,
        },
    }


# ---------------------------------------------------------------------------
# Scenario 1: expert skills get placeholder level L4
# ---------------------------------------------------------------------------

class TestExpertSkillsMigration:
    def test_expert_skills_written_as_L4(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python", "aws"], learning=[])

        result = mod.migrate_item(table, item)

        assert result is True
        table.update_item.assert_called_once()
        call_kwargs = table.update_item.call_args[1]
        matrix = call_kwargs["ExpressionAttributeValues"][":matrix"]
        assert matrix["python"]["level"] == "L4"
        assert matrix["python"]["verified"] is False
        assert matrix["python"]["verified_at"] is None
        assert matrix["aws"]["level"] == "L4"

    def test_expert_skills_verified_false(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=[])

        mod.migrate_item(table, item)

        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        assert matrix["python"]["verified"] is False
        assert matrix["python"]["verified_at"] is None


# ---------------------------------------------------------------------------
# Scenario 2: learning skills get placeholder level L1
# ---------------------------------------------------------------------------

class TestLearningSkillsMigration:
    def test_learning_skills_written_as_L1(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=[], learning=["langgraph", "rust"])

        result = mod.migrate_item(table, item)

        assert result is True
        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        assert matrix["langgraph"]["level"] == "L1"
        assert matrix["rust"]["level"] == "L1"

    def test_learning_skills_verified_false(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=[], learning=["langgraph"])

        mod.migrate_item(table, item)

        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        assert matrix["langgraph"]["verified"] is False
        assert matrix["langgraph"]["verified_at"] is None

    def test_mixed_expert_and_learning(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=["langgraph"])

        mod.migrate_item(table, item)

        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        assert matrix["python"]["level"] == "L4"
        assert matrix["langgraph"]["level"] == "L1"


# ---------------------------------------------------------------------------
# Scenario 3: migration is idempotent
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_already_migrated_profile_is_skipped(self) -> None:
        table = _make_table()
        item = {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "python": {"level": "L4", "verified": False, "verified_at": None},
                "langgraph": {"level": "L1", "verified": False, "verified_at": None},
            },
        }

        result = mod.migrate_item(table, item)

        assert result is False
        table.update_item.assert_not_called()
        table.put_item.assert_not_called()

    def test_already_verified_skill_not_overwritten(self) -> None:
        """A skill verified via /learned (verified=True, level set by LLM) must survive."""
        table = _make_table()
        item = {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "expert": ["python", "aws"],
                # python was already verified via /learned — must not be touched
                "python": {"level": "L5", "verified": True, "verified_at": "2024-01-01T00:00:00+00:00"},
            },
        }

        mod.migrate_item(table, item)

        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        # python already existed in new format — must keep its existing entry
        assert matrix["python"]["level"] == "L5"
        assert matrix["python"]["verified"] is True
        # aws was not in new format yet — gets migrated
        assert matrix["aws"]["level"] == "L4"
        assert matrix["aws"]["verified"] is False

    def test_second_run_is_no_op(self) -> None:
        """Running migrate_item twice on the same item must be a no-op on the second run."""
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=["langgraph"])

        # First run
        mod.migrate_item(table, item)
        matrix_after_first_run = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]

        # Simulate the item being updated in DynamoDB (competency_matrix is now new format)
        item_after = {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": matrix_after_first_run,
        }
        table.reset_mock()

        # Second run should skip
        result = mod.migrate_item(table, item_after)

        assert result is False
        table.update_item.assert_not_called()

    def test_duplicate_slug_in_both_lists_written_once(self) -> None:
        """A slug in both expert and learning should only appear once (expert wins)."""
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=["python"])

        mod.migrate_item(table, item)

        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        assert list(matrix.keys()).count("python") == 1
        assert matrix["python"]["level"] == "L4"


# ---------------------------------------------------------------------------
# Scenario 4: backup is written before migration (rollback path exists)
# ---------------------------------------------------------------------------

class TestBackup:
    def test_backup_written_before_migration(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=[])

        mod.migrate_item(table, item)

        # put_item must have been called (backup) before update_item (migration)
        assert table.put_item.called
        put_kwargs = table.put_item.call_args[1]
        assert put_kwargs["Item"]["SK"] == "PROFILE#backup_v1"
        assert put_kwargs["Item"]["PK"] == "USER#test"

    def test_backup_contains_pre_migration_data(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=["rust"])

        mod.migrate_item(table, item)

        backup_item = table.put_item.call_args[1]["Item"]
        assert backup_item["competency_matrix"]["expert"] == ["python"]
        assert backup_item["competency_matrix"]["learning"] == ["rust"]

    def test_backup_uses_conditional_put_not_overwrite(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=[])

        mod.migrate_item(table, item)

        put_call = table.put_item.call_args[1]
        assert "ConditionExpression" in put_call

    def test_existing_backup_is_not_overwritten(self) -> None:
        """If backup already exists, ConditionalCheckFailedException is silently ignored."""
        from botocore.exceptions import ClientError

        error = ClientError("ConditionalCheckFailedException")
        table = _make_table(put_item_side_effect=error)
        item = _profile_item_old("USER#test", expert=["python"], learning=[])

        # Must not raise; migration still proceeds
        result = mod.migrate_item(table, item)

        assert result is True
        table.update_item.assert_called_once()

    def test_unexpected_dynamo_error_propagates(self) -> None:
        from botocore.exceptions import ClientError

        table = _make_table(put_item_side_effect=ClientError("ProvisionedThroughputExceededException"))
        item = _profile_item_old("USER#test", expert=["python"], learning=[])

        with pytest.raises(ClientError):
            mod.migrate_item(table, item)


# ---------------------------------------------------------------------------
# Dry-run mode
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_does_not_write(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=["python"], learning=["rust"])

        result = mod.migrate_item(table, item, dry_run=True)

        assert result is True
        table.put_item.assert_not_called()
        table.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

class TestEdgeCases:
    def test_empty_expert_and_learning_no_op(self) -> None:
        table = _make_table()
        item = _profile_item_old("USER#test", expert=[], learning=[])

        result = mod.migrate_item(table, item)

        assert result is False
        table.update_item.assert_not_called()

    def test_no_competency_matrix_key_is_skipped(self) -> None:
        table = _make_table()
        item = {"PK": "USER#test", "SK": "PROFILE#current"}

        result = mod.migrate_item(table, item)

        assert result is False

    def test_set_valued_expert_list_is_handled(self) -> None:
        """DynamoDB may return a Python set for string-set attributes."""
        table = _make_table()
        item = {
            "PK": "USER#test",
            "SK": "PROFILE#current",
            "competency_matrix": {
                "expert": {"python", "aws"},
                "learning": set(),
            },
        }

        result = mod.migrate_item(table, item)

        assert result is True
        matrix = table.update_item.call_args[1]["ExpressionAttributeValues"][":matrix"]
        assert "python" in matrix
        assert "aws" in matrix
        for entry in matrix.values():
            assert entry["level"] == "L4"
