"""Private account-backed structured generation runner; no host mounts or shell API."""
from __future__ import annotations
import hashlib,hmac,json,os,queue,re,secrets,signal,subprocess,threading,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

ROOT=Path(os.environ.get("RUNNER_DATA_DIR","/data"));ROOT.mkdir(parents=True,exist_ok=True)
HOME=Path(os.environ.get("CODEX_HOME","/data/account"));HOME.mkdir(parents=True,exist_ok=True)
TOKEN=os.environ.get("LYNEWRIGHT_CODEX_RUNNER_TOKEN","")
if len(TOKEN)<32: raise RuntimeError("Runner authentication is not configured")
ENV={k:v for k,v in os.environ.items() if k not in {"LYNEWRIGHT_CODEX_RUNNER_TOKEN","OPENAI_API_KEY"}}
ENV.update(CODEX_HOME=str(HOME),HOME=str(ROOT),TERM="dumb",NO_COLOR="1")
LOCK=threading.RLock();SLOTS=threading.BoundedSemaphore(1);PROCESSES={};FLOWS={};ACTIVE=set()
ID=re.compile(r"^[a-zA-Z0-9_-]{1,128}$")

def status():
 r=subprocess.run(["codex","login","status"],env=ENV,capture_output=True,timeout=12)
 return {"logged_in":r.returncode==0,"auth_mode":"chatgpt_account"}

def state_path(job):
 if not ID.fullmatch(job): raise ValueError("Invalid job")
 return ROOT/"jobs"/job/"state.json"

def save(job,value):
 p=state_path(job);p.parent.mkdir(parents=True,exist_ok=True)
 t=p.with_suffix(".tmp");t.write_text(json.dumps(value),encoding="utf-8");t.replace(p)

def load(job):
 p=state_path(job)
 return json.loads(p.read_text()) if p.exists() else None

def models():
 """Discover the signed-in account's live picker catalog without starting a turn."""
 if not status()["logged_in"]:
  raise ValueError("Sign in to Codex in Settings first")
 process=subprocess.Popen(["codex","app-server"],env=ENV,stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                          text=True,start_new_session=True)
 messages=queue.Queue(maxsize=256)
 deadline=time.monotonic()+20
 def read_messages():
  try:
   while True:
    line=process.stdout.readline(1048577)
    if not line or len(line)>1048576:break
    messages.put(line,timeout=1)
  except (OSError,ValueError,queue.Full):pass
 def send(value):
  process.stdin.write(json.dumps(value)+"\n");process.stdin.flush()
 def receive(request_id):
  while True:
   remaining=deadline-time.monotonic()
   if remaining<=0:raise ValueError("Codex model discovery timed out")
   try:message=json.loads(messages.get(timeout=remaining))
   except queue.Empty:raise ValueError("Codex model discovery timed out") from None
   if message.get("id")!=request_id:continue
   if "error" in message:raise ValueError("Codex model discovery failed")
   result=message.get("result")
   if not isinstance(result,dict):raise ValueError("Invalid Codex model catalog")
   return result
 threading.Thread(target=read_messages,daemon=True).start()
 try:
  send({"id":0,"method":"initialize","params":{"clientInfo":{"name":"lynewright","title":"Lynewright","version":"0.1.0"}}})
  receive(0)
  send({"method":"initialized","params":{}})
  rows=[];cursor=None;seen=set()
  for request_id in range(1,14):
   params={"limit":100,"includeHidden":False}
   if cursor:params["cursor"]=cursor
   send({"id":request_id,"method":"model/list","params":params})
   page=receive(request_id)
   for row in page.get("data",[]):
    if not isinstance(row,dict) or row.get("hidden"):continue
    model_id=row.get("model") or row.get("id")
    if not isinstance(model_id,str) or model_id in seen:continue
    seen.add(model_id)
    rows.append({"id":model_id,"name":row.get("displayName") or model_id,
                 "efforts":[e["reasoningEffort"] for e in row.get("supportedReasoningEfforts",[]) if isinstance(e,dict) and isinstance(e.get("reasoningEffort"),str)],
                 "default_effort":row.get("defaultReasoningEffort") or ""})
   cursor=page.get("nextCursor")
   if not cursor:break
  else:raise ValueError("Codex model catalog exceeds pagination limit")
  if not rows:raise ValueError("Codex returned no available models")
  return {"models":rows}
 finally:
  if process.poll() is None:
   try:os.killpg(process.pid,signal.SIGTERM)
   except ProcessLookupError:pass
  try:process.wait(timeout=2)
  except subprocess.TimeoutExpired:
   os.killpg(process.pid,signal.SIGKILL);process.wait()
  process.stdin.close();process.stdout.close()

