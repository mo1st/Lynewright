import sqlite3

import pytest

from app.services.line_engine import ProductionLineStore
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformStore


def test_activation_preserves_definition_checks_version_and_tenant():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    try:
        platform = PlatformStore(lambda: db)
        store = ProductionLineStore(platform, tenant_id='activation-test')
        definition = {'stages': [{'id': 'notice', 'kind': 'notify', 'message_template': 'Ready'}]}
        before = store.put_line('line', name='Test', project_id='project', definition=definition,
                                enabled=False, actor_id='author')
        with pytest.raises(PlatformNotFoundError):
            ProductionLineStore(platform, tenant_id='other').set_line_enabled(
                'line', enabled=True, expected_version=before['version'], actor_id='reviewer')
        activated = store.set_line_enabled('line', enabled=True,
                                          expected_version=before['version'], actor_id='reviewer')
        assert activated['enabled'] and activated['version'] == before['version'] + 1
        assert activated['definition'] == before['definition']
        assert store.set_line_enabled('line', enabled=True, expected_version=activated['version'],
                                      actor_id='reviewer') == activated
        with pytest.raises(PlatformConflictError):
            store.set_line_enabled('line', enabled=False, expected_version=before['version'], actor_id='reviewer')
        assert store.get_line('line')['enabled']
        events = db.execute("SELECT actor_id FROM line_run_events WHERE event_type='line.activated'").fetchall()
        assert [r['actor_id'] for r in events] == ['reviewer']
    finally:
        db.close()
