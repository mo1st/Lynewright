"""Bounded SDK calls from offline runtimes; reuse current host authorization."""
from __future__ import annotations

import base64
import hashlib
import json
import time

from app.services.integration_connections import ConnectionProfileService
from app.services.integration_registry import IntegrationRegistry
from app.services.integration_sdk import IntegrationSDKFactory
from app.services.integration_worker_invocations import IntegrationWorkerInvocationStore, context_from_dict
from app.services.platform_capabilities import CapabilityActor, allowed_capabilities, is_usable
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformValidationError
from app.services.secret_store import encrypt_secret, decrypt_secret


def _line_retry_identity(db, request):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contract_step_runs'").fetchone():
        return None
    context = json.loads(request['context_json'])
    client = str(context.get('client_id') or '')
    if context.get('actor_type') != 'automation' or not client.startswith('line:') or not context.get('idempotency_key'):
        return None
    rows = db.execute("""SELECT metadata_json FROM contract_step_runs WHERE tenant_id=?
        AND json_extract(metadata_json,'$.line_run_id')=?
        AND json_extract(payload_json,'$.idempotency_key')=? LIMIT 2""",
        (request['tenant_id'], client.removeprefix('line:'), context['idempotency_key'])).fetchall()
    metadata = json.loads(rows[0]['metadata_json']) if len(rows)==1 else {}
    if not metadata.get('stage_id') or metadata.get('phase') != 'start':
        return None
    return tuple(metadata.get(key) for key in ('line_run_id','stage_id','phase','item_index'))


