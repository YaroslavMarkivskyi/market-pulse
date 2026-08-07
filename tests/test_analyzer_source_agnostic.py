"""Tests for the vacancy analyzer accepting multiple sources."""

import sys
import types
from unittest.mock import MagicMock

import pytest

_boto3_stub = types.ModuleType("boto3")
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client = MagicMock(return_value=MagicMock())
_boto3_dynamodb_stub = types.ModuleType("boto3.dynamodb")
_boto3_dynamodb_types_stub = types.ModuleType("boto3.dynamodb.types")
_openai_stub = types.ModuleType("openai")


class _TypeDeserializer:
    def deserialize(self, value):
        return next(iter(value.values()))


_boto3_dynamodb_types_stub.TypeDeserializer = _TypeDeserializer
_openai_stub.OpenAI = MagicMock(return_value=MagicMock())
_botocore_stub = types.ModuleType("botocore")
_botocore_config_stub = types.ModuleType("botocore.config")
_botocore_config_stub.Config = MagicMock()
sys.modules.setdefault("boto3", _boto3_stub)
sys.modules.setdefault("boto3.dynamodb", _boto3_dynamodb_stub)
sys.modules.setdefault("boto3.dynamodb.types", _boto3_dynamodb_types_stub)
sys.modules.setdefault("openai", _openai_stub)
sys.modules.setdefault("botocore", _botocore_stub)
sys.modules.setdefault("botocore.config", _botocore_config_stub)


@pytest.fixture()
def analyzer_app(monkeypatch: pytest.MonkeyPatch):
    sys.path.insert(0, "layers/common")
    sys.path.insert(0, "src/analyzers/dou")

    monkeypatch.setenv("VACANCIES_TABLE", "test-table")
    monkeypatch.setenv("OPENAI_API_KEY_PARAM", "/test/openai-api-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")

    import importlib

    sys.modules.pop("app", None)
    import app as analyzer_module  # noqa: PLC0415

    importlib.reload(analyzer_module)

    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(parsed=MagicMock(
        skills=["Python"],
        architecture_patterns=["Microservices"],
        seniority="Senior",
        english_level="B2",
    )))]
    analyzer_module.openai_client = MagicMock()
    analyzer_module.openai_client.chat.completions.parse.return_value = response
    return analyzer_module


def test_lambda_handler_processes_softserve_source(analyzer_app) -> None:
    table = MagicMock()
    analyzer_app.table = table

    batch = MagicMock()
    batch_writer = MagicMock()
    batch_writer.__enter__.return_value = batch
    batch_writer.__exit__.return_value = False
    table.batch_writer.return_value = batch_writer

    event = {
        "Records": [
            {
                "eventName": "INSERT",
                "dynamodb": {
                    "NewImage": {
                        "PK": {"S": "source#softserve"},
                        "SK": {"S": "vacancy#senior-python-engineer-12345"},
                        "source": {"S": "softserve"},
                        "title": {"S": "Senior Python Engineer"},
                        "company": {"S": "SoftServe"},
                        "url": {
                            "S": "https://career.softserveinc.com/en-us/vacancies/senior-python-engineer-12345"
                        },
                        "raw_text": {"S": "Python, GCP, SQL"},
                        "status": {"S": "PENDING"},
                    }
                },
            }
        ]
    }

    result = analyzer_app.lambda_handler(event, None)

    assert result["statusCode"] == 200
    analyzer_app.openai_client.chat.completions.parse.assert_called_once()
    table.update_item.assert_called_once()
    kwargs = table.update_item.call_args.kwargs
    assert kwargs["Key"] == {"PK": "source#softserve", "SK": "vacancy#senior-python-engineer-12345"}
    assert kwargs["ExpressionAttributeValues"][":status"] == "PROCESSED"