"""Find and store openly licensed pictures for a list of entries; no AI drawing.

Providers, in order: Openverse (no key), then Pexels and Pixabay when their
API key credentials exist. Every request goes through the host's guarded
outbound HTTP with Lynewright's own descriptive User-Agent. Only licences
that allow commercial use are kept. Each stored file carries its licence,
creator, source page and attribution text in ``assets.json``.
"""
from __future__ import annotations

import contextvars
import hashlib
import io
import json
import os
import re
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import zipfile
from typing import Any, Callable
from urllib.parse import urlsplit

from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformValidationError


OPENVERSE = "https://api.openverse.org/v1/images/"
PEXELS = "https://api.pexels.com/v1/search"
PIXABAY = "https://pixabay.com/api/"
# BioCartoon: open-licensed illustrations behind a stateless JSON-RPC (MCP) endpoint, no key needed.
# Collections kept: those with an open licence; OpenMoji is CC BY-SA and would only be held.
BIOCARTOON_MCP = "https://mcp.biocartoon.com/mcp"
BIOCARTOON_SOURCES = ["bioicons", "bioart", "servier", "scidraw", "healthicons", "user", "noto"]
# Asked in this order; LYNEWRIGHT_ASSET_SEARCH_PROVIDERS gives another order or leaves some out.
DEFAULT_PROVIDERS = ("openverse", "pixabay", "pexels", "biocartoon")
# Licence policy: CC0, PDM and CC BY are used (attribution is recorded). CC BY-SA
# is HELD, never used by default: its share-alike terms need an owner decision.
# NC, ND and unknown licences are never requested.
ALLOWED_LICENSES = ("cc0", "pdm", "by", "apache", "mit", "bsd")
HELD_LICENSES = ("by-sa",)
COMMERCIAL_LICENSES = ("cc0", "pdm", "by", "by-sa")   # the Openverse licence filter: Creative Commons codes only
OPENVERSE_PAGE_SIZE = 20
RELEVANCE_THRESHOLD = 0.5
MIN_RASTER_SIDE = 400
MAX_ASPECT = 2.5
MAX_IMAGE_BYTES = 8_000_000
# The bundle feeds the render executor, whose input files are capped at
# 20 MB; downloads stop below that so every stored picture fits.
MAX_TOTAL_BYTES = 19_000_000
BUNDLE_MAX_BYTES = 20_000_000
# The host stops an in-process call after its execution budget; the search
# finishes well inside it and lists unreached beats in missing[] instead.
EXECUTION_BUDGET_SECONDS = 150
TIME_BUDGET_SECONDS = 115.0
BEAT_WORKERS = 4
DOWNLOAD_TIMEOUT_SECONDS = 15
# v2: entries written before the licence gate may hold share-alike or vector files.
CACHE_PREFIX = "asset-cache-v2-"
CANDIDATES_PER_PROVIDER = 8
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/svg+xml": "svg"}
LICENSE_URLS = {
    "pexels": "https://www.pexels.com/license/",
    "pixabay": "https://pixabay.com/service/license-summary/",
}

_BEAT = {
    "type": "object", "additionalProperties": False, "required": ["beat_id", "query"],
    "properties": {
        "beat_id": {"type": "string", "pattern": r"^[A-Za-z0-9_.-]{1,64}$"},
        "query": {"type": "string", "minLength": 2, "maxLength": 120},
        "kind": {"type": "string", "enum": ["photo", "illustration", "svg"], "default": "photo"},
        "max": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
        "alt_query": {"type": "string", "minLength": 2, "maxLength": 120},
        "caption_text": {"type": "string", "maxLength": 2000},
        "context_text": {"type": "string", "maxLength": 500},
    },
}


def provider_order() -> tuple[str, ...]:
    chosen = [name.strip().lower() for name in os.getenv("LYNEWRIGHT_ASSET_SEARCH_PROVIDERS", "").split(",") if name.strip()]
    unknown = sorted(set(chosen) - set(DEFAULT_PROVIDERS))
    if unknown:
        raise PlatformOperationError(f"LYNEWRIGHT_ASSET_SEARCH_PROVIDERS names unknown sources: {', '.join(unknown)}.")
    return tuple(dict.fromkeys(chosen)) or DEFAULT_PROVIDERS


