"""Worker-owned companion images/configuration and per-runtime proxy lifetime."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import threading
import time

from execution_contracts import canonical_json
from execution_contracts.network_recipe import NODE_SOCKET_PROXY, PYTHON_SOCKET_PROXY, COMPANION_HTTP_RELAY
from .source_control import COMMAND_UNAVAILABLE, SourceCommandError
from .http_broker import RuntimeHTTPBroker
from .oci_acquisition import PublicOCI


class CompanionRecoveryError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


class CompanionIdentityError(RuntimeError):
    """A companion's journal, labels or image differ from its approved assignment."""


class CompanionHosting:
    def __init__(self, worker):
        self.worker = worker
        self.brokers = {}
        self.lock = threading.Lock()
        worker.db.execute("CREATE TABLE IF NOT EXISTS companions(runtime_id TEXT NOT NULL,name TEXT NOT NULL,intent_hash TEXT NOT NULL,image_id TEXT NOT NULL DEFAULT '',state TEXT NOT NULL,PRIMARY KEY(runtime_id,name))")
        worker.db.execute("CREATE TABLE IF NOT EXISTS companion_images(reference TEXT PRIMARY KEY,image_id TEXT NOT NULL,owned INTEGER NOT NULL,verified_at REAL NOT NULL)")
        worker.db.commit()

    @staticmethod
    def name(intent, service): return 'lw-companion-' + intent.runtime_id[4:] + '-' + service.name

    def directory(self, intent):
        path = self.worker.root / intent.runtime_id
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink(): raise RuntimeError('Runtime directory is not private.')
        return path

    def mount(self, intent):
        folder = self.directory(intent) / 'broker'
        folder.mkdir(mode=0o755, exist_ok=True); folder.chmod(0o755)
        if folder.is_symlink(): raise RuntimeError('Broker mount cannot be a symlink.')
        return str(folder) + ':/lynewright-broker:ro,Z'

    def image(self, intent, service):
        worker = self.worker
        cached=worker.db.execute('SELECT * FROM companion_images WHERE reference=?',(service.image,)).fetchone()
        candidate=cached['image_id'] if cached else service.image
        acquired=False
        try: worker.podman(['image', 'exists', candidate])
        except SourceCommandError as exc:
            if exc.returncode != 1: raise
            self.collect()
            if worker.db.execute('SELECT COUNT(DISTINCT image_id) FROM companion_images WHERE owned=1').fetchone()[0]>=8:
                raise RuntimeError('Companion image cache is full; stop unused or uncertain runtimes first.')
            folder = self.directory(intent)
            free = shutil.disk_usage(worker.root).free
            # Compressed layers plus the expanded import need about 2.2x the
            # approved image bound; keep 2 GB of host headroom on top of that.
            allowance = max(1_500_000_000, int(service.max_image_bytes * 2.2))
            if free < max(3_000_000_000, allowance + 1_500_000_000): raise RuntimeError('Insufficient headroom for bounded companion acquisition.')
            def bound():
                worker.check_runtime_lease(intent)
                available = shutil.disk_usage(worker.root).free
                if available < 2_000_000_000 or free - available > allowance:
                    raise RuntimeError('Companion acquisition exceeded its host storage allowance.')
            directory = folder / ('oci-' + service.name)
            verified = PublicOCI(service.image, worker.target, service.max_image_bytes, check=bound).acquire(directory)
            # All manifest/config/layer hashes, expansion and platform metadata
            # are checked before handing this local directory to Podman.
            try:worker.podman(['image','exists',verified['image_id']])
            except SourceCommandError as exc:
                if exc.returncode!=1:raise
                worker.podman(['pull', 'dir:' + str(directory)], timeout=120 + service.max_image_bytes // 8_000_000, check=bound);acquired=True
            identity = verified['image_id']
            # Keep the verified identity record, not duplicate compressed layers.
            if directory.resolve().parent!=folder.resolve():raise RuntimeError('OCI cache is outside the owned runtime directory.')
            for path in directory.iterdir():
                if path.is_file() and not path.is_symlink() and (path.name=='manifest.json' or re.fullmatch(r'[a-f0-9]{64}',path.name)):
                    path.unlink()
            directory.rmdir()
        else: identity = candidate
        image = json.loads(worker.podman(['image', 'inspect', '--format=json', identity]))[0]
        owned=acquired or (cached and cached['owned']) or worker.db.execute('SELECT 1 FROM companion_images WHERE image_id=? AND owned=1',(image['Id'],)).fetchone() is not None
        worker.db.execute('INSERT INTO companion_images VALUES(?,?,?,?) ON CONFLICT(reference) DO UPDATE SET image_id=excluded.image_id,owned=excluded.owned,verified_at=excluded.verified_at',
                          (service.image,image['Id'],int(bool(owned)),time.time()));worker.db.commit()
        if image.get('Os') != 'linux' or image.get('Architecture') != worker.target.split('/')[1] or image.get('Size', service.max_image_bytes + 1) > service.max_image_bytes:
            self.collect()
            raise RuntimeError('Companion image exceeds its approved platform/size contract.')
        return image['Id']

    def collect(self):
        for row in self.worker.db.execute('SELECT DISTINCT image_id FROM companion_images WHERE owned=1').fetchall():
            identity=row['image_id']
            if self.worker.db.execute("SELECT 1 FROM companions WHERE image_id=? AND state<>'stopped'",(identity,)).fetchone():continue
            try:self.worker.podman(['image','rm','--no-prune',identity],timeout=30)
            except SourceCommandError:continue
            self.worker.db.execute('DELETE FROM companion_images WHERE image_id=?',(identity,));self.worker.db.commit()

    def inspect(self, intent, digest, service):
        row = self.worker.db.execute('SELECT * FROM companions WHERE runtime_id=? AND name=?', (intent.runtime_id, service.name)).fetchone()
        if row is None or row['intent_hash'] != digest or not row['image_id']:
            raise CompanionIdentityError('No durable companion assignment matches this runtime.')
        try: self.worker.podman(['container', 'exists', self.name(intent, service)])
        except SourceCommandError as exc:
            if exc.returncode == 1: return None
            raise
        value = json.loads(self.worker.podman(['inspect', '--format=json', self.name(intent, service)]))[0]
        labels = value.get('Config', {}).get('Labels') or {}
        if labels.get('lynewright.source.intent') != digest or labels.get('lynewright.source.companion') != service.name or value.get('Image') != row['image_id']:
            raise CompanionIdentityError('Companion ownership or image changed.')
        return value

    def provision(self, intent, digest):
        worker = self.worker
        for service in intent.companions:
            worker.check_runtime_lease(intent, force=True)
            if worker.db.execute('SELECT 1 FROM companions WHERE runtime_id=? AND name=?', (intent.runtime_id, service.name)).fetchone():
                raise RuntimeError('An uncertain companion start cannot be replayed.')
            worker.db.execute("INSERT INTO companions(runtime_id,name,intent_hash,state) VALUES(?,?,?,'acquiring')", (intent.runtime_id, service.name, digest)); worker.db.commit()
            image_id = self.image(intent, service)
            worker.db.execute("UPDATE companions SET image_id=?,state='creating' WHERE runtime_id=? AND name=?", (image_id, intent.runtime_id, service.name)); worker.db.commit()
            # Verify the fixed in-container relay interpreter before creating a service.
            worker.podman(['run', '--rm', '--pull=never', '--network=none', '--read-only', '--image-volume=ignore', '--cap-drop=ALL',
                '--security-opt=no-new-privileges', '--memory=134217728', '--pids-limit=16', '--user=' + service.user,
                '--entrypoint=' + service.python, image_id, '-I', '-c', 'import socket,http.client,json,base64'])
            args = ['create', '--pull=never', '--name=' + self.name(intent, service), '--network=none', '--read-only', '--image-volume=ignore',
                '--cap-drop=ALL', '--security-opt=no-new-privileges', '--log-driver=k8s-file', '--log-opt=max-size=1048576', '--user=' + service.user,
                '--label=lynewright.source.intent=' + digest, '--label=lynewright.source.companion=' + service.name,
                '--memory=' + str(service.memory_bytes), '--cpus=' + str(service.cpu_millis / 1000), '--pids-limit=' + str(service.pids),
                *getattr(worker, 'batch_flags', lambda _memory: [])(service.memory_bytes),
                '--tmpfs=/tmp:rw,nosuid,nodev,size=67108864,mode=1777', '--volume=' + self.mount(intent),
                '--env=HOME=/tmp', '--env=TMPDIR=/tmp']
            for path in service.temporary_paths:
                args += ['--tmpfs=' + path + ':rw,nosuid,nodev,size=67108864,mode=1777']
            env = service.environment | {'HTTP_PROXY': 'http://127.0.0.1:18080', 'HTTPS_PROXY': 'http://127.0.0.1:18080',
                'http_proxy': 'http://127.0.0.1:18080', 'https_proxy': 'http://127.0.0.1:18080', 'NO_PROXY': '127.0.0.1,localhost',
                'PYTHONDONTWRITEBYTECODE':'1','PYTHONUNBUFFERED':'1'}
            for key,value in env.items(): args.append('--env=' + key + '=' + value)
            configs = self.directory(intent) / ('config-' + service.name); configs.mkdir(mode=0o700)
            for index, configuration in enumerate(service.files):
                path = configs / str(index)
                value = configuration.content.replace('${managed_proxy_url}', 'http://127.0.0.1:18080').replace('${managed_random_secret}', secrets.token_hex(32))
                path.write_text(value); path.chmod(0o444)
                args.append('--volume=' + str(path) + ':' + configuration.path + ':ro,Z')
            if service.argv:
                args += ['--entrypoint=' + json.dumps(service.argv), image_id]
            else: args += [image_id]
            worker.check_runtime_lease(intent, force=True)
            worker.podman(args); worker.podman(['start', self.name(intent, service)])
            worker.podman(['exec', '--detach', self.name(intent, service), service.python, '-I', '-c', PYTHON_SOCKET_PROXY])
            worker.db.execute("UPDATE companions SET state='started' WHERE runtime_id=? AND name=?", (intent.runtime_id, service.name)); worker.db.commit()

    def start_broker(self, intent, digest):
        with self.lock:
            if intent.runtime_id in self.brokers: return
            self.mount(intent)
            path = self.directory(intent) / 'broker' / 'proxy.sock'
            if len(str(path).encode()) > 100: raise RuntimeError('Private broker socket path is too long.')
            path.unlink(missing_ok=True)
            active = threading.Event(); active.set()
            # The broker thread never reads the controller's SQLite connection.
            # Capture only container names and already-verified image assignments.
            names = {}
            for service in intent.companions:
                self.inspect(intent, digest, service)
                names[service.name] = self.name(intent, service)
            def companion_request(service, method, target, headers, body):
                payload = json.dumps({'port': service.port, 'method': method, 'path': target, 'headers': headers,
                                      'body': base64.b64encode(body).decode()}, separators=(',', ':')).encode()
                value = json.loads(self.worker.podman(['exec', '-i', names[service.name], service.python, '-I', '-c', COMPANION_HTTP_RELAY],
                    input_bytes=payload, max_output=2_800_000, timeout=17))
                value['body'] = base64.b64decode(value['body'], validate=True)
                return value
            server = RuntimeHTTPBroker(path, intent.network, intent.companions, companion_request,
                                       enabled=lambda: active.is_set() and not self.worker.stopping and time.monotonic()-self.worker.last_authorized < 45)
            path.chmod(0o666)  # The enclosing host runtime directory is mode 0700.
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            self.brokers[intent.runtime_id] = (server, active, thread)

    def recover(self, intent, digest):
        for service in intent.companions:
            try:
                value = self.inspect(intent, digest, service)
            except COMMAND_UNAVAILABLE:
                raise  # Podman did not answer: could not check, not an identity finding.
            except Exception:
                raise CompanionRecoveryError('broker_companion_identity_mismatch', 'A companion assignment no longer matches its approved identity.') from None
            if value is None:
                raise CompanionRecoveryError('broker_companion_missing', 'A journaled companion container is missing; it was not recreated.')
            row = self.worker.db.execute('SELECT state FROM companions WHERE runtime_id=? AND name=?',
                                         (intent.runtime_id, service.name)).fetchone()
            container_id = value.get('Id')
            if not isinstance(container_id, str) or not re.fullmatch(r'[a-f0-9]{64}', container_id):
                raise CompanionRecoveryError('broker_companion_identity_mismatch', 'A companion container id is invalid.')
            needs_proxy = row['state'] != 'started'
            if not value.get('State', {}).get('Running'):
                self.worker.db.execute("UPDATE companions SET state='recovering' WHERE runtime_id=? AND name=?",
                                       (intent.runtime_id, service.name))
                self.worker.db.commit()
                needs_proxy = True
                try:
                    self.worker.check_runtime_lease(intent, force=True)
                    self.worker.podman(['start', container_id])
                except Exception:
                    raise CompanionRecoveryError('broker_companion_start_failed', 'Podman could not start an existing approved companion.') from None
            if needs_proxy:
                try:
                    self.worker.check_runtime_lease(intent, force=True)
                    self.worker.podman(['exec', '--detach', container_id, service.python, '-I', '-c', PYTHON_SOCKET_PROXY])
                except Exception:
                    raise CompanionRecoveryError('broker_companion_start_failed', 'Podman could not start the approved companion proxy.') from None
                self.worker.db.execute("UPDATE companions SET state='started' WHERE runtime_id=? AND name=?", (intent.runtime_id, service.name))
                self.worker.db.commit()

    def source_proxy(self, intent):
        self.worker.podman(['exec', '--detach', self.worker.name(intent), 'node', '-e', NODE_SOCKET_PROXY])

    def stop(self, intent, digest):
        with self.lock:
            value = self.brokers.pop(intent.runtime_id, None)
        if value:
            server, active, thread = value; active.clear(); server.shutdown(); server.server_close(); thread.join(timeout=2)
        for service in intent.companions:
            row = self.worker.db.execute('SELECT image_id FROM companions WHERE runtime_id=? AND name=?', (intent.runtime_id,service.name)).fetchone()
            if not row or not row['image_id']: continue
            value = self.inspect(intent, digest, service)
            if value:
                container_id = value.get('Id')
                if not isinstance(container_id, str) or not re.fullmatch(r'[a-f0-9]{64}', container_id):
                    raise RuntimeError('Companion container id is invalid.')
                self.worker.podman(['rm', '--force', container_id])
            self.worker.db.execute("UPDATE companions SET state='stopped' WHERE runtime_id=? AND name=?", (intent.runtime_id, service.name)); self.worker.db.commit()
        self.collect()

    def healthy(self, intent, digest):
        return all((value := self.inspect(intent, digest, service)) and value.get('State', {}).get('Running') for service in intent.companions)
