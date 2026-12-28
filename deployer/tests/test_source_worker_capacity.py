from datetime import datetime, timezone
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from deployer.source_control import SourceCommandError
import deployer.source_worker as source_worker_module
from deployer.source_worker import SourceWorker
from tools.ops.capacity_inventory import InventoryError, _open_readonly, _render_table, build_inventory


def _worker(tmp_path, monkeypatch, *, existing=(), errors=None):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE builds(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,"
        "lease_id TEXT NOT NULL,phase TEXT NOT NULL,artifact_json TEXT NOT NULL DEFAULT '{}',"
        "result_json TEXT NOT NULL DEFAULT '{}')"
    )
    image = "docker.io/fixture/source@sha256:" + "a" * 64
    worker = SourceWorker.__new__(SourceWorker)
    worker.db = db
    worker.root = tmp_path
    worker.worker_id = "dw_" + "b" * 32
    worker.builder = image
    worker.runtime = image
    worker.max_memory = 1_073_741_824
    worker.max_disk = 2_000_000_000
    worker.max_retained = 16
    worker.toolchain = {
        "builder_image": image,
        "runtime_image": image,
        "target_platform": "linux/amd64",
        "node_version": "24.0.0",
        "npm_version": "11.0.0",
    }
    monkeypatch.setattr(
        source_worker_module,
        "host_ceilings",
        lambda **_kwargs: SimpleNamespace(
            cpu_millis=2000,
            container_memory_bytes=1_073_741_824,
            build_disk_bytes=2_000_000_000,
            host_memory_bytes=8_589_934_592,
            reserved_memory_bytes=3_221_225_472,
            host_cpu_millis=8000,
        ),
    )
    calls = []
    existing = set(existing)
    errors = errors or {}

    def podman(args, **kwargs):
        calls.append((args, kwargs))
        build_id = args[-1].rsplit(":", 1)[-1]
        if build_id in errors:
            raise SourceCommandError("fake Podman failure", errors[build_id])
        if build_id in existing:
            return b""
        raise SourceCommandError("fake image absent", 1)

    worker.podman = podman
    return worker, db, calls


def _insert(db, phase, index):
    db.execute(
        "INSERT INTO builds(id,intent_json,intent_hash,lease_id,phase) VALUES(?,?,?,? ,?)",
        (f"bld_{index:032x}", "{}", "0" * 64, "lease", phase),
    )
    db.commit()


def test_reproduce_failed_build_rows_without_images_fill_capacity(tmp_path, monkeypatch):
    worker, db, _calls = _worker(tmp_path, monkeypatch)
    db.executemany(
        "INSERT INTO builds(id,intent_json,intent_hash,lease_id,phase) VALUES(?,?,?,?,'failed')",
        [(f"bld_{index:032x}", "{}", "0" * 64, "lease") for index in range(12)],
    )
    db.commit()

    capabilities = worker.capabilities()

    assert capabilities.retained_builds == 0
    assert worker._slot_holding_count() == 0
    assert capabilities.source_build_enabled is True
    db.close()


def test_slot_count_mixed_phases_images_and_podman_errors_fail_closed(tmp_path, monkeypatch):
    existing = {f"bld_{8:032x}", f"bld_{13:032x}"}
    errors = {f"bld_{9:032x}": 125}
    worker, db, calls = _worker(tmp_path, monkeypatch, existing=existing, errors=errors)
    for index, phase in enumerate((
        "claimed", "executing", "packaging", "built", "reported_built", "releasing",
        "failed", "failed", "reported_failed", "cancelled", "release_unacknowledged", "future_phase", "released",
    ), start=1):
        _insert(db, phase, index)

    # held: 6 in-progress/owning phases + bld_8 (failed, image) + bld_9 (podman error) + future_phase;
    # bld_13 is released: never held and never checked, even though a stale tag exists.
    assert worker._slot_holding_count() == 9
    assert len(calls) == 5
    assert all(args[:2] == ["image", "exists"] for args, _kwargs in calls)
    assert all(kwargs["timeout"] == 10 and kwargs["max_output"] == 4096 for _args, kwargs in calls)
    db.close()