def device_worker(fid,p):
 text=""
 try:
  for line in p.stdout:
   text=(text+line)[-4000:];plain=re.sub(r"\x1b\[[0-9;]*[A-Za-z]","",text)
   url=re.search(r"https://auth\.openai\.com/[A-Za-z0-9_./?=&%-]+",plain)
   code=re.search(r"\b([A-Z0-9]{4,8}-[A-Z0-9]{4,8})\b",plain)
   if url and code:
    with LOCK:FLOWS[fid].update(verification_url=url.group(0),user_code=code.group(1))
  rc=p.wait(timeout=5)
  with LOCK:FLOWS[fid]["state"]="completed" if rc==0 and status()["logged_in"] else "failed"
 except Exception:
  with LOCK:FLOWS[fid]["state"]="failed"

def begin_device():
 with LOCK:
  for fid,f in FLOWS.items():
   if f["state"]=="pending" and f["expires_at"]>time.time():return fid
  if status()["logged_in"]:raise ValueError("Already signed in. Sign out before switching accounts.")
  fid=secrets.token_urlsafe(16);p=subprocess.Popen(["codex","login","--device-auth"],env=ENV,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,start_new_session=True)
  FLOWS[fid]={"flow_id":fid,"state":"pending","expires_at":time.time()+900,"process":p}
  threading.Thread(target=device_worker,args=(fid,p),daemon=True).start()
  def expire():
   with LOCK:
    if FLOWS[fid]["state"]=="pending":
     FLOWS[fid]["state"]="expired"
     try:os.killpg(p.pid,signal.SIGTERM)
     except ProcessLookupError:pass
  timer=threading.Timer(900,expire);timer.daemon=True;timer.start()
 return fid

def flow(fid):
 with LOCK:
  f=FLOWS.get(fid)
  if not f:raise ValueError("Login flow was not found")
  return {k:v for k,v in f.items() if k not in {"process","expires_at"}}|{"expires_in":max(0,int(f["expires_at"]-time.time()))}

# ---- OpenCode CLI: API-key providers, keys kept on the runner volume only -------------------
OC=ROOT/"opencode";OC_KEYS=OC/"keys.json"
OC_BUILTIN={"opencode","openrouter","deepseek","anthropic","openai","google","groq","mistral","xai"}
OC_ID=re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$");OC_MODEL=re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,159}$")
OC_ENV=dict(ENV,XDG_DATA_HOME=str(OC/"data"),XDG_CONFIG_HOME=str(OC/"config"),XDG_CACHE_HOME=str(OC/"cache"),XDG_STATE_HOME=str(OC/"state"),OPENCODE_DISABLE_AUTOUPDATE="1")

def oc_keys():
 try:value=json.loads(OC_KEYS.read_text())
 except (OSError,ValueError):value={}
 return value if isinstance(value,dict) else {}

def oc_write_keys(keys):
 OC.mkdir(parents=True,exist_ok=True);t=OC_KEYS.with_suffix(".tmp")
 t.write_text(json.dumps(keys));os.chmod(t,0o600);t.replace(OC_KEYS)
 # Built-in providers read OpenCode's own credential store.
 auth=OC/"data"/"opencode"/"auth.json";auth.parent.mkdir(parents=True,exist_ok=True)
 a=auth.with_suffix(".tmp");a.write_text(json.dumps({p:{"type":"api","key":v["key"]} for p,v in keys.items() if p in OC_BUILTIN}));os.chmod(a,0o600);a.replace(auth)

