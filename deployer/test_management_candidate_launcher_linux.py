"""Opt-in acceptance using an already provisioned disposable candidate only."""
import os
from pathlib import Path
import sys

import pytest

from deployer.management_candidate_launcher import read_candidate_run, run_candidate


@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("LYNEWRIGHT_ALLOW_DISPOSABLE_CANDIDATE_TEST") != "1",
                    reason="requires explicitly provisioned disposable Linux candidate and operator authorization")
def test_disposable_rootless_candidate():
    config = Path(os.environ["LYNEWRIGHT_DISPOSABLE_CANDIDATE_CONFIG"])
    candidate_id = os.environ["LYNEWRIGHT_DISPOSABLE_CANDIDATE_ID"]
    result = run_candidate(config, candidate_id)
    assert result["status"] == "verified_health"
    assert read_candidate_run(config, candidate_id)["status"] == "verified_health"
