"""package_artifacts must not fail on a large rendered video."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "integrations" / "workspace_tools"))
from lynewright_workspace_tools import provider as workspace  # noqa: E402

sys.path.pop(0)


def _ref(media_id, body, label=""):
    item = {"artifact_id": media_id, "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    return {**item, **({"label": label} if label else {})}


def test_large_video_is_referenced_small_files_are_inlined():
    store = {"med_script": b"{}" * 500, "med_voice": b"w" * 3_000_000, "med_mp4": b"m" * 13_000_000,
             "med_thumb": b"t" * 200_000, "med_seo": b"s" * 4000}
    reads, uploads = [], []
    sdk = SimpleNamespace(media=SimpleNamespace(
        read_managed=lambda media_id, max_bytes: reads.append(media_id) or store[media_id],
        upload_artifact=lambda *, name, content_type, body: uploads.append(body) or {"media_id": "med_pkg"},
    ))
    artifacts = [_ref(key, body, label=key) for key, body in store.items()]
    artifacts += [_ref(f"med_extra{i}", b"x" * 10) for i in range(5)]
    store.update({f"med_extra{i}": b"x" * 10 for i in range(5)})
    result = workspace.package(sdk, artifacts)
    assert "med_mp4" not in reads
    [referenced] = result["referenced"]
    assert referenced["artifact_id"] == "med_mp4" and referenced["bytes"] == 13_000_000
    with zipfile.ZipFile(io.BytesIO(uploads[0])) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert len(manifest["artifacts"]) == 10
        assert {e["stored"] for e in manifest["artifacts"]} == {"inline", "referenced"}
        assert "artifact-1.bin" in archive.namelist()  # the 3 MB audio file is inlined


def test_manifest_schema_allows_more_and_larger_items():
    manifest = json.loads((ROOT / "integrations/workspace_tools/lynewright_workspace_tools/lynewright-manifest.json").read_text(encoding="utf-8"))

    def find(node):
        if isinstance(node, dict):
            if isinstance(node.get("package_artifacts"), dict) and "properties" in node["package_artifacts"]:
                return node["package_artifacts"]
            return next((r for r in map(find, node.values()) if r), None)
        if isinstance(node, list):
            return next((r for r in map(find, node) if r), None)
        return None

    artifacts = find(manifest)["properties"]["artifacts"]
    assert artifacts["maxItems"] == 24
    assert artifacts["items"]["properties"]["bytes"]["maximum"] >= 20_000_000


def test_fetch_pages_uses_wikipedia_plain_text_extract_and_hashes_fetched_bytes():
    from urllib.parse import parse_qs, urlsplit

    article_url = "https://en.wikipedia.org/wiki/Nvidia"
    body = json.dumps({"query": {"pages": {"123": {"extract": "x" * 6001}}}}).encode()
    calls = []
    sdk = SimpleNamespace(
        project_id="project",
        http=SimpleNamespace(get=lambda url, **kwargs: calls.append((url, kwargs)) or {"status_code": 200, "body": body}),
        media=SimpleNamespace(upload_artifact=lambda **_kwargs: {"media_id": "med_sources"}),
    )
    adapter = workspace.WorkspaceTools.__new__(workspace.WorkspaceTools)

    result = adapter.invoke(sdk, "fetch_pages", {"urls": [article_url]})

    assert len(calls) == 1
    request_url, kwargs = calls[0]
    query = parse_qs(urlsplit(request_url).query)
    assert urlsplit(request_url).path == "/w/api.php"
    assert query == {"action": ["query"], "prop": ["extracts"], "explaintext": ["1"],
                     "redirects": ["1"], "format": ["json"], "titles": ["Nvidia"]}
    assert kwargs == {"max_bytes": 1_000_000, "timeout_seconds": 15}
    [source] = result["sources"]
    # An article without headings keeps a 3,000-character lead (see the digest test).
    assert source == {"url": article_url, "text": "x" * 3000, "text_truncated": True,
                      "body_sha256": hashlib.sha256(body).hexdigest()}


def test_wikipedia_digest_keeps_every_section_opening_and_skips_reference_lists():
    filler = "Filler sentence about the subject. " * 60
    extract = (
        "Paper is a thin sheet made from fibres. " + filler + "\n\n\n"
        "== Physical characteristics ==\n\n" + filler + "\n\n"
        "=== Surface ===\n" + filler + "\n\n"
        "== Making and drying ==\n\n" + filler + "\n\n"
        "== Sizes and weights ==\n\nPaper is sold in sheets of 210 by 297 mm.\n\n"
        "A ream of it, 500 sheets, lasts a small office for weeks. " + filler + "\n\n"
        "== See also ==\n\nList of papers\n\n=== Nested list ===\nMore links\n\n"
        "== References ==\n\nCitation text\n"
    )
    assert len(extract) > 6000 and extract.index("500 sheets") > 6000

    digest = workspace.wikipedia_digest(extract)

    assert digest.startswith("Paper is a thin sheet made from fibres.")
    assert "## Sizes and weights\nPaper is sold in sheets of 210 by 297 mm." in digest
    assert "500 sheets" in digest
    assert "### Surface" in digest
    for skipped in ("See also", "List of papers", "Nested list", "References", "Citation text"):
        assert skipped not in digest
    assert len(digest) <= workspace.WIKI_TEXT_LIMIT
    assert digest.index("## Physical") < digest.index("## Making") < digest.index("## Sizes")


def test_wikipedia_digest_stops_at_the_budget_without_a_partial_section():
    sections = "".join(f"== Section {n} ==\n\n" + "Fact sentence here. " * 80 + "\n\n" for n in range(40))
    digest = workspace.wikipedia_digest("Lead sentence. " * 10 + "\n\n" + sections)
    assert len(digest) <= workspace.WIKI_TEXT_LIMIT
    assert digest.rstrip().endswith(".")
    assert "## Section 0" in digest and "## Section 39" not in digest


def test_short_wikipedia_article_is_kept_whole_and_not_marked_truncated():
    extract = "Short lead.\n\n== History ==\n\nOne paragraph."
    sdk = SimpleNamespace(
        project_id="project",
        http=SimpleNamespace(get=lambda url, **kwargs: {"status_code": 200, "body": json.dumps(
            {"query": {"pages": {"1": {"extract": extract}}}}).encode()}),
        media=SimpleNamespace(upload_artifact=lambda **_kwargs: {"media_id": "med_sources"}),
    )
    adapter = workspace.WorkspaceTools.__new__(workspace.WorkspaceTools)
    [source] = adapter.invoke(sdk, "fetch_pages", {"urls": ["https://en.wikipedia.org/wiki/X"]})["sources"]
    assert source["text"] == "Short lead.\n\n## History\nOne paragraph."
    # Only the heading markup changed; no article text was dropped.
    assert source["text_truncated"] is False


def test_fetch_pages_reports_large_non_wikipedia_source_clearly():
    def oversized(*_args, **_kwargs):
        raise RuntimeError("Runner socket API request failed (HTTP 413).")

    sdk = SimpleNamespace(
        project_id="project",
        http=SimpleNamespace(get=oversized),
        media=SimpleNamespace(upload_artifact=lambda **_kwargs: {"media_id": "med_sources"}),
    )
    adapter = workspace.WorkspaceTools.__new__(workspace.WorkspaceTools)

    with pytest.raises(ValueError, match=r"^Research source is larger than the 1 MB fetch limit: example\.com$"):
        adapter.invoke(sdk, "fetch_pages", {"urls": ["https://example.com/large"]})