class AssetSearch:
    operation_schemas = {
        "asset_search": {
            "type": "object", "additionalProperties": False, "required": ["beats"],
            "properties": {"beats": {"type": "array", "minItems": 1, "maxItems": 24, "items": _BEAT}},
            "caller_capability": "network:use", "read_only": False, "risk_class": "SAFE_OPERATION",
            "description": "For each entry (a beat with an id and a query), find openly licensed pictures (Openverse, Pixabay and Pexels when their keys are stored, BioCartoon; the server sets the order), download and store them as media with licence, creator and attribution, and write assets.json. Only CC0, public-domain and CC BY pictures are used; CC BY-SA is held and reported. Each candidate is scored against the query and context and weak matches are rejected. Beats without a usable picture are listed in missing[]. No AI image generation.",
        },
    }

    # Read by the host for providers that implement invoke_with_lifecycle; it
    # raises this operation's budget above the 30-second default without
    # changing the activated manifest.
    execution_timeout_seconds = EXECUTION_BUDGET_SECONDS
    # Replaces the budget above at call time (app.services.runtime_limits).
    execution_timeout_limit = "asset_search_budget_seconds"

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock

    def invoke_with_lifecycle(self, callback: Callable[[], Any], *_args: Any, **_kwargs: Any) -> Any:
        return callback()

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        if operation != "asset_search":
            raise PlatformValidationError("Unsupported asset operation.")
        beats = payload.get("beats")
        if not isinstance(beats, list) or not 1 <= len(beats) <= 24:
            raise PlatformValidationError("asset_search needs 1 to 24 beats.")
        ids = [str((beat or {}).get("beat_id") or "") for beat in beats]
        if len(set(ids)) != len(ids) or not all(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item) for item in ids):
            raise PlatformValidationError("Each beat needs a unique beat_id.")
        return _Run(sdk, self._clock).run(beats)


