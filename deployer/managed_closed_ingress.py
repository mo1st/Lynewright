"""Managed ingress with closed-by-default, non-activatable forwarding."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import struct
import sys

from deployer.managed_profile_bootstrap import ROOT, _root_directory, _root_file, _write_once, _sync_directory, _unique, read_registration
from deployer.management_candidate import _private_directory
from deployer.management_config import owned_file
from deployer.management_journal import canonical
from deployer import managed_ingress_forwarding as forwarding
from deployer import managed_ingress_engine as engine
import uvicorn

_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_FORWARD_SOURCE = hashlib.sha256(Path(forwarding.__file__).read_bytes()).hexdigest()
_ENGINE_SOURCE = hashlib.sha256(Path(engine.__file__).read_bytes()).hexdigest()
_ID = re.compile(r'[a-z][a-z0-9-]{0,47}')
_OP = re.compile(r'[a-f0-9]{32}')


def bootstrap(installation: str, port: int) -> dict:
    """Root-only registration of one fixed loopback listener and this executable."""
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        raise ValueError('Administrator required')
    if not isinstance(installation, str) or not _ID.fullmatch(installation) or type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError('Invalid ingress registration')
    _root_directory(ROOT)
    if hashlib.sha256(_root_file(Path(__file__).absolute(), 1024 * 1024)).hexdigest() != _SOURCE:
        raise ValueError('Ingress executable unavailable')
    if hashlib.sha256(_root_file(Path(forwarding.__file__).absolute(), 1024 * 1024)).hexdigest() != _FORWARD_SOURCE:
        raise ValueError('Ingress forwarder unavailable')
    if hashlib.sha256(_root_file(Path(engine.__file__).absolute(), 1024 * 1024)).hexdigest() != _ENGINE_SOURCE:
        raise ValueError('Ingress engine unavailable')
    registration = read_registration(installation)
    record = {'protocol': 'lynewright.closed-ingress.v1', 'installation_id': installation,
              'runtime_uid': registration['runtime_uid'], 'host': '127.0.0.1', 'port': port,
              'registration_sha256': hashlib.sha256(canonical(registration)).hexdigest(),
              'executable_sha256': _SOURCE, 'forwarder_sha256': _FORWARD_SOURCE, 'engine_sha256': _ENGINE_SOURCE, 'cutover_authorized': False}
    _write_once(ROOT / (installation + '.ingress.json'), canonical(record))
    _sync_directory(ROOT)
    return record


def _bootstrap(installation: str) -> dict:
    if not isinstance(installation, str) or not _ID.fullmatch(installation):
        raise ValueError('Ingress unavailable')
    raw = _root_file(ROOT / (installation + '.ingress.json'), 4096)
    value = json.loads(raw)
    registration = read_registration(installation)
    if (not isinstance(value, dict) or set(value) != {'protocol', 'installation_id', 'runtime_uid', 'host', 'port',
            'registration_sha256', 'executable_sha256', 'forwarder_sha256', 'engine_sha256', 'cutover_authorized'} or canonical(value) != raw
            or value['protocol'] != 'lynewright.closed-ingress.v1' or value['installation_id'] != installation
            or value['host'] != '127.0.0.1' or type(value['port']) is not int or not 1024 <= value['port'] <= 65535
            or value['runtime_uid'] != registration['runtime_uid'] or value['cutover_authorized'] is not False
            or value['registration_sha256'] != hashlib.sha256(canonical(registration)).hexdigest()
            or value['executable_sha256'] != _SOURCE
            or value['forwarder_sha256'] != _FORWARD_SOURCE
            or value['engine_sha256'] != _ENGINE_SOURCE
            or hashlib.sha256(_root_file(Path(engine.__file__).absolute(), 1024 * 1024)).hexdigest() != _ENGINE_SOURCE
            or hashlib.sha256(_root_file(Path(forwarding.__file__).absolute(), 1024 * 1024)).hexdigest() != _FORWARD_SOURCE
            or hashlib.sha256(_root_file(Path(__file__).absolute(), 1024 * 1024)).hexdigest() != _SOURCE):
        raise ValueError('Ingress bootstrap changed')
    return value


def _runtime(installation):
    if sys.platform != 'linux' or os.getuid() == 0 or os.geteuid() != os.getuid():
        raise ValueError('Ingress requires its non-root Linux account')
    import pwd
    account = pwd.getpwuid(os.getuid())
    home = Path(account.pw_dir)
    registration = read_registration(installation)
    config = _bootstrap(installation)
    if (registration['runtime_uid'] != os.getuid() or registration['runtime_account'] != account.pw_name
            or not home.is_absolute() or home.resolve() != home or Path.home() != home):
        raise ValueError('Ingress runtime identity changed')
    root = home / '.local' / 'share' / 'lynewright-managed'
    _private_directory(root)
    return config, root


def _database(root):
    path = root / 'closed-ingress.sqlite3'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    os.close(fd)
    owned_file(path, private=True, limit=1024 * 1024)
    db = sqlite3.connect(path, timeout=2, isolation_level=None)
    db.execute('CREATE TABLE IF NOT EXISTS ingress_state (installation TEXT PRIMARY KEY, revision INTEGER NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS ingress_closes (id TEXT PRIMARY KEY, installation TEXT NOT NULL, expected INTEGER NOT NULL, revision INTEGER NOT NULL)')
    if 'phase' not in {row[1] for row in db.execute('PRAGMA table_info(ingress_closes)')}:
        db.execute("ALTER TABLE ingress_closes ADD COLUMN phase TEXT NOT NULL DEFAULT 'completed'")
    return db


class ClosedIngress:
    def __init__(self, installation: str, config: dict, root: Path):
        self.installation, self.config, self.root = installation, config, root
        self.boot_id = secrets.token_hex(16)
        self.lock = asyncio.Lock()
        self.controllers = 0
        self.forwarder = forwarding.Forwarder(installation)
        with closing(_database(root)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE ingress_closes SET phase='uncertain' WHERE installation=? AND phase IN ('reserved','draining')", (installation,))
            db.execute('INSERT INTO ingress_state(installation,revision) VALUES(?,1) ON CONFLICT(installation) DO UPDATE SET revision=revision+1', (installation,))
            self.revision = db.execute('SELECT revision FROM ingress_state WHERE installation=?', (installation,)).fetchone()[0]
            db.commit()

    def observe(self):
        with closing(_database(self.root)) as db:
            row = db.execute('SELECT id,phase,revision FROM ingress_closes WHERE installation=? ORDER BY revision DESC LIMIT 1', (self.installation,)).fetchone()
        return {'installation_id': self.installation, **self.forwarder.state(),
                'revision': self.revision, 'boot_id': self.boot_id, 'cutover_authorized': False,
                'last_close': None if row is None else {'id': row[0], 'phase': row[1], 'revision': row[2]}}

    async def close(self, operation_id, expected, authorize=lambda: True):
        if not isinstance(operation_id, str) or not _OP.fullmatch(operation_id) or type(expected) is not int or expected < 1:
            raise ValueError('Invalid ingress operation')
        async with self.lock:
            config, root = _runtime(self.installation)
            if config != self.config or root != self.root:
                raise ValueError('Ingress configuration changed')
            with closing(_database(root)) as db:
                db.execute('BEGIN IMMEDIATE')
                prior = db.execute('SELECT installation,expected,revision,phase FROM ingress_closes WHERE id=?', (operation_id,)).fetchone()
                if prior is not None:
                    if prior != (self.installation, expected, self.revision, 'completed'):
                        raise ValueError('Ingress operation already used')
                    db.rollback()
                    return self.observe()
                current = db.execute('SELECT revision FROM ingress_state WHERE installation=?', (self.installation,)).fetchone()
                if current is None or current[0] != self.revision or expected != self.revision:
                    raise ValueError('Ingress revision changed')
                if db.execute('SELECT count(*) FROM ingress_closes').fetchone()[0] >= 1024:
                    raise ValueError('Ingress operation limit reached')
                revision = self.revision + 1
                db.execute("INSERT INTO ingress_closes(id,installation,expected,revision,phase) VALUES(?,?,?,?,'reserved')", (operation_id, self.installation, expected, revision))
                db.execute('UPDATE ingress_state SET revision=? WHERE installation=? AND revision=?', (revision, self.installation, expected))
                db.commit()
                self.revision = revision
            try:
                if _runtime(self.installation) != (self.config, self.root) or not authorize():
                    raise ValueError('Ingress authorization changed')
                with closing(_database(root)) as db:
                    if db.execute("UPDATE ingress_closes SET phase='draining' WHERE id=? AND phase='reserved'", (operation_id,)).rowcount != 1:
                        raise ValueError('Ingress operation changed')
                await self.forwarder.close()
                with closing(_database(root)) as db:
                    if db.execute("UPDATE ingress_closes SET phase='completed' WHERE id=? AND phase='draining'", (operation_id,)).rowcount != 1:
                        raise ValueError('Ingress operation changed')
            except BaseException:
                with closing(_database(root)) as db:
                    db.execute("UPDATE ingress_closes SET phase='uncertain' WHERE id=? AND phase IN ('reserved','draining')", (operation_id,))
                raise
            return self.observe()

    async def controller_connection(self, reader, writer):
        if self.controllers >= 16:
            writer.close()
            return
        self.controllers += 1
        try:
            peer = writer.get_extra_info('socket')
            _, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
            if uid != os.getuid():
                raise ValueError('Controller unavailable')
            raw = await asyncio.wait_for(reader.readline(), timeout=2)
            if len(raw) > 4096 or not raw.endswith(b'\n'):
                raise ValueError('Controller unavailable')
            request = json.loads(raw, object_pairs_hook=_unique)
            if request == {'action': 'observe'}:
                config, root = _runtime(self.installation)
                if config != self.config or root != self.root:
                    raise ValueError('Ingress configuration changed')
                result = self.observe()
            elif isinstance(request, dict) and set(request) == {'action', 'operation_id', 'expected_revision'} and request['action'] == 'close':
                def authorized():
                    return struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[1] == os.getuid()
                result = await self.close(request['operation_id'], request['expected_revision'], authorized)
            else:
                raise ValueError('Unsupported ingress action')
            body = canonical(result) + b'\n'
        except Exception:
            body = b'{"error":"controller unavailable"}\n'
        try:
            writer.write(body)
            await asyncio.wait_for(writer.drain(), timeout=2)
        except (OSError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            self.controllers -= 1
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except (OSError, asyncio.TimeoutError, ConnectionError):
                pass


async def serve(installation: str):
    config, root = _runtime(installation)
    path = root / (installation + '.ingress.sock')
    if path.exists() or path.is_symlink():
        raise ValueError('Controller socket already exists')
    ingress = ClosedIngress(installation, config, root)
    controller = await asyncio.start_unix_server(ingress.controller_connection, path=str(path), limit=4097, backlog=16)
    os.chmod(path, 0o600, follow_symlinks=False)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        controller.close()
        raise ValueError('Controller socket unverified')
    try:
        server = uvicorn.Server(uvicorn.Config(ingress.forwarder, host=config['host'], port=config['port'],
            http='h11', ws='none', proxy_headers=False, access_log=False, log_config=None,
            server_header=False, limit_concurrency=64, timeout_keep_alive=5, h11_max_incomplete_event_size=16384))
        async with controller:
            serving = asyncio.create_task(server.serve())
            controlling = asyncio.create_task(controller.serve_forever())
            try:
                done, _ = await asyncio.wait({serving, controlling}, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                server.should_exit = True
                controlling.cancel()
                await asyncio.gather(serving, controlling, return_exceptions=True)
    finally:
        controller.close()
        try:
            current = path.lstat()
            if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino) and stat.S_ISSOCK(current.st_mode):
                path.unlink()
        except FileNotFoundError:
            pass


async def control(installation: str, action: str, operation_id=None, expected_revision=None):
    config, root = _runtime(installation)
    if action == 'observe' and operation_id is None and expected_revision is None:
        request = {'action': 'observe'}
    elif action == 'close' and isinstance(operation_id, str) and _OP.fullmatch(operation_id) and type(expected_revision) is int and expected_revision >= 1:
        request = {'action': 'close', 'operation_id': operation_id, 'expected_revision': expected_revision}
    else:
        raise ValueError('Invalid controller action')
    path = root / (installation + '.ingress.sock')
    before = path.lstat()
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) != 0o600:
        raise ValueError('Controller socket unavailable')
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path), limit=4097), timeout=2)
    try:
        peer = writer.get_extra_info('socket')
        _, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        after = path.lstat()
        if uid != os.getuid() or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError('Controller identity changed')
        writer.write(canonical(request) + b'\n')
        await asyncio.wait_for(writer.drain(), timeout=2)
        raw = await asyncio.wait_for(reader.readline(), timeout=2)
        if len(raw) > 4096 or not raw.endswith(b'\n'):
            raise ValueError('Controller response unavailable')
        result = json.loads(raw, object_pairs_hook=_unique)
        last = result.get('last_close') if isinstance(result, dict) else None
        if (not isinstance(result, dict) or set(result) != {'installation_id', 'status', 'active_target', 'revision', 'boot_id', 'inflight', 'drain_verified', 'cutover_authorized', 'last_close'}
                or result['installation_id'] != installation or result['status'] != 'closed' or result['active_target'] is not None
                or type(result['revision']) is not int or result['revision'] < 1 or type(result['inflight']) is not int or result['inflight'] != 0
                or type(result['drain_verified']) is not bool or (action == 'close' and not result['drain_verified'])
                or (action == 'close' and result['revision'] != expected_revision + 1)
                or (action == 'close' and last != {'id': operation_id, 'phase': 'completed', 'revision': result['revision']})
                or (last is not None and (not isinstance(last, dict) or set(last) != {'id', 'phase', 'revision'} or not isinstance(last['id'], str) or not _OP.fullmatch(last['id']) or last['phase'] not in {'reserved', 'draining', 'uncertain', 'completed'} or type(last['revision']) is not int or last['revision'] > result['revision']))
                or not isinstance(result['boot_id'], str) or not _OP.fullmatch(result['boot_id'])
                or result['cutover_authorized'] is not False or _runtime(installation) != (config, root)):
            raise ValueError('Controller response unverified')
        return result
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=2)
        except (OSError, asyncio.TimeoutError, ConnectionError):
            pass


def main():
    if not sys.flags.isolated:
        raise SystemExit('Python isolated mode is required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('bootstrap', 'serve', 'observe', 'close'))
    parser.add_argument('installation')
    parser.add_argument('--port', type=int)
    parser.add_argument('--operation')
    parser.add_argument('--revision', type=int)
    args = parser.parse_args()
    try:
        if args.action == 'bootstrap' and args.port is not None and args.operation is None and args.revision is None:
            print(json.dumps(bootstrap(args.installation, args.port), sort_keys=True))
        elif args.action == 'serve' and args.port is None and args.operation is None and args.revision is None:
            asyncio.run(serve(args.installation))
        elif args.action in {'observe', 'close'} and args.port is None:
            print(json.dumps(asyncio.run(control(args.installation, args.action, args.operation, args.revision)), sort_keys=True))
        else:
            raise ValueError('Invalid action')
    except Exception:
        raise SystemExit('Closed ingress unavailable or unverified') from None


if __name__ == '__main__':
    main()
