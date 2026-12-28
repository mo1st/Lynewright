"""asset_search against mocked Openverse, Pexels and Pixabay."""
from __future__ import annotations

import json
import struct
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from app.integrations.asset_search.manifest import ASSET_SEARCH_MANIFEST
from app.integrations.asset_search.provider import AssetSearch, _dimensions, _safe_svg, _sniff
from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformValidationError

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 640, 480) + b"\x08\x02\x00\x00\x00" + b"\x00" * 64
JPEG = (b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9
        + b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", 1080, 1920) + b"\x03" + b"\x00" * 9 + b"\xff\xd9")
SECRET = "pixabay-secret-key"


def openverse_result(n, *, license_code="by", url=None):
    return {"title": f"Bicycle {n}", "creator": "Bob", "creator_url": "https://flickr.com/bob",
            "license": license_code, "license_version": "2.0",
            "license_url": "https://creativecommons.org/licenses/by/2.0/",
            "foreign_landing_url": f"https://flickr.com/photos/{n}", "url": url or f"https://live.staticflickr.com/{n}.png",
            "attribution": f'"Bicycle {n}" by Bob is licensed under CC BY 2.0.', "source": "flickr",
            "width": 640, "height": 480}


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, url, *, method, params=None, headers=None, json_body=None, max_bytes, timeout_seconds):
        self.calls.append({"url": url, "method": method, "json": json_body, "params": params or {}, "headers": headers or {}, "max_bytes": max_bytes})
        assert "User-Agent" not in (headers or {})
        handler = self.routes.get(url) or self.routes.get(urlsplit(url).hostname)
        if handler is None:
            return {"status_code": 404, "headers": {}, "body": b"", "content_type": ""}
        return handler(url, params or {}, headers or {})


def json_reply(value, status=200, headers=None):
    return {"status_code": status, "headers": headers or {}, "content_type": "application/json", "body": json.dumps(value).encode()}


def image_reply(body, content_type="image/png"):
    return lambda *_a: {"status_code": 200, "headers": {}, "content_type": content_type, "body": body}


def make_sdk(http, keys=()):
    uploads = []

    def use_declared(name, operation):
        assert name in {"pexels_api_key", "pixabay_api_key"}
        if name.split("_")[0] not in keys:
            raise PlatformNotFoundError("Credential not found.")
        return operation(SECRET)

    def upload(*, name, content_type, body):
        uploads.append({"name": name, "content_type": content_type, "body": body})
        return {"media_id": f"med_{len(uploads):03d}"}

    sdk = SimpleNamespace(http=http, credentials=SimpleNamespace(use_declared=use_declared),
                          media=SimpleNamespace(upload_artifact=upload))
    return sdk, uploads


@pytest.fixture(autouse=True)
def _fixed_order(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_ASSET_SEARCH_PROVIDERS", "pixabay,openverse,pexels")


def run(sdk, beats):
    return AssetSearch().invoke(sdk, "asset_search", {"beats": beats})


def test_manifest_and_schema():
    assert ASSET_SEARCH_MANIFEST["credential_refs"] == ["pexels_api_key", "pixabay_api_key"]
    schema = AssetSearch.operation_schemas["asset_search"]
    assert schema["properties"]["beats"]["items"]["properties"]["kind"]["enum"] == ["photo", "illustration", "svg"]


def test_openverse_result_is_downloaded_stored_and_attributed():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda _u, params, _h: json_reply({"results": [openverse_result(1), openverse_result(2)]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, uploads = make_sdk(http)
    result = run(sdk, [{"beat_id": "b1", "query": "bicycle", "kind": "photo", "max": 2}])
    search = http.calls[0]["params"]
    assert search["license"] == "cc0,pdm,by,by-sa" and search["category"] == "photograph"
    [beat] = result["assets"]
    first = beat["items"][0]
    assert first | {"media_id": None, "sha256": None} == first | {"media_id": None, "sha256": None}
    assert (first["license"], first["creator"], first["width"], first["height"], first["provider"]) == ("by", "Bob", 640, 480, "openverse")
    assert first["source_url"] == "https://flickr.com/photos/1" and "CC BY 2.0" in first["attribution"]
    assert len(beat["items"]) == 2 and result["missing"] == []
    assert result["providers"]["pexels"].startswith("skipped: no pexels_api_key")
    assets_json = json.loads(uploads[-2]["body"])
    assert uploads[-2]["name"] == "assets.json" and assets_json["assets"][0]["items"][0]["media_id"] == "med_001"
    names = {f"med_{i + 1:03d}": u["name"] for i, u in enumerate(uploads)}
    assert names[result["artifacts"][0]["artifact_id"]] == "assets.json"


def test_non_commercial_licences_and_bad_files_are_skipped_then_listed_missing():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [
            openverse_result(1, license_code="by-nc"),
            openverse_result(2, url="http://insecure.example/2.png"),
            openverse_result(3, url="https://html.example/3.png"),
        ]}),
        "html.example": image_reply(b"<html>not an image</html>", "text/html"),
    })
    sdk, uploads = make_sdk(http)
    result = run(sdk, [{"beat_id": "b1", "query": "bicycle"}])
    assert result["assets"] == [] and uploads[-2]["name"] == "assets.json"
    [missing] = result["missing"]
    assert missing["beat_id"] == "b1" and missing["query"] == "bicycle" and missing["tried"] == ["openverse"]


