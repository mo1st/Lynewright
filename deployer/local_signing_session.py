"""Human-terminal-only, bounded management approval key session.

Run locally with ``python -m deployer.local_signing_session --help``.
Only public decision files leave this process; no network service is exposed.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import select
import stat
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deployer import management_sign
from deployer import management_generation_materialize_sign as materialize
from deployer import management_generation_launch_sign as launch
from deployer import management_generation_recovery_sign as recovery
from deployer import management_ingress_restart_sign as ingress_restart
from deployer import management_target_verify_sign as target_verify
from deployer import management_generation_cutover_sign as generation_cutover

IDLE_SECONDS = 600
ABSOLUTE_SECONDS = 1800
SIGNERS = {
    **dict.fromkeys(("restart", "resolve_no_effect", "generation_fence", "generation_snapshot",
                    "storage_identity_adopt", "storage_migration_fence",
                    "storage_migration_fence_release", "storage_migration_stage"), management_sign),
    "generation_materialize": materialize,
    "generation_launch": launch,
    "generation_target_retire": recovery,
    "generation_source_resume": recovery,
    "generation_ingress_restart": ingress_restart,
    "generation_target_verify": target_verify,
    "generation_cutover": generation_cutover,
    "generation_rollback": generation_cutover,
}


def terminal_input(prompt, deadline):
    """Read only the controlling terminal, without keeping a key past its deadline."""
    print(prompt, end="", flush=True)
    if os.name == "nt":
        import msvcrt
        chars = []
        special_key = False
        while time.monotonic() < deadline:
            if not msvcrt.kbhit():
                time.sleep(0.05)
                continue
            char = msvcrt.getwch()
            if special_key:
                special_key = False
                continue
            if char == "\x03":
                raise KeyboardInterrupt
            if char in ("\r", "\n"):
                print()
                return "".join(chars)
            if char == "\x1a":
                raise EOFError
            if char == "\b":
                if chars:
                    chars.pop()
                    print("\b \b", end="", flush=True)
            elif char in ("\x00", "\xe0"):
                special_key = True
            elif char.isprintable():
                chars.append(char)
                print(char, end="", flush=True)
    else:
        remaining = deadline - time.monotonic()
        if remaining > 0 and select.select([sys.stdin], [], [], remaining)[0]:
            line = sys.stdin.readline()
            if not line:
                raise EOFError
            return line.rstrip("\n")
    raise TimeoutError("Signing session expired; unlock a new session")


def read_request(path):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Request must be a regular file")
        raw = source.read(131073)
    if len(raw) > 131072:
        raise ValueError("Request too large")
    return raw


def validate_request(raw, installation, audience):
    if len(raw) > 131072:
        raise ValueError("Request too large")
    record = json.loads(raw)
    intent = record["intent"]
    signer = SIGNERS.get(intent["action"])
    if signer is None:
        raise ValueError("Unsupported request or signing role")
    intent, digest, details = signer.validate_request(raw)
    if (intent["installation_id"] != installation or intent["audience"] != audience
            or record.get("status") != "pending"):
        raise ValueError("Request is not pending for this installation and audience")
    return signer, intent, digest, details


def run_session(key, installation, audience, output_directory):
    started = last_activity = time.monotonic()
    try:
        while True:
            deadline = min(started + ABSOLUTE_SECONDS, last_activity + IDLE_SECONDS)
            path = terminal_input("Request path (or quit): ", deadline).strip()
            if time.monotonic() >= deadline:
                raise TimeoutError("Signing session expired; unlock a new session")
            last_activity = time.monotonic()
            if path == "quit":
                return
            try:
                request = Path(path)
                raw = read_request(request)
                signer, intent, digest, details = validate_request(raw, installation, audience)
                destination = output_directory / (intent["id"] + ".decision.json")
                if destination.exists():
                    raise FileExistsError("A decision already exists for this operation")
                for detail in details:
                    print(*detail)
                print("Exact management intent:", json.dumps(intent, indent=2, sort_keys=True))
                print("Intent SHA-256:", digest)
                deadline = min(started + ABSOLUTE_SECONDS, last_activity + IDLE_SECONDS)
                choice = terminal_input("Type approve, refuse, or cancel for this exact request: ", deadline).strip()
                if time.monotonic() >= deadline:
                    raise TimeoutError("Signing session expired; unlock a new session")
                last_activity = time.monotonic()
                if choice not in {"approve", "refuse", "cancel"}:
                    print("No decision signed")
                    continue
                if read_request(request) != raw:
                    raise ValueError("Request bytes changed; no decision signed")
                validate_request(raw, installation, audience)
                decision = signer.sign_request(raw, key, choice)
                if time.monotonic() >= min(started + ABSOLUTE_SECONDS, last_activity + IDLE_SECONDS):
                    raise TimeoutError("Signing session expired; no decision published")
                with destination.open("x", encoding="utf-8") as output:
                    json.dump(decision, output, sort_keys=True)
                    output.write("\n")
                print("Public signed decision:", destination)
            except TimeoutError:
                raise
            except (OSError, ValueError, TypeError, KeyError, SystemExit) as error:
                print("No decision published:", error)
    finally:
        key = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("management",), required=True)
    parser.add_argument("--installation", required=True)
    parser.add_argument("--audience", required=True)
    parser.add_argument("--public-key", required=True, help="trusted management approver Ed25519 hex")
    parser.add_argument("--private-key", required=True, type=Path)
    parser.add_argument("--output-directory", required=True, type=Path)
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("A human-operated terminal is required")
    if not args.output_directory.is_dir():
        raise SystemExit("Decision output directory must already exist")
    key = None
    try:
        encrypted = args.private_key.read_bytes()
        if not encrypted.startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----"):
            raise ValueError("An encrypted Ed25519 key is required")
        key = serialization.load_pem_private_key(encrypted, getpass.getpass("Management key passphrase: ").encode())
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("An encrypted Ed25519 key is required")
        public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        if public != args.public_key:
            raise ValueError("Management approver does not match signing key")
        run_session(key, args.installation, args.audience, args.output_directory)
    except (EOFError, KeyboardInterrupt, TimeoutError):
        print("Signing session closed; unlock a new session to continue")
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
    finally:
        key = None


if __name__ == "__main__":
    main()
