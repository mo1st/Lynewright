import sqlite3

import pytest

from deployer.management_service import ManagementIdentity
from deployer.management_transition_evidence import verify_validation_evidence
from deployer.test_management_full_candidate_approval import (
    OTHER_TOKEN, approve, content, enable, full_run, full_snapshot, installed,
    make_client, prepare, release, rpc,
)
from deployer.test_management_service import Inspector, TOKEN


@pytest.fixture
def completed(full_run, installed):
    path, snapshot, bundle_id, image, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save, other=True)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        content(rpc(client, 'management.full_state_candidate_apply', {'operation_id': record['id']}))
    return path, data, save, snapshot, record, image, calls


def verify(completed, token=TOKEN):
    path, _, _, _, record, _, _ = completed
    return verify_validation_evidence(ManagementIdentity(path), Inspector(), token, record['id'])


def test_completed_validation_is_reverified_without_authorizing_cutover(completed):
    path, _, _, snapshot, record, image, calls = completed
    count = len(calls)
    evidence = verify(completed)
    assert evidence['validation_digest'] == record['digest']
    assert evidence['snapshot_id'] == snapshot['id'] and evidence['image_id'] == image
    assert evidence['cutover_authorized'] is False and len(calls) == count
    with make_client(path) as client:
        remote = content(rpc(client, 'management.full_state_candidate_verify_evidence', {'operation_id': record['id']}))
    assert remote == evidence and len(calls) == count


@pytest.mark.parametrize('target', ['validation', 'snapshot', 'fence'])
def test_changed_human_signature_is_refused(completed, target):
    path, _, _, snapshot, record, _, _ = completed
    target_id = {'validation': record['id'], 'snapshot': snapshot['id'], 'fence': record['intent']['fence_id']}[target]
    with sqlite3.connect(path.parent / 'management-journal.sqlite3') as db:
        db.execute('UPDATE operations SET signature=? WHERE id=?', (b'\0' * 64, target_id))
    with pytest.raises(ValueError):
        verify(completed)


@pytest.mark.parametrize('change', ['local_evidence', 'local_binding', 'snapshot', 'claim', 'grant', 'trust', 'staged', 'installation'])
def test_changed_evidence_or_current_authority_is_refused(completed, change):
    path, data, save, snapshot, record, _, _ = completed
    if change in {'local_evidence', 'local_binding'}:
        field = 'evidence' if change == 'local_evidence' else 'binding'
        with sqlite3.connect(path.parent / 'candidates' / 'reservations.sqlite3') as db:
            db.execute(f"UPDATE full_candidate_runs SET {field}='{{}}' WHERE id=?", (record['intent']['run_id'],))
    elif change == 'snapshot':
        (path.parent / 'generation-snapshots' / snapshot['id'] / 'lynewright-state' / 'media' / 'photo.dat').write_bytes(b'changed')
    elif change == 'claim':
        with sqlite3.connect(path.parent / 'management-journal.sqlite3') as db:
            db.execute('DELETE FROM service_claims WHERE operation_id=?', (record['intent']['fence_id'],))
    elif change == 'grant':
        data['clients'][0]['full_state_validate'] = False
        save()
    elif change == 'trust':
        data['release_public_key'] = '0' * 64
        save()
    elif change == 'staged':
        (path.parent / 'release-staging' / (record['intent']['bundle_id'] + '.json')).unlink()
    else:
        data['installation_id'] = 'another-installation'
        save()
    with pytest.raises(ValueError):
        verify(completed)
    if change == 'staged':
        assert not (path.parent / 'release-staging' / (record['intent']['bundle_id'] + '.json')).exists()


def test_different_authenticated_client_cannot_use_validation(completed):
    with pytest.raises(ValueError):
        verify(completed, OTHER_TOKEN)
