import pytest
from jsonschema import Draft202012Validator
from execution_contracts.correction import CorrectionOperation


@pytest.mark.parametrize('name', ['artifacts', 'validation_report', 'validator_revision', 'project_id', 'idempotency_key'])
def test_preflight_schema_exposes_coordinator_owned_arguments(name):
    validator = Draft202012Validator(CorrectionOperation.model_json_schema())
    assert list(validator.iter_errors({'operation_id': 'operation', 'revision': 'revision', 'arguments': {name: 'override'}}))
    assert not list(validator.iter_errors({'operation_id': 'operation', 'revision': 'revision', 'arguments': {'entrypoint': 'index.html'}}))
