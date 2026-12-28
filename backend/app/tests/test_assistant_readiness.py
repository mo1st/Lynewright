from app.services.assistant_readiness import workspace_readiness


def test_readiness_returns_no_credentials_and_checks_only_named_projects(monkeypatch):
    settings = {'provider':'real', 'api_key':'secret-value'}
    monkeypatch.setattr('app.database.get_ai_settings',lambda:settings)
    monkeypatch.setattr('app.services.ai_provider.selected_provider',lambda _: 'real')
    monkeypatch.setattr('app.services.ai_provider.has_configured_api_key',lambda _: True)
    calls = []
    def linked(**kwargs):
        calls.append(kwargs)
        return kwargs['project_id'] == 'ready'
    monkeypatch.setattr('app.services.choice_channel.has_linked_chat',linked)
    result = workspace_readiness('tenant-a',['ready','empty'])
    assert result['ai_generation']['configured'] is True
    assert result['ai_generation']['functional_execution_verified'] is False
    assert [item['ready'] for item in result['telegram_reviews']] == [True,False]
    assert calls == [{'tenant_id':'tenant-a','project_id':'ready'},{'tenant_id':'tenant-a','project_id':'empty'}]
    assert 'secret-value' not in str(result) and 'api_key' not in str(result)


def test_mock_is_never_reported_ready(monkeypatch):
    monkeypatch.setattr('app.database.get_ai_settings',lambda: {})
    monkeypatch.setattr('app.services.ai_provider.selected_provider',lambda _: 'mock')
    assert workspace_readiness('tenant',[])['ai_generation']['configured'] is False