def test_pexels_and_pixabay_used_only_with_keys_and_key_never_leaks():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": []}),
        "https://api.pexels.com/v1/search": lambda _u, _p, headers: json_reply({"photos": []}) if headers.get("Authorization") == SECRET else json_reply({}, 401),
        "https://pixabay.com/api/": lambda _u, params, _h: json_reply({"hits": [{
            "largeImageURL": "https://pixabay.com/get/x.jpg", "user": "ann", "pageURL": "https://pixabay.com/photos/brick-1/",
            "tags": "brick, close up", "imageWidth": 1080, "imageHeight": 1920}]}),
        "pixabay.com": image_reply(JPEG, "image/jpeg"),
    })
    sdk, _ = make_sdk(http, keys=("pexels", "pixabay"))
    result = run(sdk, [{"beat_id": "b1", "query": "brick close up"}])
    item = result["assets"][0]["items"][0]
    assert (item["provider"], item["license"], item["width"], item["height"]) == ("pixabay", "pixabay", 1920, 1080)  # the file header wins over API metadata
    assert item["attribution"] == "Image by ann from Pixabay"
    assert SECRET not in json.dumps(result)
    # Pixabay is first in this order; with a usable hit the other sources are not called at all.
    assert [c["url"] for c in http.calls][0] == "https://pixabay.com/api/"
    assert not any(c["url"] in ("https://api.openverse.org/v1/images/", "https://api.pexels.com/v1/search") for c in http.calls)


def test_openverse_rate_limit_stops_that_provider_for_the_run():
    hits = []
    http = FakeHTTP({"https://api.openverse.org/v1/images/": lambda *_a: hits.append(1) or json_reply({}, 429, {"Retry-After": "120"})})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "a", "query": "bicycle"}, {"beat_id": "b", "query": "brick close up"}])
    assert len(hits) == 1
    assert result["providers"]["openverse"] == "rate limited (retry after 120 s)"
    assert [m["beat_id"] for m in result["missing"]] == ["a", "b"]
    assert "rate limited" in result["missing"][1]["reason"]


def test_svg_kind_uses_extension_filter_and_rejects_scripted_svg():
    bad = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><script>alert(1)</script></svg>'
    good = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 80"><rect width="5" height="5"/></svg>'
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [
            openverse_result(1, url="https://bad.example/1.svg"), openverse_result(2, url="https://good.example/2.svg")]}),
        "bad.example": image_reply(bad, "image/svg+xml"),
        "good.example": image_reply(good, "image/svg+xml"),
    })
    sdk, uploads = make_sdk(http)
    result = run(sdk, [{"beat_id": "s", "query": "bicycle", "kind": "svg"}])
    assert http.calls[0]["params"]["extension"] == "svg"
    item = result["assets"][0]["items"][0]
    assert item["file_url"] == "https://good.example/2.svg" and (item["width"], item["height"]) == (120, 80)
    assert uploads[0]["content_type"] == "image/svg+xml"


