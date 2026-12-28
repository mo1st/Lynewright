"""Small adapters over the scoped SDK and Playwright; no host file access."""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import io
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlencode, urlsplit
import zipfile


def safe_path(value):
    path=PurePosixPath(value)
    if not isinstance(value,str) or not value or value.startswith("/") or "\\" in value or any(ord(c)<32 for c in value) or any(p in {"..","."} for p in value.split("/")) or ":" in value or len(value)>240:
        raise ValueError("Artifact paths must be safe relative POSIX paths.")
    return str(path)


PAGE_TEXT_LIMIT=6000
WIKI_TEXT_LIMIT=12000
WIKI_SKIP_SECTIONS={"see also","references","notes","further reading","external links","bibliography","sources","citations","footnotes","gallery","explanatory notes","notes and references","works cited","cited sources","general and cited references"}
WIKI_HEADING=re.compile(r"^(={2,6})\s*(.*?)\s*\1\s*$",re.M)


def clip_text(text,limit):
    if len(text)<=limit: return text
    cut=text.rfind(". ",0,limit)
    return text[:cut+1] if cut>limit//2 else text[:limit]


def wikipedia_digest_parts(extract,budget=WIKI_TEXT_LIMIT,lead_max=3000,section_max=1100,subsection_max=450):
    """Return (text, dropped): the lead plus the opening paragraphs of every section, in article
    order, within budget; dropped is True when any article text was left out.

    The first 6,000 characters of a long article hold only the lead and the first section
    (later sections used to be lost). Reference-list sections are skipped
    and do not count as dropped; headings become '## Title' lines.
    """
    heads=list(WIKI_HEADING.finditer(extract))
    lead=(extract[:heads[0].start()] if heads else extract).strip()
    pieces=[clip_text(lead,lead_max)];dropped=len(pieces[0])<len(lead);used=len(pieces[0]);skip_level=None
    for index,match in enumerate(heads):
        level=len(match.group(1));title=match.group(2)
        if skip_level is not None and level>skip_level: continue
        skip_level=None
        if title.lower() in WIKI_SKIP_SECTIONS: skip_level=level;continue
        end=heads[index+1].start() if index+1<len(heads) else len(extract)
        full=extract[match.end():end].strip()
        body=clip_text(full,section_max if level==2 else subsection_max)
        piece=("#"*level+" "+title+"\n"+body).strip()
        if used+2+len(piece)>budget: dropped=True;break
        dropped=dropped or len(body)<len(full)
        pieces.append(piece);used+=2+len(piece)
    text="\n\n".join(piece for piece in pieces if piece)
    if len(text)>budget: text=clip_text(text,budget);dropped=True
    return text,dropped


def wikipedia_digest(extract,**limits):
    return wikipedia_digest_parts(extract,**limits)[0]


def reference(media,body):
    return {"artifact_id":media["media_id"],"sha256":hashlib.sha256(body).hexdigest(),"bytes":len(body)}


def read_artifact(sdk,item):
    if not 0<int(item["bytes"])<=4_000_000: raise ValueError("Artifact exceeds this adapter's 4 MB file limit.")
    body=sdk.media.read_managed(item["artifact_id"],max_bytes=item["bytes"])
    if len(body)!=item["bytes"] or hashlib.sha256(body).hexdigest()!=item["sha256"]:
        raise ValueError("Artifact bytes do not match their declared digest.")
    return body


def unpack(body):
    result={}; total=0
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        entries=archive.infolist()
        if len(entries)>32: raise ValueError("Bundle contains too many files.")
        for item in entries:
            if item.is_dir(): continue
            path=safe_path(item.filename)
            if path in result or item.file_size>4_000_000 or (item.external_attr>>16)&0o170000==0o120000:
                raise ValueError("Bundle contains duplicate, linked or oversized entries.")
            with archive.open(item) as source: data=source.read(4_000_001)
            total+=len(data)
            if len(data)>4_000_000 or total>8_000_000: raise ValueError("Bundle expansion limit exceeded.")
            result[path]=data
    return result