class _Run:
    def __init__(self, sdk: Any, clock: Callable[[], float]) -> None:
        self.sdk = sdk
        self.clock = clock
        self.deadline = clock() + _search_seconds()
        self.total_bytes = 0
        self.lock = threading.Lock()
        self.files: dict[str, bytes] = {}
        self.cache_index = self._cache_index()
        self.seen_sources: set[str] = set()
        self.order = provider_order()
        self.providers: dict[str, str] = {name: "available" if name in self.order else "skipped: switched off"
                                         for name in ("openverse", "biocartoon")}
        self._bc_lock = threading.Lock()
        self.keys: dict[str, str | None] = {}
        for name in ("pexels", "pixabay"):
            self.providers[name] = "skipped: switched off" if name not in self.order else "available" if self._has_key(name) else f"skipped: no {name}_api_key credential stored"

    # -- credentials ---------------------------------------------------------

    def _has_key(self, provider: str) -> bool:
        try:
            return bool(self.sdk.credentials.use_declared(f"{provider}_api_key", lambda key: bool(key)))
        except PlatformNotFoundError:
            return False

    def _with_key(self, provider: str, call: Callable[[str], Any]) -> Any:
        return self.sdk.credentials.use_declared(f"{provider}_api_key", call)

    # -- flow -------------------------------------------------------------------

    def run(self, beats: list[dict[str, Any]]) -> dict[str, Any]:
        assets: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=BEAT_WORKERS, thread_name_prefix="asset-beat") as pool:
            futures = [pool.submit(contextvars.copy_context().run, self._beat, beat) for beat in beats]
            outcomes = [future.result() for future in futures]
        for found_entry, missing_entry in outcomes:
            if found_entry is not None:
                assets.append(found_entry)
            if missing_entry is not None:
                missing.append(missing_entry)
        document = {
            "schema_version": 1,
            "generator": "lynewright.asset_search",
            "assets": assets,
            "missing": missing,
            "providers": {name: ("used" if state == "available" else state) for name, state in self.providers.items()},
        }
        body = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
        media = self.sdk.media.upload_artifact(name="assets.json", content_type="application/json", body=body)
        reference = {"artifact_id": media["media_id"], "media_id": media["media_id"],
                     "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
        bundle_body = self._bundle(body)
        bundle_media = self.sdk.media.upload_artifact(name="assets.zip", content_type="application/zip", body=bundle_body)
        bundle = {"artifact_id": bundle_media["media_id"], "media_id": bundle_media["media_id"],
                  "sha256": hashlib.sha256(bundle_body).hexdigest(), "bytes": len(bundle_body),
                  "files": ["assets.json", *sorted(self.files)]}
        picture_items = [{"label": f"{a['beat_id']}: {item['title'] or a['query']} ({item['license']}, {item['provider']})",
                          "media_id": item["media_id"]} for a in assets for item in a["items"]]
        return {
            **document,
            "document": document,
            "found": sum(len(a["items"]) for a in assets),
            "missing_count": len(missing),
            "bundle": bundle,
            "artifacts": [reference, {key: bundle[key] for key in ("artifact_id", "media_id", "sha256", "bytes")}],
            "items": [{"label": "assets.json (licences and attribution)", "media_id": media["media_id"]}, *picture_items],
        }

    def _beat(self, beat: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        beat_id = str(beat["beat_id"])
        kind = str(beat.get("kind") or "photo")
        wanted = int(beat.get("max") or 1)
        query = " ".join(str(beat["query"]).split())
        entry = {"beat_id": beat_id, "query": query, "kind": kind}
        context = " ".join(str(beat.get(name) or "") for name in ("caption_text", "context_text"))
        cached = self._from_cache(beat_id, query, kind, wanted)
        if cached is not None:
            return {**entry, "items": cached}, None
        found: list[dict[str, Any]] = []
        tried: list[str] = []
        reasons: list[str] = []
        alt = " ".join(str(beat.get("alt_query") or "").split())
        plan = self._plan(kind)
        for search_query in (query, alt):
            if not search_query or len(found) >= wanted:
                continue
            for provider, search_kind, second_pass in plan:
                if len(found) >= wanted:
                    break
                if second_pass and found:
                    continue   # the photo pass is only a fallback when nothing was found yet
                self._fill(provider, search_kind, beat_id=beat_id, query=search_query, context=context, wanted=wanted,
                           found=found, tried=tried, reasons=reasons, second_pass=second_pass)
        if len(found) >= wanted:
            self._save_cache(query, kind, wanted, found)
        found_entry = {**entry, "items": found} if found else None
        missing_entry = None
        if len(found) < wanted:
            missing_entry = {**entry, "wanted": wanted, "found": len(found), "tried": tried,
                             "reason": "; ".join(dict.fromkeys(reasons)) or "no candidate could be downloaded and verified"}
        return found_entry, missing_entry

    def _plan(self, kind: str) -> list[tuple[str, str, bool]]:
        """(source, kind to ask for, only a fallback) in the order of the setting."""
        pixabay_kinds = {"svg": ["vector"], "illustration": ["vector", "illustration"]}.get(kind, ["photo"])
        plan: list[tuple[str, str, bool]] = []
        for name in self.order:
            plan += [(name, k, False) for k in (pixabay_kinds if name == "pixabay" else [kind])]
            if name == "openverse" and kind == "illustration":
                plan.append((name, "photo", True))
        return plan

    def _fill(self, provider: str, kind: str, *, beat_id: str, query: str, context: str, wanted: int,
              found: list[dict[str, Any]], tried: list[str], reasons: list[str], second_pass: bool = False) -> None:
        with self.lock:
            state = self.providers[provider]
        if state != "available":
            if not state.startswith("skipped: no") and not second_pass:
                reasons.append(f"{provider}: {state}")
            return
        if provider == "pexels" and kind != "photo":
            return
        if self.clock() >= self.deadline:
            reasons.append("time budget used up; Retry continues from the beats already found")
            return
        label = f"{provider} (photo fallback)" if second_pass else provider
        if provider not in tried:
            tried.append(provider)
        try:
            candidates = self._search(provider, query, kind)
        except _RateLimited as exc:
            with self.lock:
                self.providers[provider] = f"rate limited (retry after {exc.retry_after} s)"
            reasons.append(f"{label}: rate limited")
            return
        except PlatformOperationError as exc:
            reasons.append(f"{label}: {exc}")
            return
        held = [c for c in candidates if c.get("license") in HELD_LICENSES]
        if held:
            reasons.append(f"{label}: {len(held)} CC BY-SA result(s) held for owner review, not used")
        candidates = [c for c in candidates if c.get("license") not in HELD_LICENSES]
        candidates, rejected = _rank(candidates, query, context, kind)
        if rejected:
            reasons.append(f"{label}: {rejected}")
        if not candidates and not held and not rejected:
            reasons.append(f"{label}: no results with an allowed licence")
        for candidate in candidates:
            if len(found) >= wanted:
                break
            if self.clock() >= self.deadline:
                reasons.append("time budget used up; Retry continues from the beats already found")
                break
            stored = self._store(candidate, beat_id=beat_id, index=len(found))
            if stored is not None:
                stored["relevance"] = candidate.get("score")
                found.append(stored)

    # -- cache: a Retry reuses beats already downloaded ------------------------

    @staticmethod
    def _cache_name(query: str, kind: str, wanted: int) -> str:
        key = hashlib.sha256(f"{query.lower()}|{kind}|{wanted}".encode("utf-8")).hexdigest()[:24]
        return f"{CACHE_PREFIX}{key}.json"

    def _cache_index(self) -> dict[str, str]:
        index: dict[str, str] = {}
        try:
            records = self.sdk.media.list()
        except Exception:
            return index
        for record in records or []:
            name = str(record.get("name") or "")
            if name.startswith(CACHE_PREFIX) and name not in index:  # newest first
                index[name] = str(record.get("id") or record.get("media_id") or "")
        return index

    def _from_cache(self, beat_id: str, query: str, kind: str, wanted: int) -> list[dict[str, Any]] | None:
        media_id = self.cache_index.get(self._cache_name(query, kind, wanted))
        if not media_id:
            return None
        try:
            items = json.loads(self.sdk.media.read_managed(media_id, max_bytes=500_000).decode("utf-8"))
            if not isinstance(items, list) or len(items) < wanted:
                return None
            if not all(_cache_item_allowed(item, kind) for item in items[:wanted]):
                return None  # a cached file that the current policy would refuse is never reused
            reused = []
            for index, item in enumerate(items[:wanted]):
                body = self.sdk.media.read_managed(str(item["media_id"]), max_bytes=MAX_IMAGE_BYTES)
                if hashlib.sha256(body).hexdigest() != item.get("sha256"):
                    return None
                path = f"pics/{beat_id}-{index + 1}.{IMAGE_TYPES[str(item['content_type'])]}"
                with self.lock:
                    if self.total_bytes + len(body) > MAX_TOTAL_BYTES:
                        return None
                    self.total_bytes += len(body)
                    self.files[path] = body
                    self.seen_sources.add(str(item.get("file_url") or ""))
                reused.append({**item, "file": path, "cached": True})
            return reused
        except Exception:
            return None

    def _save_cache(self, query: str, kind: str, wanted: int, items: list[dict[str, Any]]) -> None:
        try:
            body = json.dumps([{k: v for k, v in item.items() if k not in {"file", "cached"}} for item in items],
                              ensure_ascii=False).encode("utf-8")
            self.sdk.media.upload_artifact(name=self._cache_name(query, kind, wanted),
                                           content_type="application/json", body=body)
        except Exception:
            pass  # a cache write must never fail the search

    def _bundle(self, assets_json: bytes) -> bytes:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("assets.json", assets_json)
            for path, data in sorted(self.files.items()):
                archive.writestr(path, data)
        body = output.getvalue()
        if len(body) > BUNDLE_MAX_BYTES:
            raise PlatformOperationError("The picture bundle exceeds 20 MB; ask for fewer pictures per call.")
        return body

    # -- providers ------------------------------------------------------------

    def _get_json(self, url: str, *, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        response = self.sdk.http.request(url, method="GET", params=params, headers=headers or {},
                                         max_bytes=2_000_000, timeout_seconds=20)
        status = int(response.get("status_code", 0))
        if status == 429:
            raise _RateLimited(_retry_after(response.get("headers") or {}))
        if status in (401, 403):
            raise PlatformOperationError("the API key was rejected")
        if status != 200:
            raise PlatformOperationError(f"search returned HTTP {status}")
        try:
            return json.loads(bytes(response.get("body") or b"").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlatformOperationError("search returned an invalid document") from exc

    def _search_biocartoon(self, query: str) -> list[dict[str, Any]]:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search_assets", "arguments": {"query": query[:100], "limit": 12, "sources": BIOCARTOON_SOURCES}}}
        with self._bc_lock:   # one request at a time to the free hosted endpoint
            response = self.sdk.http.request(BIOCARTOON_MCP, method="POST", json_body=body,
                                             headers={"Accept": "application/json, text/event-stream"},
                                             max_bytes=2_000_000, timeout_seconds=20)
        status = int(response.get("status_code", 0))
        if status == 429:
            raise _RateLimited(_retry_after(response.get("headers") or {}))
        if status != 200:
            raise PlatformOperationError(f"search returned HTTP {status}")
        try:
            document = json.loads(bytes(response.get("body") or b"").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlatformOperationError("search returned an invalid document") from exc
        result = document.get("result") or {}
        if result.get("isError"):
            raise PlatformOperationError("the asset search service reported an error")
        results = []
        for item in (result.get("structuredContent") or {}).get("assets") or []:
            code = _biocartoon_license(item.get("license"))
            url = str(item.get("url") or "")
            if not code or not url:
                continue
            results.append({
                "provider": "biocartoon", "download_url": url, "title": str(item.get("title") or ""),
                "creator": str(item.get("author") or item.get("source_name") or ""), "creator_url": "",
                "license": code, "license_version": str(item.get("license") or ""), "license_url": "",
                "source_url": url, "foreign_landing_url": url, "source_provider": str(item.get("source") or "biocartoon"),
                "attribution": str(item.get("credit") or "") or f"\"{item.get('title') or 'Untitled'}\" ({item.get('license') or 'open licence'}), BioCartoon",
                "width": item.get("width"), "height": item.get("height"), "filetype": "",
                "tags": [str(t) for t in (item.get("tags") or [])][:30],
                "category": str(item.get("category") or ""),
            })
        return results

    def _search(self, provider: str, query: str, kind: str) -> list[dict[str, Any]]:
        if provider == "biocartoon":
            return self._search_biocartoon(query)
        if provider == "openverse":
            params = {"q": query, "license": ",".join(COMMERCIAL_LICENSES), "page_size": str(OPENVERSE_PAGE_SIZE),
                      "mature": "false"}
            if kind == "svg":
                params["extension"] = "svg"
            else:
                params["category"] = "photograph" if kind == "photo" else "illustration,digitized_artwork"
            data = self._get_json(OPENVERSE, params=params)
            results = []
            for item in data.get("results") or []:
                license_code = str(item.get("license") or "").lower()
                if license_code not in COMMERCIAL_LICENSES or not item.get("url"):
                    continue
                version = str(item.get("license_version") or "")
                results.append({
                    "provider": "openverse", "download_url": str(item["url"]),
                    "title": str(item.get("title") or ""), "creator": str(item.get("creator") or ""),
                    "creator_url": str(item.get("creator_url") or ""),
                    "license": license_code, "license_version": version,
                    "license_url": str(item.get("license_url") or ""),
                    "source_url": str(item.get("foreign_landing_url") or ""),
                    "foreign_landing_url": str(item.get("foreign_landing_url") or ""),
                    "source_provider": str(item.get("source") or item.get("provider") or ""),
                    "attribution": str(item.get("attribution") or "") or _attribution(item.get("title"), item.get("creator"), license_code, version),
                    "width": item.get("width"), "height": item.get("height"),
                    "filetype": str(item.get("filetype") or "").lower(),
                    "tags": [str(t.get("name") if isinstance(t, dict) else t) for t in (item.get("tags") or [])[:30]],
                })
            return results
        if provider == "pexels":
            data = self._with_key("pexels", lambda key: self._get_json(
                PEXELS, params={"query": query, "per_page": str(CANDIDATES_PER_PROVIDER)}, headers={"Authorization": key}))
            return [{
                "provider": "pexels", "download_url": str((photo.get("src") or {}).get("large2x") or (photo.get("src") or {}).get("large") or ""),
                "title": str(photo.get("alt") or ""), "creator": str(photo.get("photographer") or ""),
                "creator_url": str(photo.get("photographer_url") or ""), "license": "pexels", "license_version": "",
                "license_url": LICENSE_URLS["pexels"], "source_url": str(photo.get("url") or ""),
                "foreign_landing_url": str(photo.get("url") or ""), "source_provider": "pexels",
                "attribution": f"Photo by {photo.get('photographer') or 'unknown'} on Pexels",
                "width": photo.get("width"), "height": photo.get("height"),
            } for photo in data.get("photos") or [] if (photo.get("src") or {})]
        image_type = {"photo": "photo", "illustration": "illustration", "svg": "vector", "vector": "vector"}[kind]
        data = self._with_key("pixabay", lambda key: self._get_json(
            PIXABAY, params={"key": key, "q": query[:100], "image_type": image_type, "safesearch": "true",
                             "min_width": "640", "per_page": str(max(3, CANDIDATES_PER_PROVIDER))}))
        return [{
            "provider": "pixabay", "download_url": str(hit.get("largeImageURL") or hit.get("webformatURL") or ""),
            "title": str(hit.get("tags") or "")[:80], "creator": str(hit.get("user") or ""), "creator_url": "",
            "tags": [t.strip() for t in str(hit.get("tags") or "").split(",") if t.strip()][:30],
            "license": "pixabay", "license_version": "", "license_url": LICENSE_URLS["pixabay"],
            "source_url": str(hit.get("pageURL") or ""), "foreign_landing_url": str(hit.get("pageURL") or ""),
            "source_provider": "pixabay", "attribution": f"Image by {hit.get('user') or 'unknown'} from Pixabay",
            "width": hit.get("imageWidth"), "height": hit.get("imageHeight"),
        } for hit in data.get("hits") or []]

    # -- download -------------------------------------------------------------

    def _store(self, candidate: dict[str, Any], *, beat_id: str, index: int) -> dict[str, Any] | None:
        url = candidate.get("download_url") or ""
        if not url.startswith("https://") or url in self.seen_sources:
            return None
        with self.lock:
            if url in self.seen_sources or self.total_bytes >= MAX_TOTAL_BYTES:
                return None
            self.seen_sources.add(url)
        try:
            response = self.sdk.http.request(url, method="GET", max_bytes=MAX_IMAGE_BYTES,
                                             timeout_seconds=DOWNLOAD_TIMEOUT_SECONDS)
        except (PlatformOperationError, PlatformValidationError):
            return None  # too large, blocked host, or network failure: try the next candidate
        if int(response.get("status_code", 0)) != 200:
            return None
        body = bytes(response.get("body") or b"")
        content_type = str(response.get("content_type") or "").split(";")[0].strip().lower()
        sniffed = _sniff(body)
        if not body or len(body) > MAX_IMAGE_BYTES or sniffed is None or (content_type in IMAGE_TYPES and content_type != sniffed):
            return None
        if sniffed == "image/svg+xml" and not _safe_svg(body):
            return None
        width, height = _dimensions(body, sniffed)
        width = width or _int(candidate.get("width"))
        height = height or _int(candidate.get("height"))
        name = f"{beat_id}-{index + 1}-{candidate['provider']}.{IMAGE_TYPES[sniffed]}"
        bundle_path = f"pics/{beat_id}-{index + 1}.{IMAGE_TYPES[sniffed]}"
        with self.lock:  # reserve the bytes before storing anything
            if self.total_bytes + len(body) > MAX_TOTAL_BYTES:
                return None
            self.total_bytes += len(body)
        media = self.sdk.media.upload_artifact(name=name, content_type=sniffed, body=body)
        with self.lock:
            self.files[bundle_path] = body
        return {
            "file": bundle_path, "media_id": media["media_id"], "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
            "content_type": sniffed, "width": width, "height": height,
            "license": candidate["license"], "license_version": candidate["license_version"],
            "license_url": candidate["license_url"], "creator": candidate["creator"],
            "creator_url": candidate["creator_url"], "title": candidate["title"],
            "source_url": candidate["source_url"], "foreign_landing_url": candidate["foreign_landing_url"],
            "attribution": candidate["attribution"], "provider": candidate["provider"],
            "source_provider": candidate["source_provider"], "file_url": url,
            "tags": [str(t)[:60] for t in (candidate.get("tags") or [])][:20], "category": str(candidate.get("category") or "")[:80],
        }


_STOP = {"the", "and", "for", "with", "from", "into", "that", "this", "are", "was"}


def _biocartoon_license(value: Any) -> str:
    """BioCartoon's stored licence string -> this module's code; '' means never use (NC, ND, unknown)."""
    raw = str(value or "").strip().lower().replace("_", "-")
    if raw in {"pd", "public domain", "pdm"}:
        return "pdm"
    if raw in {"cc0", "cc0-1.0"}:
        return "cc0"
    if raw.startswith("cc-by-sa"):
        return "by-sa"                                   # held for owner review
    if "-nc" in raw or "-nd" in raw:
        return ""
    if raw.startswith("cc-by-") or raw == "cc-by":
        return "by"
    if raw.startswith("apache"):
        return "apache"
    if raw.startswith("mit"):
        return "mit"
    if raw.startswith("bsd"):
        return "bsd"
    return ""


def _cache_item_allowed(item: Any, kind: str) -> bool:
    """The licence/file policy applied to an entry read back from the cache."""
    if not isinstance(item, dict):
        return False
    license_code = str(item.get("license") or "").lower()
    if license_code not in ALLOWED_LICENSES and license_code not in ("pexels", "pixabay"):
        return False
    return kind == "svg" or str(item.get("content_type") or "") != "image/svg+xml"


def _tokens(text: Any) -> set[str]:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in words if len(w) >= 3 and w not in _STOP}


def _score(candidate: dict[str, Any], query: str, context: str) -> float:
    """Deterministic 0..1 relevance of title and tags to the query (no AI).

    Recall (how much of the query the title/tags cover) dominates; precision
    (how little else the title talks about) breaks ties, so "Teapot" beats
    "Teapot handle ES" for the query "teapot". Context words only add a
    small bonus; they can never satisfy the query on their own.
    """
    wanted = _tokens(query)
    if not wanted:
        return 0.0
    title = _tokens(candidate.get("title"))
    tags = _tokens(" ".join(candidate.get("tags") or []))
    covered = {w for w in wanted if w in title or w in tags}
    recall = len(covered) / len(wanted)
    in_title = {w for w in wanted if w in title}
    precision = len(in_title) / len(title) if title else 0.0
    bonus = 0.0
    extra = _tokens(context) - wanted
    if extra:
        bonus = min(0.1, 0.02 * len((title | tags) & extra))
    score = round(min(1.0, 0.7 * recall + 0.3 * precision + bonus), 4)
    if recall < 1.0:
        # Every query word must be covered by the title or tags. A picture that shares one word ("control knobs" for
        # "self control", a chess board for "board member") is a wrong picture, not a weaker one: the beat
        # falls back to alt_query, then to the flat icon scene.
        score = min(score, 0.45)
    return score


def _rank(candidates: list[dict[str, Any]], query: str, context: str, kind: str) -> tuple[list[dict[str, Any]], str]:
    """Filter by file type, size and aspect, score, drop weak matches, best first."""
    kept: list[dict[str, Any]] = []
    dropped = {"type": 0, "size": 0, "weak": 0}
    best_weak = 0.0
    for candidate in candidates:
        filetype = str(candidate.get("filetype") or "")
        if kind != "svg" and filetype == "svg":
            dropped["type"] += 1  # vector files are only used when asked for
            continue
        width, height = _int(candidate.get("width")), _int(candidate.get("height"))
        if filetype != "svg" and width and height:
            if min(width, height) < MIN_RASTER_SIDE or max(width, height) / min(width, height) > MAX_ASPECT:
                dropped["size"] += 1
                continue
        score = _score(candidate, query, context)
        if score < RELEVANCE_THRESHOLD:
            dropped["weak"] += 1
            best_weak = max(best_weak, score)
            continue
        kept.append({**candidate, "score": score})
    kept.sort(key=lambda c: (-c["score"], -(min(_int(c.get("width")) or 0, _int(c.get("height")) or 0))))
    notes = []
    if dropped["weak"]:
        notes.append(f"{dropped['weak']} result(s) below the relevance threshold (best {best_weak})")
    if dropped["type"]:
        notes.append(f"{dropped['type']} vector result(s) skipped")
    if dropped["size"]:
        notes.append(f"{dropped['size']} result(s) too small or badly proportioned")
    return kept, "; ".join(notes)


class _RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"rate limited for {retry_after} s")
        self.retry_after = retry_after


def _retry_after(headers: dict[str, Any]) -> int:
    for name, value in headers.items():
        if str(name).lower() == "retry-after":
            try:
                return max(1, int(float(str(value))))
            except ValueError:
                break
    return 60


def _attribution(title: Any, creator: Any, license_code: str, version: str) -> str:
    name = {"cc0": "CC0", "pdm": "Public Domain Mark"}.get(license_code, f"CC {license_code.upper()} {version}".strip())
    return f"\"{title or 'Untitled'}\" by {creator or 'unknown'} is licensed under {name}."


def _int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _sniff(body: bytes) -> str | None:
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    head = body[:1024].lstrip().lower()
    if head.startswith(b"<?xml") or head.startswith(b"<svg") or b"<svg" in head:
        return "image/svg+xml"
    return None


def _safe_svg(body: bytes) -> bool:
    text = body.decode("utf-8", errors="replace").lower()
    return not re.search(r"<script|<foreignobject|javascript:|\son[a-z]+\s*=|<!entity|xlink:href\s*=\s*[\"']https?:", text)


def _dimensions(body: bytes, content_type: str) -> tuple[int | None, int | None]:
    try:
        if content_type == "image/png" and len(body) >= 24:
            return struct.unpack(">II", body[16:24])
        if content_type == "image/gif" and len(body) >= 10:
            return struct.unpack("<HH", body[6:10])
        if content_type == "image/webp" and len(body) >= 30:
            chunk = body[12:16]
            if chunk == b"VP8X":
                return 1 + int.from_bytes(body[24:27], "little"), 1 + int.from_bytes(body[27:30], "little")
            if chunk == b"VP8 ":
                w, h = struct.unpack("<HH", body[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if chunk == b"VP8L":
                bits = int.from_bytes(body[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if content_type == "image/jpeg":
            index = 2
            while index + 9 < len(body):
                if body[index] != 0xFF:
                    index += 1
                    continue
                marker = body[index + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    index += 2
                    continue
                length = struct.unpack(">H", body[index + 2:index + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    height, width = struct.unpack(">HH", body[index + 5:index + 9])
                    return width, height
                index += 2 + length
        if content_type == "image/svg+xml":
            head = body[:4096].decode("utf-8", errors="replace")
            box = re.search(r"viewBox\s*=\s*[\"']\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)[\s,]+([\d.]+)", head)
            if box:
                return int(float(box.group(1))), int(float(box.group(2)))
    except (struct.error, ValueError):
        pass
    return None, None


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


__all__ = ["AssetSearch", "COMMERCIAL_LICENSES"]


def _search_seconds() -> float:
    """Search time inside the admin-editable step budget (default 150 s -> 115 s)."""
    from app.services import runtime_limits
    budget = runtime_limits.get_limit(runtime_limits.ASSET_SEARCH_BUDGET)
    if budget == EXECUTION_BUDGET_SECONDS:
        return TIME_BUDGET_SECONDS
    return max(10.0, float(budget - runtime_limits.ASSET_SEARCH_HEADROOM_SECONDS))