def test_download_size_limit_is_passed_to_the_guarded_http():
    http = FakeHTTP({"https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [openverse_result(1)]}),
                     "live.staticflickr.com": image_reply(PNG)})
    sdk, _ = make_sdk(http)
    run(sdk, [{"beat_id": "b", "query": "bicycle"}])
    assert http.calls[1]["max_bytes"] == 8_000_000


def test_mismatched_content_type_is_refused():
    http = FakeHTTP({"https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [openverse_result(1)]}),
                     "live.staticflickr.com": image_reply(PNG, "image/jpeg")})
    sdk, _ = make_sdk(http)
    assert run(sdk, [{"beat_id": "b", "query": "bicycle"}])["missing"][0]["beat_id"] == "b"


@pytest.mark.parametrize("beats", [[], [{"beat_id": "a", "query": "x y"}, {"beat_id": "a", "query": "x y"}],
                                   [{"beat_id": "bad id!", "query": "x y"}]])
def test_invalid_beats_are_refused(beats):
    sdk, _ = make_sdk(FakeHTTP({}))
    with pytest.raises(PlatformValidationError):
        run(sdk, beats)


def test_helpers():
    assert _sniff(PNG) == "image/png" and _sniff(JPEG) == "image/jpeg" and _sniff(b"hello") is None
    assert _dimensions(PNG, "image/png") == (640, 480) and _dimensions(JPEG, "image/jpeg") == (1920, 1080)
    assert not _safe_svg(b'<svg onload="x()"></svg>') and _safe_svg(b"<svg><g/></svg>")


def test_bundle_zip_holds_assets_json_and_pictures_with_file_paths():
    import io
    import zipfile

    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [openverse_result(1), openverse_result(2)]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, uploads = make_sdk(http)
    result = run(sdk, [{"beat_id": "b1", "query": "bicycle", "max": 2}, {"beat_id": "b2", "query": "brick close up"}])
    bundle = result["bundle"]
    assert uploads[-1]["name"] == "assets.zip" and uploads[-1]["content_type"] == "application/zip"
    assert bundle["media_id"] == bundle["artifact_id"] == result["artifacts"][1]["artifact_id"]
    assert bundle["bytes"] == len(uploads[-1]["body"]) and len(bundle["sha256"]) == 64
    with zipfile.ZipFile(io.BytesIO(uploads[-1]["body"])) as archive:
        names = archive.namelist()
        inner = json.loads(archive.read("assets.json"))
    files = [item["file"] for beat in inner["assets"] for item in beat["items"]]
    assert files == ["pics/b1-1.png", "pics/b1-2.png"] and set(files) <= set(names)
    assert bundle["files"] == ["assets.json", *sorted(files)]
    assert result["missing"][0]["beat_id"] == "b2"  # the two PNGs were already used once


def test_bundle_exists_even_when_nothing_was_found():
    sdk, uploads = make_sdk(FakeHTTP({"https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": []})}))
    result = run(sdk, [{"beat_id": "b1", "query": "nothing here"}])
    assert result["bundle"]["files"] == ["assets.json"] and len(result["artifacts"]) == 2


# --- execution budget, parallel beats, retry cache -----------------------------

def make_cached_sdk(http):
    """An SDK whose media list and reads see earlier uploads, like the host."""
    sdk, uploads = make_sdk(http)
    sdk.media.list = lambda: [{"id": f"med_{i + 1:03d}", "name": u["name"]} for i, u in reversed(list(enumerate(uploads)))]
    sdk.media.read_managed = lambda media_id, max_bytes: uploads[int(media_id.split("_")[1]) - 1]["body"]
    return sdk, uploads


def test_operation_declares_a_150_second_budget_through_the_lifecycle_hook():
    adapter = AssetSearch()
    assert adapter.execution_timeout_seconds == 150
    assert adapter.invoke_with_lifecycle(lambda: "ran") == "ran"
    from app.integrations.asset_search import provider
    assert provider.TIME_BUDGET_SECONDS < adapter.execution_timeout_seconds - 20