def bundle(sdk,files,*,name="workspace-files.zip"):
    if not 1<=len(files)<=32: raise ValueError("A file bundle requires one to 32 files.")
    normalized={safe_path(path):body for path,body in files.items()}
    if len(normalized)!=len(files) or any(len(body)>4_000_000 for body in normalized.values()) or sum(map(len,normalized.values()))>8_000_000:
        raise ValueError("File bundle exceeds adapter limits.")
    output=io.BytesIO()
    with zipfile.ZipFile(output,"w",compression=zipfile.ZIP_DEFLATED) as archive:
        for path,body in sorted(normalized.items()): archive.writestr(path,body)
    body=output.getvalue()
    if len(body)>4_000_000: raise ValueError("Compressed file bundle exceeds the managed read limit.")
    media=sdk.media.upload_artifact(name=name,content_type="application/zip",body=body)
    return {"artifacts":[reference(media,body)],"files":sorted(normalized),"items":[{"label":name,"media_id":media["media_id"],"name":name}]}


INLINE_FILE_LIMIT=4_000_000
INLINE_TOTAL_LIMIT=7_500_000


def package(sdk,artifacts):
    """Bundle small artifacts and list large ones in manifest.json.

    Files over the 4 MB managed read limit (a rendered MP4, for example)
    already live in Lynewright as managed media; copying them is neither
    possible through a runner nor needed. They are listed by media id, size
    and digest instead, so packaging never fails because of a large video.
    """
    files={};entries=[];total=0
    for index,item in sorted(enumerate(artifacts),key=lambda pair:int(pair[1]["bytes"])):
        size=int(item["bytes"])
        label=str(item.get("label") or "")[:120]
        entry={"index":index,"artifact_id":item["artifact_id"],"sha256":item["sha256"],"bytes":size,**({"label":label} if label else {})}
        if size<=INLINE_FILE_LIMIT and total+size<=INLINE_TOTAL_LIMIT:
            body=read_artifact(sdk,item)
            name=f"artifact-{index}.zip" if zipfile.is_zipfile(io.BytesIO(body)) else f"artifact-{index}.bin"
            files[name]=body;total+=size
            entry.update(stored="inline",path=name)
        else:
            entry.update(stored="referenced",note="Kept as Lynewright managed media; too large to copy into the package.")
        entries.append(entry)
    entries.sort(key=lambda entry:entry["index"])
    files["manifest.json"]=json.dumps({"schema_version":1,"artifacts":entries},indent=2).encode("utf-8")
    result=bundle(sdk,files,name="production-package.zip")
    result["manifest"]=entries
    result["referenced"]=[entry for entry in entries if entry["stored"]=="referenced"]
    return result


class Text(HTMLParser):
    def __init__(self): super().__init__();self.parts=[];self.hidden=0
    def handle_starttag(self,tag,_attrs):
        if tag in {"script","style","noscript"}: self.hidden+=1
    def handle_endtag(self,tag):
        if tag in {"script","style","noscript"}: self.hidden=max(0,self.hidden-1)
    def handle_data(self,data):
        if not self.hidden: self.parts.append(data.strip())


