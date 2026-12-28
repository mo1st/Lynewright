"""The durable admission must activate within the ingress's five-second preflight receipt window.

A host observation can take longer than that window, so observing between preflight and activate
would let the receipt expire. Exactly one observation brackets the two container calls.
"""
import json
from types import SimpleNamespace

import pytest

from deployer import management_generation_cutover as cutover
from deployer import managed_generation_supervisor as supervisor
from deployer import managed_ingress_launcher as launcher

ADMISSION = {"boot_id": "a" * 32, "operation_id": "b" * 32, "target": {"binding_sha256": "c" * 64}}


@pytest.fixture
def host(monkeypatch):
    events, observed = [], {"status": "running", "container_id": "d" * 64}
    host = cutover.CutoverHost(None, None)
    monkeypatch.setattr(host, "_ingress_row", lambda config: ({}, "d" * 64))
    monkeypatch.setattr(launcher, "observe", lambda *a: events.append("observe") or dict(observed))
    import deployer.management_target_verify as verify
    monkeypatch.setattr(verify, "source_credential", lambda *a: {"key": "k" * 40, "token": "t" * 40})

    def exec_(args, payload, timeout):
        request = json.loads(payload)
        events.append(request["action"])
        if request["action"] == "activation_preflight":
            body = {"status": "preflight", "boot_id": ADMISSION["boot_id"], "receipt": "e" * 64,
                    "target_sha256": ADMISSION["target"]["binding_sha256"]}
        else:
            assert request["receipt"] == "e" * 64
            body = {"status": "open", "boot_id": ADMISSION["boot_id"], "revision": 2,
                    "active_target": {"binding_sha256": ADMISSION["target"]["binding_sha256"]},
                    "last_activation": {"id": ADMISSION["operation_id"], "mode": "durable", "phase": "active"}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(body).encode())

    monkeypatch.setattr(supervisor, "_bounded_probe", exec_)
    config = SimpleNamespace(installation_id="test", generation=SimpleNamespace(id="source-01"))
    return host, config, events, observed


def test_activate_follows_preflight_without_host_observation_between(host):
    adapter, config, events, _ = host
    assert adapter.admit(config, ADMISSION, "f" * 128)["status"] == "open"
    assert events == ["observe", "activation_preflight", "activate", "observe"]


def test_changed_ingress_during_admission_refuses(host, monkeypatch):
    adapter, config, events, observed = host
    calls = iter([{"status": "running", "container_id": "d" * 64},
                  {"status": "running", "container_id": "9" * 64}])
    monkeypatch.setattr(launcher, "observe", lambda *a: next(calls))
    with pytest.raises(ValueError, match="changed"):
        adapter.admit(config, ADMISSION, "f" * 128)


def test_stopped_or_unregistered_ingress_refuses_before_any_call(host, monkeypatch):
    adapter, config, events, _ = host
    monkeypatch.setattr(launcher, "observe", lambda *a: {"status": "uncertain", "container_id": "d" * 64})
    with pytest.raises(ValueError, match="unavailable"):
        adapter.admit(config, ADMISSION, "f" * 128)
    assert "activation_preflight" not in events