def oc_public():
 return {"providers":[{"id":p,"kind":"builtin" if p in OC_BUILTIN else "openai_compatible","base_url":v.get("base_url",""),"models":v.get("models",[])} for p,v in sorted(oc_keys().items())]}

def oc_save_key(value):
 pid=str(value.get("provider") or "").strip().lower();key=str(value.get("api_key") or "").strip()
 if not OC_ID.fullmatch(pid) or not 8<=len(key)<=400 or any(c.isspace() for c in key):raise ValueError("Invalid provider or key")
 entry={"key":key}
 if pid not in OC_BUILTIN:
  base=str(value.get("base_url") or "").strip().rstrip("/");models=value.get("models") or []
  if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?",base):raise ValueError("Custom providers need an https base URL")
  if not isinstance(models,list) or not 1<=len(models)<=20 or not all(isinstance(m,str) and OC_MODEL.fullmatch(m) and "/" not in m for m in models):raise ValueError("List 1-20 model ids")
  entry.update(base_url=base,models=models)
 with LOCK:keys=oc_keys();keys[pid]=entry;oc_write_keys(keys)
 return oc_public()

def oc_remove_key(value):
 pid=str(value.get("provider") or "").strip().lower()
 with LOCK:keys=oc_keys();keys.pop(pid,None);oc_write_keys(keys)
 return oc_public()

def oc_config(directory,system_prompt):
 keys=oc_keys();deny={"edit":"deny","bash":"deny","webfetch":"deny"}
 config={"$schema":"https://opencode.ai/config.json","autoupdate":False,"share":"disabled","permission":deny,
  "agent":{"lynewright":{"mode":"primary","description":"Structured JSON generation","prompt":system_prompt,"tools":{"*":False},"permission":deny}},
  "provider":{p:{"npm":"@ai-sdk/openai-compatible","name":p,"options":{"baseURL":v["base_url"],"apiKey":"{env:LW_OC_KEY_"+p.replace("-","_").upper()+"}"},
                 "models":{m:{"name":m,"reasoning":True} for m in v["models"]}} for p,v in keys.items() if p not in OC_BUILTIN}}
 (directory/"opencode.json").write_text(json.dumps(config))
 return dict(OC_ENV,**{"LW_OC_KEY_"+p.replace("-","_").upper():v["key"] for p,v in keys.items() if p not in OC_BUILTIN})

def oc_models():
 keys=oc_keys()
 if not keys:raise ValueError("Add an OpenCode provider key in Settings first")
 directory=ROOT/"opencode-models";directory.mkdir(parents=True,exist_ok=True)
 env=oc_config(directory,"List models.")
 env["PWD"]=str(directory)
 r=subprocess.run(["opencode","models"],cwd=directory,env=env,capture_output=True,text=True,timeout=60)
 rows=[line.strip() for line in r.stdout.splitlines() if "/" in line and line.split("/",1)[0] in keys and OC_MODEL.fullmatch(line.strip())]
 if not rows:raise ValueError("OpenCode listed no models for the configured providers")
 return {"models":[{"id":m,"name":m,"efforts":[],"default_effort":""} for m in rows[:500]]}

def oc_json(text):
 text=text.strip()
 fenced=re.fullmatch(r"```(?:json)?\s*(.*?)\s*```",text,re.S)
 if fenced:text=fenced.group(1)
 start,end=text.find("{"),text.rfind("}")
 if start<0 or end<start:raise ValueError("OpenCode returned no JSON object")
 return json.loads(text[start:end+1])

