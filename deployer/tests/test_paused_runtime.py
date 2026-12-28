import hashlib
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from execution_contracts import DeploymentIntent, canonical_json
from deployer.worker import Worker


def recovery_worker(*, status='exited', label_hash=None, image_id=None, lease=None, missing=False, start_fails=False):
    intent=DeploymentIntent(deployment_id='dep_'+'1'*32,tenant_id='tenant',project_id='project',
        integration_id='example.adapter',worker_id='dw_'+'2'*32,kind='container',
        image='registry.example/adapter@sha256:'+'a'*64,manifest_module='adapter.manifest',
        manifest_sha256='b'*64,cpu_millis=1000,memory_bytes=268435456,pids=64)
    digest=hashlib.sha256(canonical_json(intent).encode()).hexdigest()
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.execute("CREATE TABLE deployments(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,phase TEXT NOT NULL,image_id TEXT,deadline REAL NOT NULL,recovery_attempts INTEGER NOT NULL DEFAULT 0,recovery_next REAL NOT NULL DEFAULT 0,recovery_error TEXT NOT NULL DEFAULT '',recovery_held INTEGER NOT NULL DEFAULT 0)")
    db.execute("INSERT INTO deployments(id,intent_json,intent_hash,phase,image_id,deadline,recovery_held) VALUES(?,?,?,'running',?,?,1)",
        (intent.deployment_id,canonical_json(intent),digest,'sha256:'+'c'*64,time.time()+300));db.commit()
    container={'Id':'1'*64,'Config':{'Labels':{'lynewright.deployment.id':intent.deployment_id,
        'lynewright.deployment.intent':label_hash or digest}},'Image':image_id or 'sha256:'+'c'*64,
        'State':{'Status':status}}
    if missing: container=None
    commands=[];observations=[];worker=Worker.__new__(Worker)
    worker.db=db;worker.bridges={};worker.stopping=False;worker.recovery_max_attempts=3
    worker.allowed={intent.image};worker.max_cpu=2000;worker.max_memory=1073741824;worker.max_pids=256
    worker.max_runtimes=4;worker.max_total_memory=2147483648
    worker.ensure_bridge=lambda *_:None
    def podman(args,**kwargs):
        commands.append(args)
        if args[:2]==['container','inspect']:
            return None if container is None else json.dumps([container])
        if args[0]=='start':
            if start_fails: raise RuntimeError('test start failure')
            container['State']={'Status':'running'}
        return ''
    worker.podman=podman
    def api_request(method,path,payload=None):
        if method=='GET':
            return lease or {'active':True,'terminal':False,'reason':'','intent_hash':digest,'image_id':'sha256:'+'c'*64}
        observations.append(payload)
        return {'recorded':True}
    worker.api_request=api_request
    return worker,intent,container,commands,observations


def test_monitor_restarts_matching_container_and_observes_running():
    worker,intent,container,commands,observations=recovery_worker()
    worker.monitor()
    assert ['start','1'*64] in commands
    assert not any(command[0] in {'create','run'} for command in commands)
    assert container['State']['Status']=='running'
    assert worker.db.execute('SELECT phase FROM deployments').fetchone()[0]=='running'
    assert observations[-1]['image_id']=='sha256:'+'c'*64


@pytest.mark.parametrize('change', ['label','image'])
def test_monitor_identity_mismatch_never_starts(change):
    worker,intent,_container,commands,observations=recovery_worker(
        label_hash='0'*64 if change=='label' else None,
        image_id='sha256:'+'0'*64 if change=='image' else None)
    worker.monitor()
    assert not any(command[0]=='start' for command in commands)
    assert observations[-1]['error_code'] in {'container_identity_mismatch','container_image_mismatch'}