def test_slot_image_checks_are_cached_for_60_seconds(tmp_path, monkeypatch):
    worker, db, calls = _worker(tmp_path, monkeypatch)
    _insert(db, "failed", 1)

    assert worker._slot_holding_count() == 0
    assert worker._slot_holding_count() == 0
    assert len(calls) == 1
    db.close()


def test_slot_image_check_limit_is_16_per_call(tmp_path, monkeypatch):
    worker, db, calls = _worker(tmp_path, monkeypatch)
    for index in range(20):
        _insert(db, "failed", index)

    assert worker._slot_holding_count() == 4
    assert len(calls) == 16
    db.close()


def _inventory_dbs(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    builder = tmp_path / "source-builds.sqlite3"
    runtime = tmp_path / "runtimes.sqlite3"
    backend = tmp_path / "lynewright.sqlite3"
    with sqlite3.connect(builder) as db:
        db.execute("""CREATE TABLE builds(
            id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,lease_id TEXT NOT NULL,
            phase TEXT NOT NULL,artifact_json TEXT NOT NULL DEFAULT '{}',result_json TEXT NOT NULL DEFAULT '{}'
        )""")
    with sqlite3.connect(runtime) as db:
        db.execute("""CREATE TABLE runtimes(
            id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,lease_id TEXT NOT NULL,
            phase TEXT NOT NULL,recovery_attempts INTEGER NOT NULL DEFAULT 0,
            recovery_next REAL NOT NULL DEFAULT 0,recovery_held INTEGER NOT NULL DEFAULT 0,
            recovery_error TEXT NOT NULL DEFAULT ''
        )""")
    with sqlite3.connect(backend) as db:
        db.executescript("""
            CREATE TABLE integration_source_builds(
                id TEXT PRIMARY KEY,draft_id TEXT NOT NULL,state TEXT NOT NULL,created_at REAL NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE source_runtimes(
                id TEXT PRIMARY KEY,build_id TEXT NOT NULL,state TEXT NOT NULL,created_at REAL NOT NULL
            );
            CREATE TABLE production_lines(
                id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,definition_json TEXT NOT NULL
            );
        """)
    return {"builder": builder, "runtime": runtime, "backend": backend}


def _add_build(dbs, build_id, draft_id, created_at, *, phase="built", state="built"):
    with sqlite3.connect(dbs["builder"]) as db:
        db.execute(
            "INSERT INTO builds(id,intent_json,intent_hash,lease_id,phase) VALUES(?,?,?,?,?)",
            (build_id, "{}", "0" * 64, "lease", phase),
        )
    with sqlite3.connect(dbs["backend"]) as db:
        db.execute(
            "INSERT INTO integration_source_builds(id,draft_id,state,created_at) VALUES(?,?,?,?)",
            (build_id, draft_id, state, created_at),
        )


def _image_fixture(now, names, *, recent=()):
    image_rows = []
    inspect_rows = {}
    ids = {}
    old = datetime.fromtimestamp(now - 40 * 24 * 60 * 60, timezone.utc).isoformat().replace("+00:00", "Z")
    new = datetime.fromtimestamp(now - 24 * 60 * 60, timezone.utc).isoformat().replace("+00:00", "Z")
    for key, name in names.items():
        image_id = "sha256:" + key * 64
        ids[key] = image_id
        created = new if key in recent else old
        repo_digest = f"registry/fixture@sha256:{key * 64}"
        image_rows.append({"Id": image_id, "Names": [name], "CreatedAt": created, "Size": 1024})
        inspect_rows[image_id] = {
            "Id": image_id,
            "Created": created,
            "Size": 1024,
            "RepoTags": [name],
            "RepoDigests": [repo_digest],
            "Labels": {},
        }
    return image_rows, inspect_rows, ids


def _fake_podman(image_rows, inspect_rows, containers=(), calls=None):
    calls = calls if calls is not None else []

    def runner(args, *, timeout, max_bytes):
        assert timeout == 30
        assert max_bytes == 8 * 1024 * 1024
        calls.append(args)
        if args == ["image", "ls", "--format", "json"]:
            return json.dumps(image_rows).encode()
        if args[:2] == ["image", "inspect"] and len(args) > 2:
            assert len(args) - 2 <= 32
            return json.dumps([inspect_rows[item] for item in args[2:]]).encode()
        if args == ["ps", "-a", "--format", "json"]:
            return json.dumps(list(containers)).encode()
        pytest.fail(f"unexpected Podman command: {args}")

    return runner, calls


def _run_inventory(dbs, deploy_dir, *, lines_json=None, runner=None, now=None):
    return build_inventory(
        builder_db=str(dbs["builder"]), runtime_db=str(dbs["runtime"]), backend_db=str(dbs["backend"]),
        lines_json=str(lines_json) if lines_json else None, deploy_dir=str(deploy_dir), images=True,
        podman_runner=runner, now=now,
    )


def _write_deploy_dir(path, content="services:\n  api:\n    image: registry/lynewright-api:live\n"):
    path.mkdir()
    (path / "deploy.yml").write_text(content, encoding="utf-8")


def test_inventory_fixture_protects_enabled_line_and_stopped_container(tmp_path):
    now = time.time()
    dbs = _inventory_dbs(tmp_path / "dbs")
    deploy_dir = tmp_path / "release"
    _write_deploy_dir(deploy_dir)
    keys = {"a": "registry/fixture:aaa", "b": "registry/fixture:bbb",
            "c": "registry/fixture:ccc", "d": "registry/fixture:ddd"}
    image_rows, inspect_rows, ids = _image_fixture(now, keys)
    lines_json = tmp_path / "lines.json"
    lines_json.write_text(json.dumps({"items": [
        {"id": "enabled", "enabled": True, "definition": {"image": f"registry/fixture@sha256:{'a' * 64}"}},
        {"id": "disabled", "enabled": False, "definition": {"image": f"registry/fixture@sha256:{'b' * 64}"}},
    ]}), encoding="utf-8")
    runner, calls = _fake_podman(image_rows, inspect_rows, [{"ImageID": ids["c"], "State": "exited"}])

    document, header_paths = _run_inventory(dbs, deploy_dir, lines_json=lines_json, runner=runner, now=now)

    protected = {item["id"]: item["reasons"] for item in document["protected"]}
    releasable = {item["id"]: item["reason"] for item in document["releasable"]}
    assert protected[ids["a"]] == ["enabled_line_digest"]
    assert "used_by_container" in protected[ids["c"]]
    assert releasable[ids["b"]] == "old_unreferenced_image"
    assert releasable[ids["d"]] == "old_unreferenced_image"
    assert len(calls) == 3
    assert header_paths["builder-db"] == str(dbs["builder"].resolve())
    table = _render_table(document)
    assert "enabled_line_digest" in table and "used_by_container" in table


def test_inventory_unions_backend_lines_and_protects_newest_build_runtime_and_recent_images(tmp_path):
    now = time.time()
    dbs = _inventory_dbs(tmp_path / "dbs")
    deploy_dir = tmp_path / "release"
    _write_deploy_dir(deploy_dir, "services:\n  api:\n    image: registry/lynewright-api:live\n"
                      "  dashboard:\n    image: registry/lynewright-dashboard:live\n")
    old = now - 40 * 24 * 60 * 60
    build_ids = ["bld_" + digit * 32 for digit in "1234"]
    _add_build(dbs, build_ids[0], "draft-one", old)
    _add_build(dbs, build_ids[1], "draft-one", old + 1)
    _add_build(dbs, build_ids[2], "draft-two", old + 2)
    _add_build(dbs, build_ids[3], "draft-two", old + 3)
    runtime_id = "srt_" + "9" * 32
    runtime_intent = json.dumps({"build_intent": {"build_id": build_ids[2]}})
    with sqlite3.connect(dbs["runtime"]) as db:
        db.execute("INSERT INTO runtimes(id,intent_json,intent_hash,lease_id,phase) VALUES(?,?,?,?,?)",
                   (runtime_id, runtime_intent, "0" * 64, "lease", "needs_attention"))
    with sqlite3.connect(dbs["backend"]) as db:
        db.execute("INSERT INTO source_runtimes(id,build_id,state,created_at) VALUES(?,?,?,?)",
                   (runtime_id, build_ids[2], "needs_attention", old))
        db.execute("INSERT INTO production_lines VALUES(?,?,?)", (
            "line-enabled", 1, json.dumps({"images": [f"registry/fixture@sha256:{'e' * 64}" ]})
        ))
    lines_json = tmp_path / "lines.json"
    lines_json.write_text(json.dumps({"items": [
        {"id": "line-json", "enabled": True,
         "definition": {"image": f"registry/fixture@sha256:{'9' * 64}"}},
    ]}), encoding="utf-8")
    names = {digit: "localhost/lynewright-source:" + build_id for digit, build_id in zip("1234", build_ids)}
    names.update({"e": "registry/fixture:eee", "f": "registry/lynewright-api:live",
                  "g": "registry/lynewright-dashboard:live", "h": "registry/recent:hhh",
                  "9": "registry/fixture:999"})
    image_rows, inspect_rows, ids = _image_fixture(now, names, recent={"h"})
    runner, _calls = _fake_podman(image_rows, inspect_rows)

    document, _paths = _run_inventory(dbs, deploy_dir, lines_json=lines_json, runner=runner, now=now)

    protected = {item["id"]: item["reasons"] for item in document["protected"]}
    releasable_ids = {item["id"] for item in document["releasable"]}
    assert build_ids[1] in {item["id"] for item in document["protected"]}
    assert "newest_build_for_draft" in protected[build_ids[1]]
    assert build_ids[2] in protected and "non_stopped_runtime" in protected[build_ids[2]]
    assert runtime_id in protected and "non_stopped_runtime" in protected[runtime_id]
    assert ids["e"] in protected and "enabled_line_digest" in protected[ids["e"]]
    assert ids["9"] in protected and "enabled_line_digest" in protected[ids["9"]]
    assert ids["f"] in protected and "api_or_dashboard_release_tag" in protected[ids["f"]]
    assert ids["g"] in protected and "api_or_dashboard_release_tag" in protected[ids["g"]]
    assert ids["h"] in protected and "created_within_7_days" in protected[ids["h"]]
    assert build_ids[0] in releasable_ids


def test_failed_build_with_image_is_releasable_with_explicit_reason(tmp_path):
    now = time.time()
    old = now - 40 * 24 * 60 * 60
    dbs = _inventory_dbs(tmp_path / "dbs")
    deploy_dir = tmp_path / "release"
    _write_deploy_dir(deploy_dir)
    build_ids = ["bld_" + digit * 32 for digit in "5678"]
    _add_build(dbs, build_ids[0], "draft-one", old, phase="failed", state="failed")
    _add_build(dbs, build_ids[1], "draft-one", old + 1)
    _add_build(dbs, build_ids[2], "draft-two", old, phase="failed", state="failed")
    _add_build(dbs, build_ids[3], "draft-two", old + 1)
    names = {digit: "localhost/lynewright-source:" + build_id
             for digit, build_id in zip("578", (build_ids[0], build_ids[1], build_ids[3]))}
    image_rows, inspect_rows, _ids = _image_fixture(now, names)
    runner, _calls = _fake_podman(image_rows, inspect_rows)

    document, _paths = _run_inventory(dbs, deploy_dir, runner=runner, now=now)

    releasable = {item["id"]: item["reason"] for item in document["releasable"]}
    assert releasable[build_ids[0]] == "failed_with_image"
    assert releasable[build_ids[2]] == "failed_without_image"


def test_inventory_schema_gap_is_unknown_and_never_releasable(tmp_path):
    now = time.time()
    dbs = _inventory_dbs(tmp_path / "dbs")
    deploy_dir = tmp_path / "release"
    _write_deploy_dir(deploy_dir)
    image_rows, inspect_rows, ids = _image_fixture(now, {"d": "registry/fixture:ddd"})
    with sqlite3.connect(dbs["backend"]) as db:
        db.execute("DROP TABLE production_lines")
        db.execute("CREATE TABLE production_lines(id TEXT,enabled INTEGER)")
    runner, _calls = _fake_podman(image_rows, inspect_rows)

    document, _paths = _run_inventory(dbs, deploy_dir, runner=runner, now=now)

    assert ids["d"] in {item["id"] for item in document["unknown"]}
    assert ids["d"] not in {item["id"] for item in document["releasable"]}


@pytest.mark.parametrize(
    ("key", "expected_basename"),
    [
        ("builder", "source-builds.sqlite3"),
        ("runtime", "runtimes.sqlite3"),
        ("backend", "lynewright.sqlite3"),
    ],
)
@pytest.mark.parametrize("bad_kind", ["unexpected_basename", "missing_file"])
def test_inventory_refuses_each_bad_db_input_before_podman(
    tmp_path, key, expected_basename, bad_kind
):
    dbs = _inventory_dbs(tmp_path / "dbs")
    deploy_dir = tmp_path / "release"
    _write_deploy_dir(deploy_dir)
    runner = lambda *_args, **_kwargs: pytest.fail("Podman must not run for an invalid DB path")
    bad_path = tmp_path / f"wrong-{key}.sqlite3" if bad_kind == "unexpected_basename" else (
        tmp_path / "missing" / expected_basename
    )
    if bad_kind == "unexpected_basename":
        bad_path.touch()
    inputs = {
        "builder": str(dbs["builder"]),
        "runtime": str(dbs["runtime"]),
        "backend": str(dbs["backend"]),
    }
    inputs[key] = str(bad_path)

    with pytest.raises(InventoryError):
        build_inventory(
            **{f"{name}_db": value for name, value in inputs.items()},
            deploy_dir=str(deploy_dir), images=True, podman_runner=runner,
        )


@pytest.mark.parametrize(
    ("db_key", "table", "replacement_sql", "expected_reason"),
    [
        ("builder", "builds", "CREATE TABLE builds(id TEXT)", "build_inventory_incomplete"),
        ("runtime", "runtimes", "CREATE TABLE runtimes(id TEXT)", "runtime_inventory_incomplete"),
        (
            "backend", "integration_source_builds",
            "CREATE TABLE integration_source_builds(id TEXT,draft_id TEXT,state TEXT)",
            "draft_inventory_incomplete",
        ),
        (
            "backend", "source_runtimes",
            "CREATE TABLE source_runtimes(id TEXT,state TEXT,created_at REAL)",
            "runtime_inventory_incomplete",
        ),
        (
            "backend", "production_lines",
            "CREATE TABLE production_lines(id TEXT,enabled INTEGER)",
            "enabled_line_database_schema_unavailable",
        ),
    ],
)
def test_inventory_schema_gaps_make_build_image_unknown(
    tmp_path, db_key, table, replacement_sql, expected_reason
):
    now = time.time()
    dbs = _inventory_dbs(tmp_path / "dbs")
    deploy_dir = tmp_path / "release"
    _write_deploy_dir(deploy_dir)
    build_id = "bld_" + "a" * 32
    _add_build(dbs, build_id, "draft-one", now - 40 * 24 * 60 * 60)
    _add_build(dbs, "bld_" + "b" * 32, "draft-one", now - 39 * 24 * 60 * 60)
    with sqlite3.connect(dbs[db_key]) as db:
        db.execute(f"DROP TABLE {table}")
        db.execute(replacement_sql)
    image_rows, inspect_rows, _ids = _image_fixture(
        now, {"a": "localhost/lynewright-source:" + build_id}
    )
    runner, _calls = _fake_podman(image_rows, inspect_rows)

    document, _paths = _run_inventory(dbs, deploy_dir, runner=runner, now=now)

    matching = [
        item for item in document["unknown"]
        if item["kind"] == "image" and item["id"] == "sha256:" + "a" * 64
    ]
    assert matching
    assert expected_reason in matching[0]["reasons"]
    assert matching[0]["id"] not in {item["id"] for item in document["releasable"]}


def test_inventory_db_connections_are_query_only(tmp_path):
    dbs = _inventory_dbs(tmp_path)
    connection, _absolute = _open_readonly(str(dbs["builder"]), "builder")
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE forbidden(value TEXT)")
    finally:
        connection.close()


# Released rows accumulate forever and must not consume checks or slots.
def test_released_builds_are_never_checked_or_held(tmp_path, monkeypatch):
    worker, db, calls = _worker(tmp_path, monkeypatch)
    for index in range(40):
        _insert(db, "released", index)
    _insert(db, "failed", 100)

    assert worker._slot_holding_count() == 0
    assert len(calls) == 1
    assert worker.capabilities().source_build_enabled is True
    db.close()