def oc_work(directory,payload,timeout):
 model=str(payload.get("cli_model") or "").strip()
 if not OC_MODEL.fullmatch(model) or "/" not in model:raise ValueError("Choose an OpenCode model as provider/model")
 if model.split("/",1)[0] not in oc_keys():raise ValueError("No key is configured for this OpenCode provider")
 system=payload["system_prompt"]+"\n\nReturn ONLY one JSON object that matches this JSON schema. No prose, no code fences.\nSCHEMA:\n"+json.dumps(payload["json_schema"],ensure_ascii=False)
 env=oc_config(directory,system)
 user=payload["user_prompt"]
 if len(user.encode())>120000:raise ValueError("Prompt too large for OpenCode")
 # OpenCode resolves its project from $PWD, not the process cwd: pin both to the job folder.
 env["PWD"]=str(directory)
 command=["opencode","run","--pure","--print-logs","--log-level","ERROR","--format","json","--dir",str(directory),"--agent","lynewright","--title","lynewright","-m",model]
 effort=str(payload.get("cli_reasoning_effort") or "").strip().lower()
 if effort:command+=["--variant",effort]
 command+=[user]
 with (directory/"events.jsonl").open("wb") as log:
  err=(directory/"opencode.log").open("wb")
  process=subprocess.Popen(command,cwd=directory,env=env,stdin=subprocess.DEVNULL,stdout=log,stderr=err,start_new_session=True)
  err.close()
  return process,effort

def oc_result(directory):
 texts,error,tokens=[],"",{}
 for line in (directory/"events.jsonl").read_text(errors="replace").splitlines():
  try:event=json.loads(line)
  except ValueError:continue
  part=event.get("part") or {}
  if event.get("type")=="text" and isinstance(part.get("text"),str):texts.append(part["text"])
  elif event.get("type")=="step_finish" and isinstance(part.get("tokens"),dict):tokens=part["tokens"]
  elif event.get("type")=="error":
   err=event.get("error") or {};error=str((err.get("data") or {}).get("message") or err.get("name") or "OpenCode error")[:200]
 if error and not texts:
  detail=""
  try:
   for line in (directory/"opencode.log").read_text(errors="replace").splitlines():
    if "level=ERROR" in line:
     m=re.search(r'(?:error|message)="?([^"]{4,200})',line)
     if m:detail=m.group(1);break
  except OSError:pass
  raise ValueError(("OpenCode: "+error+(" ("+detail+")" if detail else ""))[:200])
 return oc_json("".join(texts)),tokens

# ---- Antigravity CLI (agy): Google-account sign-in from the dashboard, every tool denied --------
AG=ROOT/"antigravity";AG_TOKEN=AG/".gemini"/"antigravity-cli"/"antigravity-oauth-token"
AG_ENV=dict(ENV,HOME=str(AG))
AG_MODEL=re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
# Strict review plus deny rules: headless runs refuse files, URLs, commands and MCP. Only Google's
# own search tool has no rule, and it can only send text to Google, which already has the prompt.
AG_SETTINGS={"toolPermission":"strict","allowNonWorkspaceAccess":False,"permissions":{"deny":[
 "read_file(*)","write_file(*)","read_url(*)","execute_url(*)","command(*)","unsandboxed(*)","mcp(*)"]}}
AG_FLOWS={}

def ag_prepare():
 settings=AG/".gemini"/"antigravity-cli"/"settings.json";settings.parent.mkdir(parents=True,exist_ok=True)
 t=settings.with_suffix(".tmp");t.write_text(json.dumps(AG_SETTINGS));t.replace(settings)

def ag_status():
 return {"logged_in":AG_TOKEN.exists(),"auth_mode":"google_account"}