def _completed_generation_for_retry(db, tenant_id, request_id, call_key):
    """Recover a late SDK result only for an explicitly idempotent identical retry."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='integration_worker_invocations'").fetchone():
        return None
    current = db.execute('SELECT * FROM integration_worker_invocations WHERE tenant_id=? AND id=?',
                         (tenant_id, request_id)).fetchone()
    if current is None:
        return None
    arguments = json.loads(current['args_json'])
    if len(arguments) != 2 or not isinstance(arguments[1],dict):
        return None
    explicit_key = arguments[1].get('idempotency_key')
    explicit_key = explicit_key if isinstance(explicit_key,str) and explicit_key.strip() else None
    line_identity = _line_retry_identity(db,current) if not explicit_key else None
    if not explicit_key and line_identity is None:
        return None
    rows = db.execute("""SELECT i.*,c.result_secret FROM runner_sdk_calls c
        JOIN integration_worker_invocations i ON i.tenant_id=c.tenant_id AND i.id=c.request_id
        WHERE c.tenant_id=? AND c.call_key=? AND c.state='succeeded' AND i.status='failed'
        AND i.id<>? AND i.integration_id=? AND i.contribution_id=? AND i.operation=?
        AND i.args_json=? AND i.kwargs_json=?
        AND json_extract(i.context_json,'$.project_id')=json_extract(?, '$.project_id')
        ORDER BY c.created_at DESC LIMIT 32""",
        (tenant_id,call_key,request_id,current['integration_id'],current['contribution_id'],current['operation'],
         current['args_json'],current['kwargs_json'],current['context_json'])).fetchall()
    for row in rows:
        if explicit_key or _line_retry_identity(db,row) == line_identity:
            return row['result_secret']
    return None


# A live SDK call is bounded by the AI provider (two attempts of at most
# 10 s connect + 120 s read by default) plus margin. A call still "running"
# after this long was orphaned by an API restart and may be redispatched.
ORPHANED_CALL_SECONDS = 330.0

def proxy_sdk(service, identity: dict, *, request_id: str, call_key: str, method: str, params: dict):
    encoded=json.dumps({"method":method,"params":params},sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
    if len(encoded.encode())>128_000 or hashlib.sha256(encoded.encode()).hexdigest()!=call_key:
        raise PlatformValidationError("SDK request exceeds its bound or has an invalid call key.")
    sdk=scoped_sdk(service,identity,request_id=request_id)
    if method not in {"ai.generate_json","http.get","media.read_managed"}:
        raise PlatformValidationError("SDK method is not exposed to runners.")
    sdk._allow({"ai.generate_json":"ai:use","http.get":"network:use","media.read_managed":"media:read"}[method],project_id=sdk.project_id)
    if method=="media.read_managed": sdk.media.get(params.get("media_id",""))
    with service.store.connection() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS runner_sdk_calls (
            tenant_id TEXT NOT NULL,request_id TEXT NOT NULL,call_key TEXT NOT NULL,
            state TEXT NOT NULL,result_secret TEXT,created_at REAL NOT NULL,
            PRIMARY KEY(tenant_id,request_id,call_key))""")
        db.commit();db.execute("BEGIN IMMEDIATE")
        try:
            row=db.execute("SELECT * FROM runner_sdk_calls WHERE tenant_id=? AND request_id=? AND call_key=?",(service.tenant_id,request_id,call_key)).fetchone()
            orphaned = bool(row) and row["state"]=="running" and time.time()-float(row["created_at"] or 0)>ORPHANED_CALL_SECONDS
            if row and not orphaned:
                db.commit()
                if row["state"]!="succeeded": raise PlatformConflictError("SDK call outcome is incomplete or failed; automatic redispatch is refused.")
                return json.loads(decrypt_secret(row["result_secret"]))
            if orphaned:
                # The API process that ran this call died (for example a
                # deploy restart) and nothing will ever finish it. Every
                # runner SDK method is a read with no external effect, so it
                # is safe to run again; otherwise the invocation and every
                # line retry of it could never succeed. Claim it afresh.
                db.execute("UPDATE runner_sdk_calls SET created_at=? WHERE tenant_id=? AND request_id=? AND call_key=? AND state='running'",
                           (time.time(),service.tenant_id,request_id,call_key))
                db.commit()
            else:
                count=db.execute("SELECT count(*) FROM runner_sdk_calls WHERE tenant_id=? AND request_id=?",(service.tenant_id,request_id)).fetchone()[0]
                if count>=16: raise PlatformOperationError("Runner invocation SDK call budget exhausted.")
                recovered = _completed_generation_for_retry(db,service.tenant_id,request_id,call_key) if method=='ai.generate_json' else None
                if recovered is not None:
                    result = json.loads(decrypt_secret(recovered))
                    used = db.execute('SELECT COALESCE(SUM(length(result_secret)),0) FROM runner_sdk_calls WHERE tenant_id=? AND request_id=?',
                                      (service.tenant_id,request_id)).fetchone()[0]
                    if used+len(recovered)>12_000_000:
                        raise PlatformOperationError('Runner SDK result storage budget exhausted.')
                    db.execute("INSERT INTO runner_sdk_calls VALUES (?,?,?,'succeeded',?,?)",
                               (service.tenant_id,request_id,call_key,recovered,time.time()))
                    db.commit()
                    return result
                db.execute("INSERT INTO runner_sdk_calls VALUES (?,?,?,'running',NULL,?)",(service.tenant_id,request_id,call_key,time.time()))
                db.commit()
        except BaseException:
            db.rollback();raise
    try:
        if method=="ai.generate_json":
            if set(params)-{"instructions","context","schema","max_output"} or not 1<=int(params.get("max_output",6000))<=6000:
                raise PlatformValidationError("AI SDK request exceeds its permitted output budget.")
            result=sdk.ai.generate_json(**params)
        elif method=="http.get":
            if set(params)-{"url","max_bytes","timeout_seconds"} or not 1<=int(params.get("max_bytes",1_000_000))<=2_000_000 or not 1<=float(params.get("timeout_seconds",15))<=20:
                raise PlatformValidationError("HTTP SDK request exceeds its read budget.")
            response=sdk.http.get(**params)
            result={"status_code":response.get("status_code"),"content_type":(response.get("headers") or {}).get("content-type",""),
                    "body_base64":base64.b64encode(response["body"]).decode()}
        else:
            if set(params)-{"media_id","max_bytes"} or not 1<=int(params.get("max_bytes",4_000_000))<=4_000_000:
                raise PlatformValidationError("Managed media SDK request exceeds its read budget.")
            body=sdk.media.read_managed(**params)
            result={"body_base64":base64.b64encode(body).decode()}
        sealed=encrypt_secret(json.dumps(result,ensure_ascii=False,allow_nan=False))
    except Exception:
        with service.store.connection() as db:
            db.execute("UPDATE runner_sdk_calls SET state='failed' WHERE tenant_id=? AND request_id=? AND call_key=?",(service.tenant_id,request_id,call_key));db.commit()
        raise PlatformOperationError("Runner SDK call failed; inspect its invocation before retrying.") from None
    with service.store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        used=db.execute("SELECT COALESCE(SUM(length(result_secret)),0) FROM runner_sdk_calls WHERE tenant_id=? AND request_id=?",(service.tenant_id,request_id)).fetchone()[0]
        if used+len(sealed)>12_000_000:
            db.execute("UPDATE runner_sdk_calls SET state='failed' WHERE tenant_id=? AND request_id=? AND call_key=?",(service.tenant_id,request_id,call_key));db.commit()
            raise PlatformOperationError("Runner SDK result storage budget exhausted.")
        db.execute("UPDATE runner_sdk_calls SET state='succeeded',result_secret=? WHERE tenant_id=? AND request_id=? AND call_key=?",(sealed,service.tenant_id,request_id,call_key));db.commit()
    return result