@pytest.mark.parametrize('reason', ['stopped','runner_revoked'])
def test_monitor_removes_terminal_runtime_without_start(reason):
    worker,intent,_container,commands,observations=recovery_worker(
        lease={'active':False,'terminal':True,'reason':reason})
    worker.monitor()
    assert [command[0] for command in commands if command[0] in {'start','rm'}]==['rm']
    assert worker.db.execute('SELECT phase FROM deployments').fetchone()[0]=='stopped'
    assert observations==[]


def test_monitor_missing_container_is_attention_without_recreate():
    worker,intent,_container,commands,observations=recovery_worker(missing=True)
    worker.monitor()
    assert not any(command[0] in {'start','create','run'} for command in commands)
    assert worker.db.execute('SELECT phase FROM deployments').fetchone()[0]=='needs_attention'
    assert observations[-1]['error_code']=='container_missing'


def test_monitor_paused_container_is_reported_as_attention():
    worker,intent,_container,commands,observations=recovery_worker(status='paused')
    worker.monitor()
    assert not any(command[0]=='start' for command in commands)
    assert worker.db.execute('SELECT phase FROM deployments').fetchone()[0]=='needs_attention'
    assert observations[-1]['error_code']=='runtime_paused'


def test_monitor_retry_backoff_reconciles_running_journal(monkeypatch):
    worker,intent,_container,commands,observations=recovery_worker()
    worker.db.execute('UPDATE deployments SET recovery_attempts=1,recovery_next=200')
    worker.db.commit()
    monkeypatch.setattr('deployer.worker.time.time',lambda:100)
    worker.monitor()
    assert not any(command[0]=='start' for command in commands)
    assert worker.db.execute('SELECT phase FROM deployments').fetchone()[0]=='needs_attention'
    assert observations[-1]['error_code']=='runtime_start_failed'


def test_monitor_restart_attempts_are_bounded(monkeypatch):
    worker,intent,_container,commands,observations=recovery_worker(start_fails=True)
    times=iter([100,103,108,120])
    monkeypatch.setattr('deployer.worker.time.time',lambda:next(times))
    for _ in range(4): worker.monitor()
    assert sum(command[0]=='start' for command in commands)==3
    assert worker.db.execute('SELECT recovery_attempts FROM deployments').fetchone()[0]==3
    assert observations[-1]['error_code']=='recovery_attempts_exhausted'


@pytest.mark.parametrize('mode', ['valid','expired','changed_inputs','changed_image'])
def test_replacement_removes_only_verified_old_runtime_with_fresh_authorization(mode):
    old=DeploymentIntent(deployment_id='dep_'+'1'*32,tenant_id='tenant',project_id='project',
        integration_id='example.adapter',worker_id='dw_'+'2'*32,kind='container',
        image='registry.example/adapter@sha256:'+'a'*64,manifest_module='adapter.manifest',
        manifest_sha256='b'*64,cpu_millis=1000,memory_bytes=268435456,pids=64)
    replacement=old.model_copy(update={'deployment_id':'dep_'+'3'*32,'replaces_deployment_id':old.deployment_id})
    if mode=='changed_inputs':
        replacement=replacement.model_copy(update={'cpu_millis':2000})
    worker=Worker.__new__(Worker)
    worker.db=SimpleNamespace(execute=lambda *a:SimpleNamespace(fetchone=lambda:{
        'phase':'needs_attention','intent_json':old.model_dump_json(),'intent_hash':'approved','image_id':'sha256:old'}))
    worker.bridges={}
    worker.inspect_container=lambda *a:{'Image':'sha256:changed' if mode=='changed_image' else 'sha256:old'}
    commands=[]
    worker.podman=lambda args:commands.append(args)
    worker.checkpoint=lambda *a:None
    until=time.time()+60 if mode!='expired' else time.time()-1
    if mode!='valid':
        with pytest.raises(RuntimeError):
            worker.retire_replaced_runtime(replacement,dispatch_until=until)
        assert commands==[]
    else:
        worker.retire_replaced_runtime(replacement,dispatch_until=until)
        assert commands==[['stop','--time=10',worker.name(old)],['rm',worker.name(old)]]


