"""Secret-free setup checks for external assistants; not a functional execution probe."""


def workspace_readiness(tenant_id, project_ids):
    from app.database import get_ai_settings
    from app.services.ai_provider import has_configured_api_key, selected_provider
    from app.services.choice_channel import has_linked_chat
    settings = get_ai_settings()
    provider = selected_provider(settings)
    return {
        'ai_generation': {'configured': provider not in {'disabled','mock'} and has_configured_api_key(settings),
                          'functional_execution_verified': False,
                          'configuration_scope': 'server',
                          'setup_location': 'Settings > AI providers'},
        'telegram_reviews': [
            {'project_id':project_id, 'ready':has_linked_chat(tenant_id=tenant_id, project_id=project_id),
             'setup_location':'Settings > Interaction channels: connect a bot and link a reviewer for this project'}
            for project_id in project_ids
        ],
    }