def oauth_grants(db, *, tenant_id, project_id, client_id, authorization_id):
    """Recheck the exact OAuth access authorization behind this invocation."""
    row=db.execute("""SELECT g.grant_id,g.admin_user_id,g.approved_scopes_json,t.scopes_json
        FROM mcp_oauth_access_tokens t
        JOIN mcp_oauth_grants g ON g.grant_id=t.grant_id
        JOIN mcp_oauth_clients c ON c.client_id=g.client_id
        JOIN mcp_oauth_refresh_families f ON f.family_id=t.family_id AND f.grant_id=g.grant_id
        JOIN users u ON u.id=g.admin_user_id
        JOIN tenant_memberships m ON m.user_id=u.id AND m.tenant_id=?
        JOIN tenant_projects p ON p.tenant_id=m.tenant_id AND p.project_id=?
        WHERE t.token_hash=? AND g.actor_id=? AND t.revoked_at_epoch IS NULL
          AND t.expires_at_epoch>? AND f.revoked_at_epoch IS NULL AND f.expires_at_epoch>?
          AND g.revoked_at IS NULL AND c.disabled_at IS NULL AND u.is_active=1
          AND u.role='admin' AND m.is_active=1 AND m.role IN ('owner','admin') AND p.status='active'""",
        (tenant_id,project_id,authorization_id,client_id,time.time(),time.time())).fetchone()
    if row is None:raise PlatformOperationError("OAuth execution delegation expired, was revoked or is outside this project.")
    from app.services.mcp_environments import bound_tenant
    isolated_tenant = bound_tenant(db,row['grant_id'],row['admin_user_id'])
    if isolated_tenant and isolated_tenant != tenant_id:
        raise PlatformOperationError("OAuth delegation belongs to a different isolated environment.")
    return frozenset(json.loads(row["approved_scopes_json"])) & frozenset(json.loads(row["scopes_json"]))


def scoped_sdk(service,identity:dict,*,request_id:str):
    request=IntegrationWorkerInvocationStore(service.store,tenant_id=service.tenant_id).get_for_runner(request_id,integration_id=identity["integration_id"])
    if request["status"]!="running" or request["worker_id"]!=identity["runner_id"]:
        raise PlatformNotFoundError("SDK request is outside this runner's active invocation.")
    context=request.get("_context") or {}
    snapshot=(request.get("_kwargs") or {}).get("_lynewright_sdk_actor") or {}
    if not context.get("project_id") or not snapshot.get("client_id"):
        raise PlatformOperationError("SDK calls require a project-scoped caller delegation.")
    def actor(value):
        return CapabilityActor(client_id=str(value["client_id"]),name="Scoped runner caller",client_type=str(value.get("client_type") or "mcp"),
            permission_mode=str(value.get("permission_mode") or "restricted"),granted_capabilities=frozenset(value.get("granted_capabilities") or []),
            enabled=bool(value.get("enabled",True)),tenant_id=service.tenant_id,project_ids=(context["project_id"],))
    original=actor(snapshot)
    grants=allowed_capabilities(original)
    if original.client_type == "mcp-oauth":
        with service.store.connection() as db:
            grants &= oauth_grants(db,tenant_id=service.tenant_id,project_id=context["project_id"],
                client_id=original.client_id,authorization_id=str(snapshot.get("authorization_id") or ""))
    elif original.client_type == "automation" and original.client_id.startswith("line:"):
        with service.store.connection() as db:
            run=db.execute("SELECT 1 FROM line_runs WHERE tenant_id=? AND project_id=? AND id=? AND status='running' AND archived_at IS NULL",
                (service.tenant_id,context["project_id"],original.client_id.removeprefix("line:"))).fetchone()
        if run is None:raise PlatformOperationError("Production line execution is no longer active in this project.")
    elif original.client_type != "human":
        with service.store.connection() as db:
            current=db.execute("SELECT * FROM platform_clients WHERE id=? AND tenant_id=? AND enabled=1",(original.client_id,service.tenant_id)).fetchone()
        if current is None or not is_usable(current) or context["project_id"] not in json.loads(current["project_ids_json"] or "[]"):
            raise PlatformOperationError("Caller delegation was revoked or is outside this project.")
        current_actor=actor({"client_id":current["id"],"permission_mode":current["permission_mode"],"granted_capabilities":json.loads(current["granted_capabilities_json"] or "[]")})
        grants &= allowed_capabilities(current_actor)
    else:
        user_id=original.client_id.removeprefix("human:")
        if not user_id.isdigit(): raise PlatformOperationError("Human execution delegation is invalid.")
        with service.store.connection() as db:
            member=db.execute("SELECT m.role FROM tenant_memberships m JOIN users u ON u.id=m.user_id WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND u.is_active=1",(service.tenant_id,int(user_id))).fetchone()
        if member is None or member["role"] not in {"owner","admin","editor"}:
            raise PlatformOperationError("Human execution delegation is no longer authorized.")
    caller=CapabilityActor(original.client_id,original.name,original.client_type,"custom",grants,tenant_id=service.tenant_id,project_ids=original.project_ids)
    registry=IntegrationRegistry(service.store,tenant_id=service.tenant_id)
    sdk=IntegrationSDKFactory(service.store,tenant_id=service.tenant_id,
        connections=ConnectionProfileService(service.store,tenant_id=service.tenant_id,registry=registry)).create(
        caller=caller,integration_id=identity["integration_id"],connection_id=context.get("connection_id") or None,
        project_id=context["project_id"],request_id=request_id,invocation_context=context_from_dict(context))
    return sdk