@pytest.mark.parametrize('phase, accepted', [
    ('needs_attention', True), ('replaced', True), ('stopped', True), ('running', False), ('removed', False),
])
def test_replacement_accepts_a_revoked_deployment_the_monitor_already_stopped(phase, accepted):
    old=DeploymentIntent(deployment_id='dep_'+'1'*32,tenant_id='tenant',project_id='project',
        integration_id='example.adapter',worker_id='dw_'+'2'*32,kind='container',
        image='registry.example/adapter@sha256:'+'a'*64,manifest_module='adapter.manifest',
        manifest_sha256='b'*64,cpu_millis=1000,memory_bytes=268435456,pids=64)
    replacement=old.model_copy(update={'deployment_id':'dep_'+'3'*32,'replaces_deployment_id':old.deployment_id})
    worker=Worker.__new__(Worker)
    worker.db=SimpleNamespace(execute=lambda *a:SimpleNamespace(fetchone=lambda:{
        'phase':phase,'intent_json':old.model_dump_json(),'intent_hash':'approved','image_id':'sha256:old'}))
    worker.bridges={}
    worker.inspect_container=lambda *a:None  # the monitor already removed it
    checkpoints=[]
    worker.podman=lambda args:pytest.fail('nothing to stop')
    worker.checkpoint=lambda *a:checkpoints.append(a)
    if accepted:
        worker.retire_replaced_runtime(replacement,dispatch_until=time.time()+60)
        assert checkpoints==[(old.deployment_id,'replaced')]
    else:
        with pytest.raises(RuntimeError, match='retained failed deployment checkpoint'):
            worker.retire_replaced_runtime(replacement,dispatch_until=time.time()+60)


def replacement_admission_worker(tmp_path, *, max_runtimes=4, max_total_memory=2147483648):
    base_image='registry.example/runner@sha256:'+'a'*64
    running=DeploymentIntent(deployment_id='dep_'+'1'*32,tenant_id='tenant',project_id='project',
        integration_id='example.adapter',worker_id='dw_'+'2'*32,kind='container',image=base_image,
        manifest_module='adapter.manifest',manifest_sha256='b'*64,cpu_millis=1000,
        memory_bytes=1073741824,pids=64)
    replacement=DeploymentIntent(deployment_id='dep_'+'3'*32,replaces_deployment_id='dep_'+'2'*32,
        tenant_id='tenant',project_id='project',integration_id='lynewright.integration.workspace-tools-large-page',
        worker_id='dw_'+'2'*32,kind='package',image=base_image,manifest_module='workspace_tools.manifest',
        manifest_sha256='c'*64,wheel_filename='workspace_tools-1.0.0-py3-none-any.whl',
        wheel_sha256='d'*64,wheel_bytes=1,cpu_millis=1000,memory_bytes=1073741824,pids=64)
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    db.execute("CREATE TABLE deployments(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,phase TEXT NOT NULL,image_id TEXT,deadline REAL NOT NULL,recovery_attempts INTEGER NOT NULL DEFAULT 0,recovery_next REAL NOT NULL DEFAULT 0,recovery_error TEXT NOT NULL DEFAULT '',recovery_held INTEGER NOT NULL DEFAULT 0)")
    running_hash=hashlib.sha256(canonical_json(running).encode()).hexdigest()
    db.execute("INSERT INTO deployments(id,intent_json,intent_hash,phase,image_id,deadline,recovery_held) VALUES(?,?,?,'running',?,?,1)",
        (running.deployment_id,canonical_json(running),running_hash,'sha256:'+'e'*64,time.time()+300))
    db.commit()
    worker=Worker.__new__(Worker)
    worker.db=db;worker.root=tmp_path;worker.bridges={};worker.stopping=False
    worker.allowed={base_image};worker.max_cpu=2000;worker.max_memory=1073741824;worker.max_pids=256
    worker.max_runtimes=max_runtimes;worker.max_total_memory=max_total_memory;worker.min_free=1
    worker.ensure_bridge=lambda *_:None
    commands=[];observations=[];built=[];containers=[]
    built_image='sha256:'+'f'*64
    def image(reference, *, digest=None):
        if reference==base_image: return 'sha256:'+'a'*64
        if built and reference=='localhost/lynewright-deployment:'+replacement.deployment_id: return built_image
        return None
    worker.image=image
    worker.download_wheel=lambda intent,directory:(directory/intent.wheel_filename).write_bytes(b'w')
    def podman(args,**kwargs):
        commands.append(args)
        if args[0]=='build': built.append(True)
        elif args[0]=='create':
            containers.append({'Id':'f'*64,'Config':{'Labels':{
                'lynewright.deployment.id':replacement.deployment_id,
                'lynewright.deployment.intent':hashlib.sha256(canonical_json(replacement).encode()).hexdigest()}},
                'Image':built_image,'State':{'Status':'created'}})
        elif args[0]=='start': containers[0]['State']['Status']='running'
        elif args[:2]==['container','inspect']:
            return None if not containers else json.dumps([containers[0]])
        return ''
    worker.podman=podman
    worker.api_request=lambda method,path,payload=None: observations.append(payload) or {'recorded':True}
    return worker,replacement,commands,observations