def ag_read(fid,fd):
 text=""
 try:
  while True:
   try:chunk=os.read(fd,4096)
   except OSError:break
   if not chunk:break
   text=(text+chunk.decode(errors="replace"))[-8000:]
   plain=re.sub(r"\x1b\[[0-9;?]*[A-Za-z]","",text)
   url=re.search(r"https://accounts\.google\.com/o/oauth2/[^\s\"']+",plain)
   with LOCK:
    if url and not AG_FLOWS[fid].get("verification_url"):AG_FLOWS[fid]["verification_url"]=url.group(0)
    if "authentication failed" in plain.lower():AG_FLOWS[fid]["error"]="Google rejected the code; start again"
 finally:
  p=AG_FLOWS[fid]["process"]
  try:rc=p.wait(timeout=30)
  except subprocess.TimeoutExpired:rc=-1
  with LOCK:AG_FLOWS[fid]["state"]="completed" if rc==0 and AG_TOKEN.exists() else "failed"
  try:os.close(fd)
  except OSError:pass

def ag_begin():
 import pty
 with LOCK:
  for fid,f in AG_FLOWS.items():
   if f["state"]=="pending" and f["expires_at"]>time.time():return fid
  if AG_TOKEN.exists():raise ValueError("Already signed in. Sign out before switching accounts.")
  ag_prepare();workspace=AG/"login";workspace.mkdir(parents=True,exist_ok=True)
  # agy waits for the pasted code only on a terminal, so the sign-in runs on a pseudo-terminal.
  master,slave=pty.openpty()
  p=subprocess.Popen(["agy","-p","Reply with the word ok","--output-format","json"],cwd=workspace,env=AG_ENV,
                     stdin=slave,stdout=slave,stderr=slave,start_new_session=True)
  os.close(slave)
  fid=secrets.token_urlsafe(16)
  AG_FLOWS[fid]={"flow_id":fid,"state":"pending","expires_at":time.time()+900,"process":p,"fd":master}
  threading.Thread(target=ag_read,args=(fid,master),daemon=True).start()
  def expire():
   with LOCK:
    if AG_FLOWS[fid]["state"]=="pending":
     AG_FLOWS[fid]["state"]="expired"
     try:os.killpg(p.pid,signal.SIGTERM)
     except ProcessLookupError:pass
  timer=threading.Timer(900,expire);timer.daemon=True;timer.start()
 return fid

def ag_flow(fid):
 with LOCK:
  f=AG_FLOWS.get(fid)
  if not f:raise ValueError("Sign-in was not found; start again")
  return {k:v for k,v in f.items() if k not in {"process","fd","expires_at"}}|{"expires_in":max(0,int(f["expires_at"]-time.time()))}

def ag_code(value):
 fid=str(value.get("flow_id") or "");code=str(value.get("code") or "").strip()
 if not re.fullmatch(r"[A-Za-z0-9/_.~-]{8,512}",code):raise ValueError("Paste the code exactly as Google shows it")
 with LOCK:
  f=AG_FLOWS.get(fid)
  if not f or f["state"]!="pending":raise ValueError("This sign-in is no longer waiting; start again")
  os.write(f["fd"],(code+"\r").encode())
 deadline=time.monotonic()+90
 while time.monotonic()<deadline:
  state=ag_flow(fid)
  if state["state"]!="pending":return state
  time.sleep(.5)
 return ag_flow(fid)

def ag_logout():
 with LOCK:
  if any(PROCESSES.values()):raise ValueError("Wait for active generations before signing out")
  for path in (AG/".gemini"/"antigravity-cli").glob("antigravity-oauth-token*"):path.unlink(missing_ok=True)
 return ag_status()

def ag_models():
 if not AG_TOKEN.exists():raise ValueError("Sign in to Antigravity in Settings first")
 ag_prepare();workspace=AG/"models";workspace.mkdir(parents=True,exist_ok=True)
 r=subprocess.run(["agy","models"],cwd=workspace,env=AG_ENV,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=60)
 rows=[]
 for line in r.stdout.splitlines():
  slug,_,name=line.partition("\t")
  if AG_MODEL.fullmatch(slug.strip()):rows.append({"id":slug.strip(),"name":name.strip() or slug.strip(),"efforts":[],"default_effort":""})
 if not rows:raise ValueError("Antigravity listed no models for this account")
 return {"models":rows}