def test_retry_reuses_beats_already_downloaded():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [openverse_result(1)]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, uploads = make_cached_sdk(http)
    first = run(sdk, [{"beat_id": "b1", "query": "  Bicycle  "}])
    calls_after_first = len(http.calls)
    second = run(sdk, [{"beat_id": "s1", "query": "bicycle"}])
    assert len(http.calls) == calls_after_first  # no new search or download
    item = second["assets"][0]["items"][0]
    assert item["cached"] is True and item["media_id"] == first["assets"][0]["items"][0]["media_id"]
    assert item["file"] == "pics/s1-1.png" and "pics/s1-1.png" in second["bundle"]["files"]


def test_beats_run_in_parallel_and_unreached_beats_are_missing_not_an_error():
    import threading
    import time as real_time

    from app.integrations.asset_search import provider

    active, peak = [0], [0]
    lock = threading.Lock()

    def slow_search(_url, params, _headers):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        real_time.sleep(0.05)
        with lock:
            active[0] -= 1
        return json_reply({"results": [openverse_result(params["q"].replace(" ", "-"))]})

    http = FakeHTTP({"https://api.openverse.org/v1/images/": slow_search, "live.staticflickr.com": image_reply(PNG)})
    sdk, _ = make_sdk(http)
    beats = [{"beat_id": f"b{i}", "query": f"query {i}"} for i in range(16)]
    result = run(sdk, beats)
    assert peak[0] > 1 and result["found"] == 16
    assert [a["beat_id"] for a in result["assets"]] == [f"b{i}" for i in range(16)]

    ticks = iter(range(10_000))
    late = AssetSearch(clock=lambda: next(ticks) * provider.TIME_BUDGET_SECONDS)
    sdk, _ = make_sdk(FakeHTTP({"https://api.openverse.org/v1/images/": slow_search}))
    out = late.invoke(sdk, "asset_search", {"beats": beats[:3]})
    assert out["found"] == 0 and len(out["missing"]) == 3
    assert "time budget used up" in out["missing"][0]["reason"]


def test_compiled_contribution_carries_the_150_second_budget():
    from app.services.integration_definition_compiler import IntegrationDefinitionCompiler
    from app.services.integration_lifecycle import IntegrationActivationContext

    result = IntegrationDefinitionCompiler().compile(
        {"id": ASSET_SEARCH_MANIFEST["id"], "manifest": ASSET_SEARCH_MANIFEST, "source": "bundled"})
    assert result.definition is not None, result.reason
    registered = []

    class Registry:
        def register(self, **kwargs):
            registered.append(kwargs)
            return SimpleNamespace(dispose=lambda: None)

    result.definition.activate(IntegrationActivationContext(
        integration_id=ASSET_SEARCH_MANIFEST["id"], configuration={}, contributions=Registry()))
    services = [item for item in registered if (item.get("metadata") or {}).get("operation_schemas")]
    assert services and services[0]["metadata"]["execution_timeout_seconds"] == 150


# -- licence gate, relevance and file filters ---------------------------------

def candidate(n, title, *, license_code="by", filetype="png", width=800, height=600, tags=None):
    item = openverse_result(n, license_code=license_code)
    item.update(title=title, filetype=filetype, width=width, height=height, tags=[{"name": t} for t in tags or []])
    return item


def test_share_alike_is_held_never_downloaded_and_reported():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [candidate(1, "Teapot", license_code="by-sa")]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, uploads = make_sdk(http)
    result = run(sdk, [{"beat_id": "o", "query": "teapot"}])
    assert result["assets"] == [] and result["found"] == 0
    assert not any(call["url"].startswith("https://live.") for call in http.calls)
    assert "held for owner review" in result["missing"][0]["reason"]


def test_vector_results_are_skipped_unless_svg_is_requested():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [candidate(1, "Teapot", filetype="svg")]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "o", "query": "teapot", "kind": "illustration"}])
    assert result["assets"] == [] and "vector result(s) skipped" in result["missing"][0]["reason"]


def test_best_scoring_candidate_wins_and_weak_matches_are_rejected():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [
            candidate(1, "Teapot handle ES"), candidate(2, "Teapot"), candidate(3, "Sunset over the bay")]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "o", "query": "teapot", "kind": "photo"}])
    [item] = result["assets"][0]["items"]
    assert item["title"] == "Teapot" and item["relevance"] == 1.0