def test_replacement_without_worker_checkpoint_is_admitted_and_runs(tmp_path, monkeypatch):
    monkeypatch.setattr('deployer.worker.shutil.disk_usage',lambda _path:SimpleNamespace(free=10**12))
    worker,replacement,commands,observations=replacement_admission_worker(tmp_path)
    digest=hashlib.sha256(canonical_json(replacement).encode()).hexdigest()

    worker.deploy({'intent':replacement.model_dump(mode='json'),'intent_hash':digest,
        'dispatch_until':time.time()+300,'runner_token':'test-token'})

    assert worker.db.execute('SELECT phase FROM deployments WHERE id=?',(replacement.deployment_id,)).fetchone()[0]=='running'
    assert worker.db.execute('SELECT phase FROM deployments WHERE id=?',('dep_'+'1'*32,)).fetchone()[0]=='running'
    assert [command[0] for command in commands if command[0] in {'build','create','start'}]==['build','create','start']
    assert observations==[{'image_id':'sha256:'+'f'*64}]


@pytest.mark.parametrize('limit', ['runtime_count','total_memory'])
def test_replacement_without_checkpoint_still_obeys_admission_limits(tmp_path, monkeypatch, limit):
    monkeypatch.setattr('deployer.worker.shutil.disk_usage',lambda _path:SimpleNamespace(free=10**12))
    worker,replacement,commands,_observations=replacement_admission_worker(
        tmp_path,max_runtimes=1 if limit=='runtime_count' else 4,
        max_total_memory=1073741824 if limit=='total_memory' else 2147483648)
    digest=hashlib.sha256(canonical_json(replacement).encode()).hexdigest()

    with pytest.raises(RuntimeError,match='Worker runtime reservations are full'):
        worker.deploy({'intent':replacement.model_dump(mode='json'),'intent_hash':digest,
            'dispatch_until':time.time()+300,'runner_token':'test-token'})

    assert worker.db.execute('SELECT 1 FROM deployments WHERE id=?',(replacement.deployment_id,)).fetchone() is None
    assert commands==[]


def test_monitor_serves_the_relay_again_for_a_container_that_kept_running():
    worker,intent,container,commands,observations=recovery_worker(status='running')
    served=[]
    worker.ensure_bridge=lambda item,*_:served.append(item.deployment_id)
    worker.monitor()
    assert served==[intent.deployment_id]
    assert not any(command[0] in {'start','create','run'} for command in commands)
    assert observations[-1]['image_id']=='sha256:'+'c'*64
