from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.services.social.media_delivery import (
    DEFAULT_SIGNED_URL_TTL_SECONDS,
    MAX_SIGNED_URL_TTL_SECONDS,
    MediaDelivery,
)


class _FakeStore:
    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            "CREATE TABLE platform_media_links (id TEXT, token_hash TEXT, tenant_id TEXT, expires_at REAL)"
        )

    @contextmanager
    def connection(self):
        yield self.db


class _FakeLinks:
    def __init__(self, *, now: float = 1_000.0, url_scheme: str = "https") -> None:
        self.now = now
        self.tenant_id = "tenant-a"
        self.store = _FakeStore()
        self.url_scheme = url_scheme
        self.calls: list[dict] = []
        self.revocations: list[dict] = []
        self._counter = 0

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(
        self,
        media_id: str,
        *,
        ttl_seconds: int,
        purpose: str,
        project_id: str,
        run_id: str,
    ) -> str:
        self._counter += 1
        token = f"secret-token-{self._counter}"
        link_id = f"ml_{self._counter}"
        expires_at = self.now + ttl_seconds
        self.calls.append({
            "media_id": media_id,
            "ttl_seconds": ttl_seconds,
            "purpose": purpose,
            "project_id": project_id,
            "run_id": run_id,
            "token": token,
            "link_id": link_id,
        })
        self.store.db.execute(
            "INSERT INTO platform_media_links VALUES (?,?,?,?)",
            (link_id, self.token_hash(token), self.tenant_id, expires_at),
        )
        return token

    def public_url(self, token: str, *, tenant_id: str) -> str:
        return f"{self.url_scheme}://media.example/api/media/l/{token}?tenant_id={tenant_id}"

    def revoke(self, *, token: str | None = None, link_id: str | None = None, reason: str) -> bool:
        self.revocations.append({"token": token, "link_id": link_id, "reason": reason})
        return True


class _FakeMediaStore:
    def __init__(self, media: dict) -> None:
        self.media = media

    def get(self, media_id: str) -> dict:
        assert media_id == self.media["id"]
        return self.media


class _ReadGuard:
    def __init__(self, stream, sizes: list[int]) -> None:
        self.stream = stream
        self.sizes = sizes

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.stream.close()

    def read(self, size: int = -1) -> bytes:
        assert size >= 0
        self.sizes.append(size)
        return self.stream.read(size)


def _delivery(root: Path, links: _FakeLinks) -> tuple[MediaDelivery, Path, bytes]:
    root.mkdir()
    body = b"video-data" * (250_000)
    path = root / "video.stored"
    path.write_bytes(body)
    media = {
        "id": "med-1",
        "name": "video.mp4",
        "content_type": "video/mp4",
        "project_id": "project-a",
        "metadata": {"stored_as": path.name},
    }
    return MediaDelivery(links, _FakeMediaStore(media), now=lambda: links.now), path, body


def test_signed_url_clamps_ttl_masks_url_and_revokes_by_link_id() -> None:
    links = _FakeLinks()
    delivery = MediaDelivery(links, _FakeMediaStore({
        "id": "med-1", "project_id": "project-a", "metadata": {},
    }), now=lambda: links.now)

    low = delivery.signed_url("med-1", purpose="instagram", ttl_seconds=-3, run_id="run-1")
    default = delivery.signed_url("med-1", purpose="facebook", run_id="run-2")
    high = delivery.signed_url("med-1", purpose="youtube", ttl_seconds=999_999, run_id="run-3")

    assert [call["ttl_seconds"] for call in links.calls] == [1, DEFAULT_SIGNED_URL_TTL_SECONDS, MAX_SIGNED_URL_TTL_SECONDS]
    assert links.calls[0]["purpose"] == "social_publish:instagram"
    assert low.url not in repr(low)
    assert default.url not in repr(default)
    assert high.url not in repr(high)
    assert low.expires_at == links.now + 1
    delivery.revoke(low.link_id)
    assert links.revocations[-1]["link_id"] == low.link_id


def test_signed_url_rejects_http_and_revokes_the_issued_token() -> None:
    links = _FakeLinks(url_scheme="http")
    delivery = MediaDelivery(links, _FakeMediaStore({
        "id": "med-1", "project_id": "project-a", "metadata": {},
    }))

    with pytest.raises(ValueError, match="HTTPS"):
        delivery.signed_url("med-1", purpose="instagram")

    assert links.revocations[-1]["token"] == links.calls[-1]["token"]