def test_nothing_relevant_leaves_the_beat_missing_with_the_best_score():
    http = FakeHTTP({"https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [candidate(1, "Sunset over the bay")]})})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "o", "query": "teapot"}])
    assert result["assets"] == [] and "below the relevance threshold" in result["missing"][0]["reason"]


def test_tiny_and_extreme_rasters_are_rejected():
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [
            candidate(1, "Teapot", width=210, height=189), candidate(2, "Teapot", width=3000, height=500)]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "o", "query": "teapot"}])
    assert result["assets"] == [] and "too small or badly proportioned" in result["missing"][0]["reason"]


def test_tags_and_context_support_the_score_but_cannot_replace_the_query():
    from app.integrations.asset_search.provider import _score
    tagged = {"title": "Kitchenware", "tags": ["teapot", "tea"]}
    assert _score(tagged, "teapot", "") >= 0.7
    unrelated = {"title": "Calendar", "tags": ["desk"]}
    assert _score(unrelated, "teapot", "teapot calendar desk") < 0.5


def test_photo_search_is_the_second_pass_when_no_illustration_is_usable():
    def reply(_u, params, _h):
        if params["category"].startswith("illustration"):
            return json_reply({"results": [candidate(1, "Garden gate", filetype="svg")]})
        return json_reply({"results": [candidate(2, "Garden gate")]})
    http = FakeHTTP({"https://api.openverse.org/v1/images/": reply, "live.staticflickr.com": image_reply(PNG)})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "b", "query": "garden gate", "kind": "illustration"}])
    categories = [c["params"].get("category") for c in http.calls if "category" in c["params"]]
    assert categories == ["illustration,digitized_artwork", "photograph"]
    assert result["assets"][0]["items"][0]["title"] == "Garden gate" and result["missing"] == []


def test_cache_entries_the_policy_would_refuse_are_not_reused():
    from app.integrations.asset_search.provider import _cache_item_allowed
    assert _cache_item_allowed({"license": "cc0", "content_type": "image/webp"}, "illustration")
    assert _cache_item_allowed({"license": "by", "content_type": "image/png"}, "photo")
    assert not _cache_item_allowed({"license": "by-sa", "content_type": "image/png"}, "photo")
    assert not _cache_item_allowed({"license": "by", "content_type": "image/svg+xml"}, "illustration")
    assert _cache_item_allowed({"license": "by", "content_type": "image/svg+xml"}, "svg")
    assert not _cache_item_allowed({"license": "by-nc", "content_type": "image/png"}, "photo")
    assert not _cache_item_allowed("not a dict", "photo")


def test_a_legacy_share_alike_cache_entry_triggers_a_fresh_search():
    from app.integrations.asset_search import provider as module
    legacy = [{"media_id": "med_old", "sha256": "0" * 64, "content_type": "image/svg+xml", "license": "by-sa", "file_url": "https://x.example/a.svg"}]
    http = FakeHTTP({
        "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [candidate(1, "Teapot")]}),
        "live.staticflickr.com": image_reply(PNG),
    })
    sdk, _ = make_sdk(http)
    name = module._Run._cache_name("teapot", "photo", 1)
    sdk.media.list = lambda: [{"name": name, "id": "med_cache"}]
    sdk.media.read_managed = lambda media_id, max_bytes: json.dumps(legacy).encode()
    result = run(sdk, [{"beat_id": "o", "query": "teapot", "kind": "photo"}])
    item = result["assets"][0]["items"][0]
    assert item["license"] == "by" and not item.get("cached")


def pixabay_hit(tags, n=1):
    return {"largeImageURL": f"https://pixabay.com/get/{n}.jpg", "user": "ann", "pageURL": f"https://pixabay.com/vectors/x-{n}/",
            "tags": tags, "imageWidth": 1280, "imageHeight": 960}


