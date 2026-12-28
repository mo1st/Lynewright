"""Fixed full-state candidate policy shared by approval and execution."""
from functools import wraps
import hashlib
from pathlib import Path

_LOADED_PROFILE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def serialized_payload(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        from deployer.management_full_payload import _admission, payload_admission
        if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _LOADED_PROFILE_SHA256:
            raise ValueError('Full-state admission profile changed; restart required')
        if getattr(_admission, 'held', False):
            return function(*args, **kwargs)
        with payload_admission():
            return function(*args, **kwargs)
    return wrapped

MAX_FULL_STATE_DATA_BYTES = 16 * 1024 * 1024
MAX_FULL_STATE_PAYLOAD_BYTES = 32 * 1024 * 1024
FULL_STATE_HOST_MEMORY_RESERVE_BYTES = 128 * 1024 * 1024

FULL_POLICY = {"protocol": "lynewright.full-state-validator.v1", "entrypoint": "/lynewright/backend/private_release_probe.py",
               "admission_profile_sha256": _LOADED_PROFILE_SHA256,
               "network": "none", "host_mounts": "none", "image_volumes": "ignore", "root": "read-only",
               "pull": "never", "public_ports": "none", "logs": "disabled", "user": "10001:10001",
               "capabilities": "drop-all", "no_new_privileges": True, "container_auto_remove": True,
               "container_environment": "immutable image defaults; no host environment or secret mounts",
               "publisher_must_omit_production_secrets": True,
               "memory_bytes": 1073741824, "cpu_millis": 2000, "pids": 256,
               "tmpfs": {"/data": 268435456, "/packages": 134217728, "/tmp": 16777216},
               "tmpfs_options": ["rw", "nosuid", "nodev", "noexec", "mode=1777"],
               "timeout_seconds": 90, "output_bytes": 8192, "cleanup": "remove exact owned container id",
               "validation_effects": ["restore only the signed fenced snapshot into container tmpfs",
                                      "start API and MCP on container loopback", "check API health and MCP initialize/ping",
                                      "verify both services use the restored database", "require unchanged SQLite schema"],
               "production_effects": "none; no activation, cutover, restore, rollback or fence release",
               "max_payload_data_bytes": MAX_FULL_STATE_DATA_BYTES, "max_payload_json_bytes": MAX_FULL_STATE_PAYLOAD_BYTES,
               "host_memory_reserve_bytes": FULL_STATE_HOST_MEMORY_RESERVE_BYTES, "cutover_authorized": False}