def test_source_streams_managed_bytes_in_bounded_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "managed"
    links = _FakeLinks()
    delivery, path, body = _delivery(root, links)
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    sizes: list[int] = []
    original_open = Path.open

    def guarded_open(file_path: Path, mode="r", *args, **kwargs):
        stream = original_open(file_path, mode, *args, **kwargs)
        if file_path == path and mode == "rb":
            return _ReadGuard(stream, sizes)
        return stream

    monkeypatch.setattr(Path, "open", guarded_open)
    source = delivery.source("med-1")
    assert source.size == len(body)
    assert source.sha256 == hashlib.sha256(body).hexdigest()
    assert source.mime == "video/mp4"
    assert list(root.iterdir()) == [path]

    with source.open_stream() as stream:
        first = stream.read(64 * 1024)
        second = stream.read(64 * 1024)
    assert first + second == body[: 128 * 1024]
    assert sizes
    assert all(size >= 0 for size in sizes)
    assert max(sizes) <= 1_048_576


class _CoverMediaStore:
    def __init__(self, media: dict) -> None:
        self.rows = {media["id"]: media}
        self.created: list[dict] = []

    def get(self, media_id: str) -> dict:
        return self.rows[media_id]

    def create_managed(self, *, name, content_type, metadata, project_id=None) -> dict:
        row = {
            "id": f"med-cover-{len(self.created) + 1}", "name": name, "content_type": content_type,
            "project_id": project_id, "metadata": dict(metadata),
        }
        self.created.append(row)
        self.rows[row["id"]] = row
        return row


def _cover_delivery(root: Path, body: bytes, content_type: str):
    from types import SimpleNamespace

    root.mkdir()
    (root / "cover.stored").write_bytes(body)
    store = _CoverMediaStore({
        "id": "med-thumb", "name": "cover", "content_type": content_type,
        "project_id": "project-a", "metadata": {"stored_as": "cover.stored"},
    })
    ref = SimpleNamespace(media_id="med-thumb", bytes=len(body), sha256=hashlib.sha256(body).hexdigest())
    return MediaDelivery(_FakeLinks(), store), store, ref


def _image_bytes(fmt: str) -> bytes:
    from io import BytesIO
    from PIL import Image

    output = BytesIO()
    mode = "RGBA" if fmt == "PNG" else "RGB"
    Image.new(mode, (108, 192), (250, 200, 40, 255)[: len(mode)]).save(output, format=fmt)
    return output.getvalue()


def test_jpeg_cover_converts_a_png_cover_into_a_new_managed_jpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO
    from PIL import Image

    root = tmp_path / "managed"
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    delivery, store, ref = _cover_delivery(root, _image_bytes("PNG"), "image/png")

    cover_id = delivery.jpeg_cover(ref)

    row = store.created[0]
    assert cover_id == row["id"] and row["content_type"] == "image/jpeg"
    assert row["project_id"] == "project-a"
    assert row["metadata"]["source_media_id"] == "med-thumb"
    written = (root / row["metadata"]["stored_as"]).read_bytes()
    assert row["metadata"]["bytes"] == len(written)
    with Image.open(BytesIO(written)) as image:
        assert image.format == "JPEG" and image.size == (108, 192) and image.mode == "RGB"


def test_jpeg_cover_reuses_a_jpeg_cover_and_rejects_a_changed_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    root = tmp_path / "managed"
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    delivery, store, ref = _cover_delivery(root, _image_bytes("JPEG"), "image/jpeg")

    assert delivery.jpeg_cover(ref) == "med-thumb"
    assert store.created == []
    with pytest.raises(ValueError):
        delivery.jpeg_cover(SimpleNamespace(media_id="med-thumb", bytes=ref.bytes, sha256="0" * 64))


def test_signed_url_accepts_the_instagram_cover_purpose(tmp_path: Path) -> None:
    links = _FakeLinks()
    delivery, _path, _body = _delivery(tmp_path / "managed", links)
    delivery.signed_url("med-1", purpose="instagram_cover", ttl_seconds=600, run_id="entry-1")
    assert links.calls[-1]["purpose"] == "social_publish:instagram_cover"