def test_pixabay_vector_is_tried_before_illustration_and_openverse():
    types = []

    def reply(_u, params, _h):
        types.append(params["image_type"])
        return json_reply({"hits": [pixabay_hit("bread, dairy, food")] if params["image_type"] == "illustration" else []})
    http = FakeHTTP({"https://pixabay.com/api/": reply, "pixabay.com": image_reply(PNG)})
    sdk, _ = make_sdk(http, keys=("pixabay",))
    result = run(sdk, [{"beat_id": "c", "query": "bread", "kind": "illustration"}])
    assert types == ["vector", "illustration"] and result["found"] == 1
    assert result["assets"][0]["items"][0]["provider"] == "pixabay"
    assert not any("openverse" in c["url"] for c in http.calls)


def test_pixabay_tags_decide_relevance():
    http = FakeHTTP({"https://pixabay.com/api/": lambda *_a: json_reply({"hits": [pixabay_hit("sunset, beach, sea")]}),
                     "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": []})})
    sdk, _ = make_sdk(http, keys=("pixabay",))
    result = run(sdk, [{"beat_id": "c", "query": "bread", "kind": "photo"}])
    assert result["found"] == 0 and "below the relevance threshold" in result["missing"][0]["reason"]


def test_alt_query_is_used_when_the_first_query_finds_nothing():
    def reply(_u, params, _h):
        return json_reply({"hits": [pixabay_hit("oak, table, wood")]} if "oak" in params["q"] else {"hits": []})
    http = FakeHTTP({"https://pixabay.com/api/": reply, "pixabay.com": image_reply(PNG),
                     "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": []})})
    sdk, _ = make_sdk(http, keys=("pixabay",))
    result = run(sdk, [{"beat_id": "c", "query": "plank", "alt_query": "oak table", "kind": "photo"}])
    assert result["found"] == 1 and result["assets"][0]["items"][0]["title"].startswith("oak")


def bc_asset(n, title, tags, license_value="CC0-1.0", source="bioicons", size=(1000, 1024)):
    return {"id": f"BC{n:06d}", "source": source, "source_name": "Bioicons", "title": title, "description": "", "category": "x",
            "tags": tags, "license": license_value, "credit": f'"{title}" by Ann, {license_value}', "author": "Ann",
            "width": size[0], "height": size[1], "url": f"https://assets.biocartoon.com/{n}.png", "svg_url": f"https://assets.biocartoon.com/{n}.svg"}


def bc_reply(*assets):
    return lambda *_a: json_reply({"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False,
                                                                          "structuredContent": {"assets": list(assets)}}})


def enable_biocartoon(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_ASSET_SEARCH_PROVIDERS", "biocartoon, pixabay, openverse, pexels")


def test_biocartoon_can_be_asked_first_and_its_credit_and_licence_are_kept(monkeypatch):
    enable_biocartoon(monkeypatch)
    http = FakeHTTP({"https://mcp.biocartoon.com/mcp": bc_reply(bc_asset(1, "Table", ["table", "organ"])),
                     "assets.biocartoon.com": image_reply(PNG)})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "s", "query": "table", "kind": "illustration"}])
    first = http.calls[0]
    assert first["url"] == "https://mcp.biocartoon.com/mcp" and first["method"] == "POST"
    assert first["json"]["params"]["name"] == "search_assets" and "openmoji" not in first["json"]["params"]["arguments"]["sources"]
    item = result["assets"][0]["items"][0]
    assert (item["provider"], item["license"]) == ("biocartoon", "cc0") and item["attribution"] == '"Table" by Ann, CC0-1.0'
    assert not any("openverse" in c["url"] or "pixabay" in c["url"] for c in http.calls)


def test_biocartoon_share_alike_is_held_and_non_commercial_is_ignored(monkeypatch):
    enable_biocartoon(monkeypatch)
    http = FakeHTTP({"https://mcp.biocartoon.com/mcp": bc_reply(bc_asset(1, "Table", ["table"], "CC-BY-SA-4.0"),
                                                                bc_asset(2, "Table", ["table"], "CC-BY-NC-4.0")),
                     "assets.biocartoon.com": image_reply(PNG),
                     "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": []})})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "s", "query": "table", "kind": "illustration"}])
    assert result["found"] == 0 and not any("assets.biocartoon.com" in c["url"] for c in http.calls)
    assert "held for owner review" in result["missing"][0]["reason"]