def ag_work(directory,payload,timeout):
 if not AG_TOKEN.exists():raise ValueError("Sign in to Antigravity in Settings first")
 model=str(payload.get("cli_model") or "").strip()
 if model and not AG_MODEL.fullmatch(model):raise ValueError("Invalid Antigravity model")
 prompt=payload["system_prompt"]+"\n\n"+payload["user_prompt"]
 if len(prompt.encode())>120000:raise ValueError("Prompt too large for Antigravity")
 ag_prepare()
 # An empty workspace per job: nothing secret is reachable even by allowed reads.
 workspace=directory/"workspace";workspace.mkdir(parents=True,exist_ok=True)
 command=["agy","-p",prompt,"--output-format","json","--json-schema",json.dumps(payload["json_schema"]),
          "--print-timeout",f"{max(10,timeout-5)}s"]
 if model:command+=["--model",model]
 effort=str(payload.get("cli_reasoning_effort") or "").strip().lower()
 if effort:command+=["--effort",effort]
 with (directory/"result.json").open("wb") as out:
  err=(directory/"antigravity.log").open("wb")
  process=subprocess.Popen(command,cwd=workspace,env=AG_ENV,stdin=subprocess.DEVNULL,stdout=out,stderr=err,start_new_session=True)
  err.close()
 return process,effort

def ag_result(directory):
 try:envelope=json.loads((directory/"result.json").read_text(errors="replace"))
 except ValueError:raise ValueError("Antigravity returned no result") from None
 if envelope.get("status")!="SUCCESS":
  raise ValueError(("Antigravity: "+str(envelope.get("error") or envelope.get("status") or "failed"))[:200])
 value=envelope.get("structured_output")
 if not isinstance(value,dict):value=oc_json(str(envelope.get("response") or ""))
 return value,envelope.get("usage") or {}

