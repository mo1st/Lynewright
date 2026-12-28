import hashlib
import pytest
from pydantic import ValidationError
from execution_contracts import NodeMcpBuildIntent, canonical_json
from execution_contracts.source_runtime import SourceRuntimeIntent
from execution_contracts.network_recipe import BROKER_RECIPE_SHA256
from test_source_build import intent


def runtime(**overrides):
    build = NodeMcpBuildIntent.model_validate(intent())
    return {'runtime_id':'srt_'+'a'*32,'build_intent':build.model_dump(mode='json'),
        'build_intent_sha256':hashlib.sha256(canonical_json(build).encode()).hexdigest(),'image_id':'sha256:'+'b'*64,
        'transport_recipe_sha256':'c'*64,**overrides}


@pytest.mark.parametrize('environment',[{'NODE_OPTIONS':'--require=evil.js'},{'API_KEY':'private'},
    {'HTTP_PROXY':'http://127.0.0.1:1'},{'SERVICE_URL':'http://user:password@example.com'},{'AUTHORIZATION':'Bearer private'}])
def test_runtime_refuses_interpreter_and_credential_overrides(environment):
    with pytest.raises(ValidationError): SourceRuntimeIntent.model_validate(runtime(environment=environment))


def test_broker_and_companions_are_explicit_and_counted():
    service = {'name':'search','image':'docker.io/acme/search@sha256:'+'d'*64,'port':8081,'files':[{'path':'/etc/search/settings.yml','content':'proxy: ${managed_proxy_url}'}]}
    with pytest.raises(ValidationError): SourceRuntimeIntent.model_validate(runtime(companions=[service]))
    value = SourceRuntimeIntent.model_validate(runtime(egress_profile='brokered_http',broker_recipe_sha256=BROKER_RECIPE_SHA256,
        network={'allowed_hosts':['example.com','*.example.org']},companions=[service]))
    assert value.reserved_memory_bytes == value.memory_bytes+268435456


@pytest.mark.parametrize('change',[{'image':'node:latest'},{'image':'private.internal/acme/image@sha256:'+'a'*64},
    {'files':[{'path':'/etc/../../host','content':'x'}]},{'temporary_paths':['/proc']},{'argv':['node','bad\nargument']}])
def test_companion_boundaries(change):
    service = {'name':'search','image':'docker.io/acme/search@sha256:'+'d'*64,'port':8081,**change}
    with pytest.raises(ValidationError):
        SourceRuntimeIntent.model_validate(runtime(egress_profile='brokered_http',broker_recipe_sha256=BROKER_RECIPE_SHA256,companions=[service]))