def test_biocartoon_failure_falls_through_to_the_next_source(monkeypatch):
    enable_biocartoon(monkeypatch)
    http = FakeHTTP({"https://mcp.biocartoon.com/mcp": lambda *_a: json_reply({}, 503),
                     "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [candidate(1, "Table")]}),
                     "live.staticflickr.com": image_reply(PNG)})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "s", "query": "table", "kind": "photo"}])
    assert result["found"] == 1 and result["assets"][0]["items"][0]["provider"] == "openverse"


def test_the_setting_orders_the_sources_and_leaves_some_out(monkeypatch):
    from app.integrations.asset_search.provider import provider_order
    from app.services.platform_services import PlatformOperationError
    monkeypatch.delenv("LYNEWRIGHT_ASSET_SEARCH_PROVIDERS")
    assert provider_order() == ("openverse", "pixabay", "pexels", "biocartoon")
    http = FakeHTTP({"https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": [candidate(1, "Table")]}),
                     "live.staticflickr.com": image_reply(PNG)})
    result = run(make_sdk(http)[0], [{"beat_id": "s", "query": "table", "kind": "photo"}])
    assert result["assets"][0]["items"][0]["provider"] == "openverse"
    assert not any("biocartoon" in call["url"] for call in http.calls)

    monkeypatch.setenv("LYNEWRIGHT_ASSET_SEARCH_PROVIDERS", "Pexels")
    http = FakeHTTP({})
    result = run(make_sdk(http, keys=("pixabay",))[0], [{"beat_id": "s", "query": "table", "kind": "photo"}])
    assert http.calls == [] and result["providers"]["openverse"] == result["providers"]["pixabay"] == "skipped: switched off"

    monkeypatch.setenv("LYNEWRIGHT_ASSET_SEARCH_PROVIDERS", "openverse,elsewhere")
    with pytest.raises(PlatformOperationError, match="elsewhere"):
        provider_order()


def test_biocartoon_license_mapping():
    from app.integrations.asset_search.provider import _biocartoon_license as m
    assert [m(v) for v in ("PD", "CC0-1.0", "CC-BY-4.0", "CC-BY-3.0", "Apache-2.0", "MIT")] == ["pdm", "cc0", "by", "by", "apache", "mit"]
    assert m("CC-BY-SA-4.0") == "by-sa" and m("CC-BY-NC-4.0") == "" and m("CC-BY-ND-4.0") == "" and m("weird") == ""


def test_a_picture_that_covers_only_part_of_the_query_is_rejected():
    from app.integrations.asset_search.provider import RELEVANCE_THRESHOLD, _score
    assert _score({"title": "control knobs", "tags": ["control", "knobs"]}, "self control", "") < RELEVANCE_THRESHOLD
    assert _score({"title": "game, chess board", "tags": ["game", "chess board"]}, "board member", "") < RELEVANCE_THRESHOLD
    assert _score({"title": "Bread Wedge", "tags": ["bread", "wedge", "food"]}, "bread", "") >= RELEVANCE_THRESHOLD
    assert _score({"title": "milk bottle", "tags": []}, "milk bottle", "") >= RELEVANCE_THRESHOLD


def test_the_alt_query_rescues_a_beat_whose_full_query_is_only_partly_covered(monkeypatch):
    enable_biocartoon(monkeypatch)

    def reply(*_a, **_k):
        return reply.responses.pop(0)
    reply.responses = [json_reply({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"assets": [bc_asset(1, "Table", ["table"])]}}}),
                       json_reply({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"assets": [bc_asset(2, "Oak", ["oak", "wood"])]}}})]
    http = FakeHTTP({"https://mcp.biocartoon.com/mcp": reply, "assets.biocartoon.com": image_reply(PNG),
                     "https://api.openverse.org/v1/images/": lambda *_a: json_reply({"results": []})})
    sdk, _ = make_sdk(http)
    result = run(sdk, [{"beat_id": "c", "query": "oak table", "alt_query": "oak", "kind": "illustration"}])
    assert result["found"] == 1 and result["assets"][0]["items"][0]["title"] == "Oak"