class WorkspaceTools:
    def __init__(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as driver:
            if not Path(driver.chromium.executable_path).is_file():
                raise RuntimeError("Pinned runtime is missing its Chromium browser installation.")

    def invoke(self,sdk,operation,payload,*,invocation_context=None):
        if not sdk.project_id: raise ValueError("Production tools require an authorized project.")
        if operation=="write_files":
            files={item["path"]:item["content"].encode("utf-8") for item in payload["files"]}
            if len(files)!=len(payload["files"]): raise ValueError("File paths must be unique.")
            return bundle(sdk,files)
        if operation in {"generate_json","generate_files","repair_files"}:
            context=payload.get("context",{})
            if operation=="repair_files":
                if len(payload["artifacts"])!=1: raise ValueError("Repair expects one versioned file bundle.")
                files=unpack(read_artifact(sdk,payload["artifacts"][0]))
                context={**context,"files":{key:value.decode("utf-8") for key,value in files.items()},"validation_report":payload["validation_report"]}
            schema=payload.get("schema") if operation=="generate_json" else {"type":"object","additionalProperties":False,"required":["files"],"properties":{"files":{"type":"array","minItems":1,"maxItems":12,"items":{"type":"object","additionalProperties":False,"required":["path","content"],"properties":{"path":{"type":"string","maxLength":240},"content":{"type":"string","maxLength":200000}}}}}}
            instructions=payload.get("instructions") or "Repair the supplied files using the validation evidence. Return complete replacement files. Preserve the user's goal and do not introduce external network dependencies."
            value=sdk.ai.generate_json(instructions=instructions,context=context,schema=schema,max_output=6000)
            if operation!="generate_json":
                files={item["path"]:item["content"].encode("utf-8") for item in value["files"]}
                if len(files)!=len(value["files"]): raise ValueError("Generated file paths must be unique.")
                return bundle(sdk,files)
            body=json.dumps(value,ensure_ascii=False,sort_keys=True).encode()
            media=sdk.media.upload_artifact(name="generated-document.json",content_type="application/json",body=body)
            return {"document":value,"artifacts":[reference(media,body)],"items":[{"label":"Generated document","media_id":media["media_id"]}]}
        if operation=="fetch_pages":
            sources=[]
            for url in payload["urls"]:
                parsed=urlsplit(url)
                host=parsed.hostname or "unknown"
                title_path=parsed.path.removeprefix("/wiki/") if parsed.path.startswith("/wiki/") else ""
                wiki_language=host.removesuffix(".wikipedia.org")
                is_wikipedia=parsed.scheme in {"http","https"} and bool(title_path and wiki_language and host.endswith(".wikipedia.org"))
                request_url=url
                if is_wikipedia:
                    request_url=f"https://{wiki_language}.wikipedia.org/w/api.php?"+urlencode({
                        "action":"query","prop":"extracts","explaintext":1,"redirects":1,
                        "format":"json","titles":unquote(title_path),
                    })
                try:
                    response=sdk.http.get(request_url,max_bytes=1_000_000,timeout_seconds=15)
                except Exception as exc:
                    if getattr(exc,"code",None)!=413 and getattr(exc,"status_code",None)!=413 and "HTTP 413" not in str(exc):
                        raise
                    raise ValueError(f"Research source is larger than the 1 MB fetch limit: {host}") from None
                if response.get("status_code")==413:
                    raise ValueError(f"Research source is larger than the 1 MB fetch limit: {host}")
                if response.get("status_code")!=200: raise ValueError("A research source did not return a successful response.")
                body=response["body"]
                if len(body)>1_000_000: raise ValueError(f"Research source is larger than the 1 MB fetch limit: {host}")
                if is_wikipedia:
                    pages=json.loads(body).get("query",{}).get("pages",{})
                    extracted=next((page["extract"] for page in pages.values() if isinstance(page,dict) and isinstance(page.get("extract"),str)),"")
                    if not extracted: raise ValueError("Wikipedia extract did not include article text.")
                    kept,truncated=wikipedia_digest_parts(extracted)
                else:
                    text=Text();text.feed(body.decode("utf-8","replace"))
                    extracted=" ".join(filter(None,text.parts))
                    kept=extracted[:PAGE_TEXT_LIMIT];truncated=len(extracted)>PAGE_TEXT_LIMIT
                sources.append({"url":url,"text":kept,"text_truncated":truncated,"body_sha256":hashlib.sha256(body).hexdigest()})
            body=json.dumps({"sources":sources},ensure_ascii=False).encode()
            media=sdk.media.upload_artifact(name="research-sources.json",content_type="application/json",body=body)
            return {"sources":sources,"artifacts":[reference(media,body)]}
        if operation=="encyclopedia_search":
            url="https://en.wikipedia.org/w/api.php?"+urlencode({"action":"query","list":"search","srsearch":payload["query"],"srlimit":5,"format":"json","utf8":1})
            response=sdk.http.get(url,max_bytes=1_000_000,timeout_seconds=15)
            if response.get("status_code")!=200: raise ValueError("Encyclopedia search is unavailable.")
            value=json.loads(response["body"])
            if "error" in value: raise ValueError("Encyclopedia search returned an error.")
            return {"source":"Wikipedia encyclopedia search; not general web search","results":[{"title":item["title"],"url":"https://en.wikipedia.org/wiki/"+quote(item["title"].replace(" ","_")),"snippet":item.get("snippet","")} for item in value.get("query",{}).get("search",[])]}
        if operation=="browser_check": return self.browser_check(sdk,payload)
        if operation=="package_artifacts":
            return package(sdk,payload["artifacts"])
        raise ValueError("Unsupported workspace operation.")

    def browser_check(self,sdk,payload):
        files=unpack(read_artifact(sdk,payload["artifacts"][0]))
        entry=safe_path(payload.get("entrypoint","index.html"))
        if entry not in files: raise ValueError("The bundle does not contain its declared entrypoint.")
        import multiprocessing
        import signal
        context=multiprocessing.get_context("spawn")
        receive,send=context.Pipe(duplex=False)
        child=context.Process(target=_browser_child,args=(files,entry,send))
        child.start();send.close()
        try:
            if not receive.poll(65): raise TimeoutError("Browser validation exceeded its execution budget.")
            result=receive.recv()
            if "error" in result: raise RuntimeError("Browser validation could not complete.")
            findings=result["findings"];evidence=[]
            for screen in result["screens"]:
                media=sdk.media.upload_artifact(name=screen["name"],content_type="image/png",body=screen["body"])
                evidence.append(reference(media,screen["body"]))
        finally:
            receive.close()
            child.join(timeout=2)
            if child.is_alive():
                try: os.killpg(child.pid,signal.SIGKILL)
                except ProcessLookupError: pass
                child.kill();child.join(timeout=2)
        findings=findings[:16]
        report={"schema_version":1,"validator_revision":payload["validator_revision"],"artifacts":payload["artifacts"],"passed":not findings,"findings":findings,"evidence":evidence}
        return {"validation_report":report,"screenshots":evidence,"checks":["desktop/mobile render","page JavaScript errors","local HTTP resource status","horizontal overflow","document title","visible text","image alt attributes"],"limitations":["No general visual-design, accessibility or remote-service correctness guarantee."]}


def _browser_render(files,entry):
    findings=[];screens=[]
    from playwright.sync_api import sync_playwright
    with tempfile.TemporaryDirectory(prefix="browser-check-") as tmp:
        root=Path(tmp)
        for name,body in files.items():
            path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(body)
        class Handler(SimpleHTTPRequestHandler):
            def __init__(self,*args,**kwargs): super().__init__(*args,directory=tmp,**kwargs)
            def log_message(self,*_args): pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        port=server.server_address[1]
        try:
            with sync_playwright() as driver:
                browser=driver.chromium.launch(headless=True,env={key:value for key,value in os.environ.items() if not key.startswith("LYNEWRIGHT_")},args=["--disable-dev-shm-usage"])
                try:
                    for width,height,label in [(1280,800,"desktop"),(375,812,"mobile")]:
                        context=browser.new_context(viewport={"width":width,"height":height},service_workers="block",accept_downloads=False)
                        page=context.new_page();page.set_default_timeout(10000)
                        def route(request):
                            target=urlsplit(request.request.url)
                            if target.scheme=="http" and target.hostname=="127.0.0.1" and target.port==port: request.continue_()
                            else: request.abort()
                        page.route("**/*",route)
                        page.on("pageerror",lambda _err:findings.append({"code":"javascript_error","message":"Page JavaScript raised an exception.","severity":"error"}))
                        page.on("response",lambda response:findings.append({"code":"missing_asset","message":"A local page resource returned an HTTP error.","severity":"error"}) if response.status>=400 else None)
                        page.on("requestfailed",lambda _request:findings.append({"code":"failed_request","message":"A page request failed or required disallowed network access.","severity":"error"}))
                        page.goto(f"http://127.0.0.1:{port}/"+quote(entry),wait_until="networkidle",timeout=20000)
                        audit=page.evaluate("""() => ({title:document.title.trim(),body:document.body?.innerText.trim(),overflow:document.documentElement.scrollWidth>window.innerWidth+1,missingAlt:[...document.images].some(i=>!i.hasAttribute('alt'))})""")
                        for bad,code,message in [(not audit["title"],"missing_title","Page title is missing."),(not audit["body"],"empty_page","Page has no visible text."),(audit["overflow"],"horizontal_overflow",f"Horizontal overflow at {width}px."),(audit["missingAlt"],"missing_alt","An image has no alt attribute.")]:
                            if bad: findings.append({"code":code,"message":message,"severity":"error"})
                        shot=page.screenshot(full_page=False,type="png")
                        screens.append({"name":label+".png","body":shot});context.close()
                finally: browser.close()
        finally: server.shutdown();server.server_close()
    return {"findings":findings[:16],"screens":screens}


def _browser_child(files,entry,pipe):
    try:
        os.setsid()
        for key in tuple(os.environ):
            if key.startswith("LYNEWRIGHT_"): os.environ.pop(key,None)
        pipe.send(_browser_render(files,entry))
    except Exception:
        pipe.send({"error":"browser_check_failed"})
    finally:
        pipe.close()