def work(job,payload):
 with SLOTS:
  started=time.monotonic();directory=state_path(job).parent
  if (load(job) or {}).get("state")=="cancelled":
   with LOCK:ACTIVE.discard(job)
   return
  try:
   timeout=min(900,max(10,int(payload.get("timeout_seconds",180))))
   backend=str(payload.get("cli_backend") or "codex")
   if backend in {"opencode","antigravity"}:
    save(job,{"job_id":job,"state":"running"})
    name="OpenCode" if backend=="opencode" else "Antigravity"
    process,effort=(oc_work if backend=="opencode" else ag_work)(directory,payload,timeout)
    with LOCK:PROCESSES[job]=process
    try:process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
     os.killpg(process.pid,signal.SIGKILL);process.wait();raise ValueError(name+" generation timed out")
    if (load(job) or {}).get("state")=="cancelled":return
    value,tokens=(oc_result if backend=="opencode" else ag_result)(directory)
    if not isinstance(value,dict):raise ValueError(name+" result must be an object")
    if len(json.dumps(value))>256000:raise ValueError(name+" result exceeds limit")
    save(job,{"job_id":job,"state":"completed","result":value,"model":payload.get("cli_model"),"reasoning_effort":effort,
              "latency_ms":round((time.monotonic()-started)*1000),"tokens":tokens})
    return
   if not status()["logged_in"]:raise ValueError("Sign in to Codex in Settings first")
   schema=directory/"schema.json";schema.write_text(json.dumps(payload["json_schema"]))
   result=directory/"result.json"
   model=str(payload.get("cli_model") or "").strip();effort=str(payload.get("cli_reasoning_effort") or "medium")
   if model and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}",model):raise ValueError("Invalid model")
   if effort not in {"minimal","low","medium","high","xhigh","max","ultra"}:raise ValueError("Invalid reasoning effort")
   command=["codex","exec","--ephemeral","--ignore-user-config","--skip-git-repo-check","--sandbox","read-only","-c",'approval_policy="never"',"-c",'features.shell_tool=false',"-c",'features.exec_tool=false',"-c",f'model_reasoning_effort="{effort}"',"--json","-C",str(directory),"--output-schema",str(schema),"--output-last-message",str(result)]
   if model:command += ["--model",model]
   command += ["-"]
   prompt="Return only JSON matching the supplied schema. Do not use tools or read files.\nSYSTEM:\n"+payload["system_prompt"]+"\nUSER:\n"+payload["user_prompt"]
   save(job,{"job_id":job,"state":"running"})
   with (directory/"events.jsonl").open("wb") as log:
    process=subprocess.Popen(command,env=ENV,stdin=subprocess.PIPE,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    with LOCK:PROCESSES[job]=process
    try:process.communicate(prompt.encode(),timeout=min(900,max(10,int(payload.get("timeout_seconds",180)))))
    except subprocess.TimeoutExpired:
     os.killpg(process.pid,signal.SIGKILL);process.wait();raise ValueError("Codex generation timed out")
   previous=load(job) or {}
   if previous.get("state")=="cancelled":return
   if process.returncode!=0 or not result.exists():raise ValueError("Codex generation failed; check account access and selected model")
   if result.stat().st_size>256000:raise ValueError("Codex result exceeds limit")
   value=json.loads(result.read_text());
   if not isinstance(value,dict):raise ValueError("Codex result must be an object")
   save(job,{"job_id":job,"state":"completed","result":value,"model":model,"reasoning_effort":effort,"latency_ms":round((time.monotonic()-started)*1000)})
  except Exception as exc:
   save(job,{"job_id":job,"state":"failed","failure_kind":"runner_failed","error":str(exc)[:200] if isinstance(exc,ValueError) else "Codex runner operation failed"})
  finally:
   with LOCK:
    PROCESSES.pop(job,None);ACTIVE.discard(job)

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def send_json(self,code,value):
  body=json.dumps(value).encode();self.send_response(code);self.send_header("Content-Type","application/json");self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
 def authorized(self):return hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN)
 def do_GET(self):
  if not self.authorized():return self.send_json(401,{"error":"Authentication required"})
  try:
   if self.path=="/health":return self.send_json(200,{"status":"ok"})
   if self.path=="/v1/codex/auth":return self.send_json(200,status())
   if self.path=="/v1/codex/models":return self.send_json(200,models())
   if self.path=="/v1/opencode/auth":return self.send_json(200,oc_public())
   if self.path=="/v1/opencode/models":return self.send_json(200,oc_models())
   if self.path=="/v1/antigravity/auth":return self.send_json(200,ag_status())
   if self.path=="/v1/antigravity/models":return self.send_json(200,ag_models())
   if self.path.startswith("/v1/antigravity/auth/flow/"):return self.send_json(200,ag_flow(self.path.rsplit("/",1)[1]))
   if self.path.startswith("/v1/codex/auth/device/"):return self.send_json(200,flow(self.path.rsplit("/",1)[1]))
   match=re.fullmatch(r"/v1/codex/structured/([a-zA-Z0-9_-]+)",self.path)
   if match:
    value=load(match[1]);return self.send_json(200 if value else 404,value or {"error":"Job not found"})
   self.send_json(404,{"error":"Not found"})
  except ValueError as exc:
   if self.path.startswith(("/v1/opencode/","/v1/antigravity/")):return self.send_json(400,{"error":str(exc)[:200]})
   self.send_json(503,{"error":"Codex account service is unavailable"})
  except Exception:self.send_json(503,{"error":"Codex account service is unavailable"})
 def do_POST(self):
  if not self.authorized():return self.send_json(401,{"error":"Authentication required"})
  try:
   length=int(self.headers.get("Content-Length","0"))
   if not 0<=length<=256000:raise ValueError("Request too large")
   self.connection.settimeout(20)
   value=json.loads(self.rfile.read(length) or b"{}")
   if self.path=="/v1/codex/auth/device":
    fid=begin_device();deadline=time.monotonic()+12
    while time.monotonic()<deadline:
     f=flow(fid)
     if f.get("user_code") or f["state"]!="pending":break
     time.sleep(.15)
    return self.send_json(200,flow(fid))
   if self.path=="/v1/opencode/keys":return self.send_json(200,oc_save_key(value))
   if self.path=="/v1/antigravity/auth/begin":
    fid=ag_begin();deadline=time.monotonic()+20
    while time.monotonic()<deadline:
     f=ag_flow(fid)
     if f.get("verification_url") or f["state"]!="pending":break
     time.sleep(.2)
    return self.send_json(200,ag_flow(fid))
   if self.path=="/v1/antigravity/auth/code":return self.send_json(200,ag_code(value))
   if self.path=="/v1/antigravity/auth/logout":return self.send_json(200,ag_logout())
   if self.path=="/v1/opencode/keys/remove":return self.send_json(200,oc_remove_key(value))
   if self.path=="/v1/codex/auth/logout":
    with LOCK:
     if PROCESSES:raise ValueError("Wait for active generations before signing out")
    subprocess.run(["codex","logout"],env=ENV,capture_output=True,timeout=15,check=True);return self.send_json(200,{"logged_in":False})
   if self.path=="/v1/codex/structured":
    if not isinstance(value.get("json_schema"),dict):raise ValueError("JSON schema required")
    for key in ["system_prompt","user_prompt"]:
     if not isinstance(value.get(key),str) or len(value[key])>96000:raise ValueError("Invalid prompt")
    key=str(value.get("idempotency_key") or "")
    if not key or len(key)>200:raise ValueError("Idempotency key required")
    job="cs_"+hashlib.sha256(key.encode()).hexdigest()[:32]
    fingerprint=hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()
    with LOCK:
     old=load(job)
     if old and old.get("state") in {"failed","cancelled"}:
      # A failed or cancelled job is retried, not replayed: same request, fresh run.
      old=None
     if old:
      if (state_path(job).parent/"fingerprint").read_text()!=fingerprint:raise ValueError("Idempotency key conflict")
      return self.send_json(200,{"job_id":job,"state":old["state"]})
     if len(ACTIVE)>=1:raise ValueError("Runner is busy; try again later")
     ACTIVE.add(job)
     save(job,{"job_id":job,"state":"queued"});(state_path(job).parent/"fingerprint").write_text(fingerprint)
     threading.Thread(target=work,args=(job,value),daemon=True).start()
    return self.send_json(202,{"job_id":job,"state":"queued"})
   match=re.fullmatch(r"/v1/codex/structured/([a-zA-Z0-9_-]+)/cancel",self.path)
   if match:
    with LOCK:
     p=PROCESSES.get(match[1])
     if p:
      try:os.killpg(p.pid,signal.SIGTERM)
      except ProcessLookupError:pass
     previous=load(match[1])
     if previous and previous.get("state") not in {"completed","failed"}:save(match[1],{"job_id":match[1],"state":"cancelled"})
    return self.send_json(200,{"state":"cancelled"})
   self.send_json(404,{"error":"Not found"})
  except ValueError as exc:
   self.send_json(400,{"error":str(exc)[:200] if self.path.startswith(("/v1/opencode/","/v1/antigravity/")) else "Invalid or unavailable runner request"})
  except (TypeError,KeyError):self.send_json(400,{"error":"Invalid or unavailable runner request"})
  except Exception:self.send_json(503,{"error":"Codex runner service is unavailable"})

# Interrupted jobs are not silently replayed after restart (external spend may have happened).
for path in (ROOT/"jobs").glob("*/state.json"):
 try:
  value=json.loads(path.read_text())
  if value.get("state") in {"queued","running"}:save(value["job_id"],{"job_id":value["job_id"],"state":"failed","error":"Runner restarted during generation; outcome is indeterminate","failure_kind":"indeterminate"})
 except (OSError,ValueError,KeyError):pass
if __name__=="__main__":ThreadingHTTPServer(("0.0.0.0",8787),Handler).serve_forever()
