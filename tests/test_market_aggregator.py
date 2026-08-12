"""Tests for MarketDataAggregatorFunction gap-analysis integration."""

import sys
import types
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Stub out AWS SDK so modules can be imported without real credentials
# ---------------------------------------------------------------------------
_boto3_stub = types.ModuleType("boto3")
_boto3_stub.client = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)

sys.path.insert(0, "layers/common")


@pytest.fixture()
def aggregator_app(monkeypatch: pytest.MonkeyPatch):
    """Import src/aggregators/profile/app with AWS calls stubbed out."""
    sys.path.insert(0, "src/aggregators/profile")

    monkeypatch.setenv("VACANCIES_TABLE", "test-table")
    monkeypatch.setenv("USER_PK", "USER#test")

    mock_table = MagicMock()
    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table
    _boto3_stub.resource = MagicMock(return_value=mock_resource)

    import importlib

    sys.modules.pop("app", None)
    import app as aggregator_module  # noqa: PLC0415

    importlib.reload(aggregator_module)
    aggregator_module.table = mock_table
    return aggregator_module, mock_table


class TestMarketAggregatorGaps:
    def test_no_competency_matrix_produces_no_gaps(self, aggregator_app) -> None:
        module, table = aggregator_app

        table.scan.return_value = {"Items": []}
        table.get_item.return_value = {"Item": {}}

        module.lambda_handler({}, None)

        update_kwargs = table.update_item.call_args.kwargs
        assert ":market_hot_gaps" not in update_kwargs.get("ExpressionAttributeValues", {})

    def test_market_hot_skills_all_above_threshold_produce_no_gaps(self, aggregator_app) -> None:
        module, table = aggregator_app

        # Patch compute_skill_frequencies to return a known market_hot set
        with patch.object(module, "compute_skill_frequencies", return_value=({"python", "docker"}, set())):
            table.get_item.return_value = {
                "Item": {
                    "competency_matrix": {
                        "python": {"level": "L5"},
                        "docker": {"level": "L3"},
                    }
                }
            }

            module.lambda_handler({}, None)

        update_kwargs = table.update_item.call_args.kwargs
        assert ":market_hot_gaps" not in update_kwargs.get("ExpressionAttributeValues", {})

    def test_market_hot_skills_below_threshold_saved_as_gaps(self, aggregator_app) -> None:
        module, table = aggregator_app

        with patch.object(module, "compute_skill_frequencies", return_value=({"python", "kubernetes"}, set())):
            table.get_item.return_value = {
                "Item": {
                    "competency_matrix": {
                        "python": {"level": "L5"},
                        "kubernetes": {"level": "L2"},
                    }
                }
            }

            module.lambda_handler({}, None)

        update_kwargs = table.update_item.call_args.kwargs
        expr_values = update_kwargs.get("ExpressionAttributeValues", {})
        assert ":market_hot_gaps" in expr_values
        assert expr_values[":market_hot_gaps"] == {"kubernetes"}

    def test_skill_absent_from_matrix_counted_as_gap(self, aggregator_app) -> None:
        module, table = aggregator_app

        with patch.object(module, "compute_skill_frequencies", return_value=({"rust"}, set())):
            table.get_item.return_value = {"Item": {"competency_matrix": {}}}

            module.lambda_handler({}, None)

        update_kwargs = table.update_item.call_args.kwargs
        expr_values = update_kwargs.get("ExpressionAttributeValues", {})
        assert expr_values.get(":market_hot_gaps") == {"rust"}
