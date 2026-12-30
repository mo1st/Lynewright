# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rules that need no container. They run on every system."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import threading
import time

import pytest

from execution_contracts.apps import AppCall, AppReport

from apphelper import config, containerfile, door, gateway, sandbox, selftest
from apphelper.calls import CallFailed, Calls
from apphelper.capacity import Capacity, NoRoom, Tail, clean, hide
from apphelper.client import Client, ServerAway, ServerRefused
from apphelper.command_jobs import CommandJobs, Refused, openapi, read_form
from apphelper.inside import files, proxy
from apphelper.journal import Journal
from apphelper.lanes import Lanes
from apphelper.podman import Podman, PodmanFailed, PodmanUnknown
from apphelper.run import SECRETS_NEEDED, Runner, pause_seconds

from .fake_server import TOKEN, FakeServer, pack
from .sample_apps import SHOUT_COMMAND, command_plan, web_plan

GOOD = {"LYNEWRIGHT_APP_HELPER_API_URL": "https://lynewright.example.com", "LYNEWRIGHT_APP_HELPER_TOKEN": TOKEN, "LYNEWRIGHT_APP_HELPER_ID": "dw_" + "a" * 32}
APP = "app_" + "1" * 24
VERSION = "apv_" + "2" * 24
REGISTRIES = ("docker.io", "ghcr.io")


# --- settings

def test_settings_have_defaults_and_can_all_be_changed():
    settings = config.load(GOOD)
    assert settings.max_builds == 2 and settings.open_address == "localhost:8090" and TOKEN not in repr(settings)
    changed = config.load({**GOOD, "LYNEWRIGHT_APP_HELPER_MAX_BUILDS": "5", "LYNEWRIGHT_APP_KEEP_VERSIONS": "7", "LYNEWRIGHT_APP_REGISTRIES": "docker.io, registry.example.com",
                           "LYNEWRIGHT_APP_HELPER_PROXY_PORTS": "443", "LYNEWRIGHT_APP_HELPER_OPEN_BASE": "apps.example.com", "LYNEWRIGHT_APP_HELPER_OPEN_SCHEME": "https",
                           "LYNEWRIGHT_APP_HELPER_OPEN_PUBLIC_PORT": "443"})
    assert (changed.max_builds, changed.keep_versions, changed.proxy_ports, changed.open_address) == (5, 7, (443,), "apps.example.com")
    assert changed.registries == ("docker.io", "registry.example.com")


@pytest.mark.parametrize("name, value", [
    ("API_URL", "http://lynewright.example.com"), ("API_URL", "https://user:pass@example.com"), ("API_URL", "https://example.com/path"), ("TOKEN", "short"),
    ("ID", "someone"), ("MAX_APPS", "0"), ("MAX_APPS", "many"), ("OPEN_BASE", "a b"), ("BLOCKED_NETWORKS", "nonsense"), ("NO_SUCH_THING", "1"), ("PROXY_PORTS", "0"),
])
def test_wrong_settings_are_named(name, value):
    with pytest.raises(config.SettingError, match=name.replace("_", ".")):
        config.load({**GOOD, f"LYNEWRIGHT_APP_HELPER_{name}": value})


def test_plain_http_only_for_this_computer():
    assert config.load({**GOOD, "LYNEWRIGHT_APP_HELPER_API_URL": "http://127.0.0.1:8000"}).api_url


# --- the options of every container

def test_every_container_is_closed():
    values = sandbox.options(memory_mb=100, cpu_millis=500, pids=20, temporary_mb=10)
    for needed in ("--network=none", "--read-only", "--read-only-tmpfs=false", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=10001:10001",
                   "--memory=104857600", "--memory-swap=104857600", "--cpus=0.5", "--pids-limit=20", "--image-volume=ignore", "--http-proxy=false"):
        assert needed in values
    assert not any("privileged" in value or "docker.sock" in value or "podman.sock" in value for value in values)
    assert "--network=x:ip=10.89.0.3,mac=02:57:0a:59:00:03" in sandbox.options(memory_mb=1, cpu_millis=1, pids=1, temporary_mb=1, network="x", address="10.89.0.3")
    assert "--tmpfs=/dev/shm:rw,nosuid,nodev,noexec,size=33554432,mode=1777" in sandbox.options(memory_mb=32, cpu_millis=1, pids=1, temporary_mb=1, shared_mb=64)
    assert "--dns=127.0.0.1" in sandbox.options(memory_mb=1, cpu_millis=1, pids=1, temporary_mb=1, network="x")


def test_a_program_is_a_list_of_words_and_never_a_shell():
    assert sandbox.program(["python", "a b", "$(id)"], "image") == ['--entrypoint=["python"]', "image", "a b", "$(id)"]
    assert sandbox.program([], "image") == ["image"]


def test_the_proxy_is_known_only_with_listed_hosts():
    assert "HTTP_PROXY" not in sandbox.run_environment(web_plan())
    values = sandbox.run_environment(web_plan(environment={"JAVA_TOOL_OPTIONS": "-Xmx64m"}), ("10.0.0.2", 3128))
    assert values["https_proxy"] == "http://10.0.0.2:3128" and values["JAVA_TOOL_OPTIONS"].endswith("-Xmx64m") and values["PORT"] == "8080"


# --- the gate

@pytest.mark.parametrize("host, good", [("api.example.com", True), ("a.b.example.org", True), ("example.org", False), ("evil-example.org", False),
                                        ("api.example.com.evil.net", False), ("example.com", False)])
def test_host_list(host, good):
    assert proxy.host_allowed(host, ["api.example.com", "*.example.org"]) is good


@pytest.mark.parametrize("address, good", [
    ("93.184.216.34", True), ("2606:2800:220:1:248:1893:25c8:1946", True), ("10.0.0.1", False), ("127.0.0.1", False), ("169.254.169.254", False), ("192.168.1.1", False),
    ("172.16.5.5", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False), ("::1", False), ("fe80::1", False), ("fd00::1", False),
    ("::ffff:10.0.0.1", False), ("::ffff:93.184.216.34", False), ("64:ff9b::a00:1", False), ("2002:a00:1::", False), ("198.18.0.1", False)])
def test_only_public_addresses(address, good):
    assert proxy.public_address(address) is good


def test_blocked_networks():
    import ipaddress
    assert not proxy.public_address("93.184.216.34", [ipaddress.ip_network("93.184.216.0/24")])


def ask_gate(gate: proxy.Gate, request: bytes) -> bytes:
    async def run() -> bytes:
        server = await asyncio.start_server(gate.out, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        writer.write(request)
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        server.close()
        return answer
    return asyncio.run(run())


def names(**found: str):
    async def resolve(host, port, **_more):
        if host.replace(".", "_") not in found:
            raise OSError("unknown")
        return [(2, 1, 6, "", (address, port)) for address in found[host.replace(".", "_")].split(",")]
    return resolve


@pytest.mark.parametrize("request_line, status", [
    ("CONNECT other.example:443", b"403"), ("CONNECT good.example:22", b"403"), ("CONNECT inside.example:443", b"403"), ("CONNECT mixed.example:443", b"403"),
    ("CONNECT gone.example:443", b"502"), ("GET http://user@good.example/", b"403"), ("GET https://good.example/", b"403"), ("GET /path", b"403"),
    ("CONNECT 127.0.0.1:443", b"403"), ("TRACE http://good.example/", b"403"), ("CONNECT good.example", b"403")])
def test_the_gate_refuses(request_line, status):
    async def never(*_arguments):
        raise AssertionError("must not connect")
    gate = proxy.Gate({"hosts": ["good.example", "inside.example", "mixed.example", "gone.example", "127.0.0.1"]}, connector=never,
                      resolver=names(good_example="93.184.216.34", inside_example="10.0.0.5", mixed_example="93.184.216.34,10.0.0.5", **{"127_0_0_1": "127.0.0.1"}))
    assert ask_gate(gate, f"{request_line} HTTP/1.1\r\n\r\n".encode()).split(b" ", 2)[1] == status


def test_the_gate_connects_to_the_checked_address_and_fixes_the_host():
    seen = {}

    async def scenario() -> bytes:
        async def upstream(reader, writer):
            seen["head"] = await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()
        real = await asyncio.start_server(upstream, "127.0.0.1", 0)

        async def connect(address, port):
            seen["address"] = (address, port)
            return await asyncio.open_connection(*real.sockets[0].getsockname())
        gate = proxy.Gate({"hosts": ["good.example"]}, resolver=names(good_example="93.184.216.34"), connector=connect)
        server = await asyncio.start_server(gate.out, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        writer.write(b"GET http://good.example/a?b=1 HTTP/1.1\r\nHost: other.example\r\nProxy-Authorization: x\r\nAccept: */*\r\n\r\n")
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        return answer
    assert asyncio.run(scenario()).endswith(b"ok")
    assert seen["address"] == ("93.184.216.34", 80)
    assert seen["head"].startswith(b"GET /a?b=1 HTTP/1.1\r\nHost: good.example\r\n") and b"other.example" not in seen["head"] and b"Proxy" not in seen["head"]


# --- container files

def written(text: str) -> list[str]:
    return containerfile.check(text, REGISTRIES)[0].splitlines()


def test_a_usual_container_file_gets_full_names():
    text, images = containerfile.check("ARG V=3.12\nFROM python:${V}-slim AS Build\nRUN pip install \\\n  # why\n  flask\nCOPY --from=nginx:1.29 /a /b\n"
                                       "FROM build\nCOPY --from=0 --chown=1:1 a b\n", REGISTRIES)
    assert images == ["docker.io/library/python:3.12-slim", "docker.io/library/nginx:1.29"]
    assert text == ("ARG V=3.12\nFROM docker.io/library/python:3.12-slim AS build\nRUN pip install   flask\nCOPY --from=docker.io/library/nginx:1.29 /a /b\n"
                    "FROM build\nCOPY --from=0 --chown=1:1 a b\n")


CACHE = "--mount=type=cache,target=/x"


@pytest.mark.parametrize("text", [
    "FROM other.example/x", "FROM localhost/x", "FROM docker-archive:/etc/passwd", "FROM dir:/etc", "RUN id", "", "FROM python\nRUN --network=host id",
    "FROM python\nRUN \\\n  --network=host id", "FROM python\nrun --security=insecure id", "FROM python\nRUN echo '<<EOF'\nRUN --network=host id\n",
    "FROM python\nRUN echo \\ \nRUN --network=host id", "FROM python\nADD http://127.0.0.1/x /y", "FROM python\nARG U=http://a\nADD $U /y", "FROM python\nADD [\"https://a/b\", \"/y\"]",
    "FROM python\nCOPY --from=localhost/secret / /", "FROM python\nRUN --mount=type=secret,id=a cat", "FROM python\nRUN --mount=type=bind,from=localhost/a,target=/x id",
    "FROM python\nONBUILD RUN id", "# escape=`\nFROM python", "FROM python\nADD git@github.com:a/b.git /x", "FROM $NOTHING", "FROM python\nCOPY --from=$X / /",
    # Read in another way by the build tool than by a search for words.
    "FROM python\nRUN --mount=type=cache,id=../../../../home/x/.config,target=/x id",
    "FROM python\nRUN\t--network=host id", "FROM python\nADD\thttp://127.0.0.1/x /y", "FROM python\nCOPY\t--from=localhost/a:b / /y", "FROM python\nFROM\tlocalhost/x", "FROM python\nONBUILD\tRUN id",
    "FROM python\nRU\\\nN --network=host id", "FROM python\nRUN --net\\\nwork=host id", "FROM python\nRUN \\\n# why\n\n--network=host id",
    f"FROM python\nRUN {CACHE}\t--network=host id", f"FROM python\nRUN echo '<<E'\nRUN {CACHE} --network=host id", "FROM python\nRUN echo '<<E'\nCOPY --chown=0 --from=localhost/a:b / /y",
    "FROM python\nRUN echo a \\\u00a0\nRUN --network=host id", "FROM python\nRUN\u00a0--network=host id", "FROM python\nRUN\u2003id", "FROM python\nRUN id\u2028RUN --network=host id",
    "FROM python\nADD [\"http:\\/\\/127.0.0.1:8000/x\",\"/y\"]", "FROM python\nADD http:/\\/127.0.0.1/x /y", "FROM python\nCOPY [\"http:\\/\\/127.0.0.1/x\", \"/y\"]",
    "FROM python\nRUN --mount=type=bind,\"from=localhost/a:b\",target=/x id", "FROM python\nRUN --mount=type=bind,target=/x id", "FROM python\nRUN --mount=target=/x id",
    # Signs, words and ends that are not clear.
    "FROM python\nRUN id\x00", "FROM python\nRUN id\x0b--x", "FROM python\nRUN id\rRUN --network=host id", "FROM python\nRUN id\x85", "FROM python\nRUN a\u200bb", "FROM python\nRUN id \\\\\n--network=host",
    "FROM python\nRUN id \\ \\\n", "FROM python\nINCLUDE x", "FROM python\n\u017fHELL [\"sh\"]", "FROM python\nRUN", "FROM python\nRUN --network=default", "FROM python\n<<E RUN id",
    # Options.
    "FROM python\nRUN --network=none id", "FROM python\nRUN -- --network=host id", "FROM python\nRUN \"--network=host\" id", "FROM python\nRUN \\--network=host id", "FROM python\nRUN --device=/dev/sda id",
    "FROM python\nRUN --mount=type=cache,from=python,target=/x id", "FROM python\nRUN --mount=type=cache,source=/etc,target=/x id", "FROM python\nRUN --mount=type=cache,target=$HOME id",
    "FROM python\nRUN --mount=type=cache,type=bind,target=/x id", "FROM python\nRUN --mount=type=cache,\"target=/x\" id", "FROM python\nRUN --mount type=cache id", "FROM python\nRUN --mount=type=ssh id",
    "FROM python\nRUN --mount=type=tmpfs,target=/x,from=python id", "FROM python\nRUN --MOUNT=type=cache,target=/x id", "FROM python\nCMD --network=host", "FROM python\nENV --x=1 A=b",
    "FROM python\nCOPY --chown=$U a b", "FROM python\nCOPY --chown=\"a b\" a b", "FROM python\nCOPY --exclude=x a b", "FROM python\nCOPY --chown=1 --chown=2 a b", "FROM python\nCOPY --FROM=localhost/a / /",
    "FROM python\nCOPY --from=0 / /", "FROM python AS a\nCOPY --from=a / /", "FROM python\nFROM python\nCOPY --from=1 / /", "FROM python\nCOPY --from=\u00b2 / /", "FROM python\nCOPY a", "FROM python\nCOPY [\"a\", 1]",
    "FROM --platform=\"linux/amd64\" python", "FROM --network=host python", "FROM python AS scratch", "FROM python AS a\nFROM python AS A", "FROM python AS a b", "FROM python\nHEALTHCHECK --x=1 CMD id",
    # Text blocks.
    "FROM python\nRUN <<EOT\necho hi\nEOT", "FROM python\nRUN cat <<-'EOT' > /a\nhi\nEOT", "FROM python\nRUN cat<<EOT\nhi\nEOT", "FROM python\nRUN 3<<4 id", "FROM python\nCOPY <<EOT /a\nhi\nEOT",
    # ADD.
    "FROM python\nADD app.tar.gz /srv", "FROM python\nADD APP.TGZ /srv", "FROM python\nADD * /srv", "FROM python\nADD dist/*.t* /srv", "FROM python\nADD /etc /srv", "FROM python\nADD ../x /srv",
    "FROM python\nADD \"a b\" /srv", "FROM python\nADD --checksum=sha256:0 a /b", "FROM python\nADD --from=localhost/a a /b", "FROM python\nADD https://github.com/a/b.git /b", "FROM python\nADD a"])
def test_risky_container_files_are_refused(text):
    with pytest.raises(containerfile.NotAllowed):
        containerfile.check(text, REGISTRIES)


def test_deep_and_long_things_are_refused_like_all_others():
    for text in ("COPY " + "[" * 60_000, "COPY [" + "1" * 5000 + "]", "COPY --from=" + "1" * 5000 + " / /", "COPY --from=" + "0" * 5000 + " / /", "COPY " + "[" * 9000 + "]" * 9000):
        with pytest.raises(containerfile.NotAllowed):
            containerfile.check(f"FROM python\n{text}\n", REGISTRIES)
        with pytest.raises(containerfile.NotAllowed, match="ONBUILD"):
            containerfile.check_later("python", [text], REGISTRIES)


def refused_quickly(text: str, words: str) -> None:
    import tracemalloc
    tracemalloc.start()
    began = time.monotonic()
    try:
        with pytest.raises(containerfile.NotAllowed, match=words):
            containerfile.check(text, REGISTRIES)
        assert time.monotonic() - began < 5 and tracemalloc.get_traced_memory()[1] < 50_000_000
    finally:
        tracemalloc.stop()


def test_values_made_of_values_do_not_grow():
    double = "ARG A0=" + "x" * 20 + "\n" + "".join(f"ARG A{number + 1}=$A{number}${{A{number}}}\n" for number in range(60)) + "FROM python\n"
    refused_quickly(double, "longer than 4096")
    refused_quickly("ARG A=" + "x" * 4000 + "\nARG B=" + "$A" * 2000 + "\nFROM python\n", "longer than 4096")
    refused_quickly("ARG A=" + "x" * 3000 + "\nFROM python:$A$A\n", "longer than 4096")
    refused_quickly("FROM python:" + "x" * 5000 + "\n", "longer than 4096")
    refused_quickly("ARG A=" + "x" * 5000 + "\nFROM python\n", "longer than 4096")
    refused_quickly("".join(f"ARG A{number}=1\n" for number in range(101)) + "FROM python\n", "more than 100")
    refused_quickly("ARG " + " ".join(f"A{number}=1" for number in range(101)) + "\nFROM python\n", "more than 100")
    refused_quickly("ARG X\n" * 101 + "FROM python\n", "more than 100")
    assert containerfile.check("ARG A=3\nARG B=$A.12\nARG C=${B}-${D:-slim}\nFROM python:$C\n", REGISTRIES)[1] == ["docker.io/library/python:3.12-slim"]
    assert containerfile.check("ARG A=" + "x" * 4094 + "\nFROM python\n" + "ARG X=1\n" * 300, REGISTRIES)[1] == ["docker.io/library/python"]


def test_one_instruction_has_a_limit():
    refused_quickly("FROM python\nRUN echo " + "x" * 65_536 + "\n", "longer than 65536")
    refused_quickly("FROM python\nRUN echo \\\n" + "xxxxxxxxxxxxxxx \\\n" * 200_000 + "y\n", "longer than 65536")
    refused_quickly("FROM python\nHEALTHCHECK " + "--retries=1 " * 5000 + "CMD id\n", "more than 50")
    assert len(written("FROM python\nRUN echo " + "x" * 60_000 + "\n")[1]) == 60_009


@pytest.mark.parametrize("piece", ["a<<1 ", "a<<1", "1<<  1 ", "$((1 << 4)) ", "<<<", "'\"", "\\ ", "--a ", "1 <<\t(", "a=", "${a-", "\t"])
def test_long_instructions_are_read_in_a_moment(piece):
    text = f"FROM python\nRUN echo {piece * (60_000 // len(piece))}\nLABEL a={piece * (60_000 // len(piece))}\n"
    began = time.monotonic()
    try:
        containerfile.check(text, REGISTRIES)
    except containerfile.NotAllowed:
        pass
    assert time.monotonic() - began < 2


@pytest.mark.parametrize("rest, block", [
    ("echo $((1 << 4))", False), ("echo $((1<<2))", False), ("echo a<<4", False), ("cat <<< word", False), ("echo $((x<<$n)) b<<(1)", False), ("echo 3 << 4", False),
    ("cat <<E", True), ("cat <<4", True), ("cat 3<<4", True), ("cat '3'<<4", True), ("cat a<<E", True), ("cat <<-E", True), ("cat << E", True), ("cat a <<", True), ("\"\"<<4", True), ("a<<1 b <<E", True)])
def test_text_blocks_are_told_from_shifts(rest, block):
    assert containerfile._text_block(rest) is block


NODE_FILE = """\
# syntax=docker/dockerfile:1.7
ARG NODE_VERSION=22
FROM --platform=$BUILDPLATFORM node:${NODE_VERSION}-alpine AS Base
WORKDIR /app

FROM base AS deps
COPY package.json package-lock.json* ./
RUN --mount=type=cache,target=/root/.npm,id=npm npm ci

FROM base AS builder
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ENV NEXT_TELEMETRY_DISABLED=1
RUN \\
  if [ -f yarn.lock ]; then yarn run build; \\
  # npm is the usual one
  elif [ -f package-lock.json ]; then npm run build; \\

  else echo "No lock\tfile." && exit 1; \\
  fi

FROM base AS runner
RUN addgroup --system --gid 1001 nodejs && \\
\tadduser --system --uid 1001 nextjs
COPY --from=builder --chown=nextjs:nodejs --link /app/.next/standalone ./
USER nextjs
EXPOSE 3000
healthcheck --interval=30s --timeout=3s CMD wget -q -O- http://localhost:3000/ || exit 1
CMD ["node", "server.js"]
"""
NODE_WRITTEN = """\
ARG NODE_VERSION=22
FROM docker.io/library/node:22-alpine AS base
WORKDIR /app
FROM base AS deps
COPY package.json package-lock.json* ./
RUN npm ci
FROM base AS builder
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ENV NEXT_TELEMETRY_DISABLED=1
RUN if [ -f yarn.lock ]; then yarn run build;   elif [ -f package-lock.json ]; then npm run build;   else echo "No lock\tfile." && exit 1;   fi
FROM base AS runner
RUN addgroup --system --gid 1001 nodejs &&  adduser --system --uid 1001 nextjs
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
USER nextjs
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=3s CMD wget -q -O- http://localhost:3000/ || exit 1
CMD ["node", "server.js"]
"""
PYTHON_FILE = """\
\ufeff# A small service\r
FROM python:3.12-slim\r
ENV PYTHONUNBUFFERED=1 \\\r
    GREETING="Größe: 5 µm, 日本語"\r
WORKDIR /srv\r
ADD requirements.txt .\r
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked --mount=type=tmpfs,target=/var/tmp,size=64m \\\r
    pip install -r requirements.txt \\\r
    # not needed later\r
 && rm -rf /tmp/*   \r
RUN echo $((1 << 4)) $((1<<2)) && bash -c 'cat <<< "$HOME"'\r
ADD --chown=1000:1000 ./src/ /srv/src/\r
CMD exec gunicorn --bind :$PORT main:app\r
"""
PYTHON_WRITTEN = """\
FROM docker.io/library/python:3.12-slim
ENV PYTHONUNBUFFERED=1     GREETING="Größe: 5 µm, 日本語"
WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt  && rm -rf /tmp/*
RUN echo $((1 << 4)) $((1<<2)) && bash -c 'cat <<< "$HOME"'
COPY --chown=1000:1000 ./src/ /srv/src/
CMD exec gunicorn --bind :$PORT main:app
"""


@pytest.mark.parametrize("given, expected", [(NODE_FILE, NODE_WRITTEN), (PYTHON_FILE, PYTHON_WRITTEN)])
def test_real_container_files_are_written_anew(given, expected):
    result, _images = containerfile.check(given, REGISTRIES)
    assert result == expected and containerfile.check(result, REGISTRIES)[0] == result


@pytest.mark.parametrize("text, images", [
    ("# Go\nFROM golang:1.24 AS build\nWORKDIR /src\nCOPY go.mod go.sum ./\nRUN --mount=type=cache,target=/go/pkg/mod go mod download -x\nCOPY . .\n"
     "RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build CGO_ENABLED=0 GOOS=$TARGETOS go build -ldflags=\"-s -w\" -o /out/server ./cmd/server\n"
     "FROM scratch\nCOPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/\nCOPY --from=build --chmod=0755 /out/server /server\nUSER 65532:65532\nENTRYPOINT [\"/server\"]\n",
     ["golang:1.24"]),
    ("FROM composer:2 AS vendor\nWORKDIR /app\nCOPY composer.* ./\nRUN composer install --no-dev --no-interaction \\\n\t--prefer-dist --no-scripts\n"
     "FROM php:8.4-apache\nRUN docker-php-ext-install pdo_mysql \\\n    # and the rest\n    && a2enmod rewrite\nENV APACHE_DOCUMENT_ROOT /var/www/html/public\n"
     "RUN sed -ri -e 's!/var/www/html!${APACHE_DOCUMENT_ROOT}!g' /etc/apache2/sites-available/*.conf\nCOPY --from=vendor /app/vendor/ vendor/\nCOPY . /var/www/html\nVOLUME [\"/var/www/html/storage\"]\n",
     ["composer:2", "php:8.4-apache"]),
    ("FROM maven:3.9-eclipse-temurin-21 AS build\nWORKDIR /build\nCOPY pom.xml .\nRUN --mount=type=cache,target=/root/.m2 mvn -B dependency:go-offline\nCOPY src ./src\nRUN mvn -B package -DskipTests\n"
     "FROM eclipse-temurin:21-jre\nLABEL org.opencontainers.image.title=\"Shop\" \\\n      maintainer='someone'\nARG JAR=build/target/*.jar\nCOPY --from=0 /build/target/*.jar /app.jar\n"
     "STOPSIGNAL SIGTERM\nSHELL [\"/bin/bash\", \"-c\"]\nHEALTHCHECK NONE\nENTRYPOINT [\"java\", \"-jar\", \"/app.jar\"]\n",
     ["maven:3.9-eclipse-temurin-21", "eclipse-temurin:21-jre"]),
    ("# escape=\\\n# Rust\n\n  FROM rust:1-slim as b\n  WORKDIR /s\n  COPY [\"Cargo.toml\", \"a file.txt\", \"./\"]\n  RUN cargo build --release && cargo test -- --nocapture\nFROM debian:bookworm-slim\nMAINTAINER me\n"
     "COPY --from=b /s/target/release/x /x\nCMD [\"/x\", \"--port\", \"80\"]\n", ["rust:1-slim", "debian:bookworm-slim"]),
])
def test_usual_projects_are_accepted(text, images):
    result, found = containerfile.check(text, REGISTRIES)
    assert found == ["docker.io/library/" + name for name in images]
    assert containerfile.check(result, REGISTRIES)[0] == result and "#" not in result and "--mount" not in result and "\\" not in result
    assert len(result.splitlines()) == len([line for line in result.splitlines() if line.split(" ")[0] in containerfile.INSTRUCTIONS])


def as_the_tool_reads_it(text: str) -> list[tuple[str, list[str]]]:
    """(instruction, options) of each line, after the parser of the build tool: lines, continuations, then words with -- until the first other word."""
    result, lines = [], iter(text.split("\n"))
    for line in lines:
        line = line.lstrip()
        if not line or line.startswith("#"):
            continue
        part = line
        while re.search(r"\\[ \t]*$", part):
            line = re.sub(r"\\[ \t]*$", "", line)
            part = next((item for item in lines if item.strip() and not item.lstrip().startswith("#")), "")
            line += part
        word, *rest = re.split(r"[\t\v\f\r ]+", line.strip(), maxsplit=1)
        options, left = [], (rest or [""])[0]
        while (left := left.lstrip()).startswith("--"):
            option, quote, place = "", "", 0
            while place < len(left) and (quote or not left[place].isspace()):
                char = left[place]
                if char == "\\":
                    place += 1
                    option += left[place:place + 1]
                elif quote or char not in "\"'":
                    option, quote = option + ("" if char == quote else char), "" if char == quote else quote
                else:
                    quote = char
                place += 1
            options.append(option)
            left = left[place:]
        result.append((word.upper(), options))
    return result


def test_no_mixture_brings_a_risky_option_through():
    """Many ways to write the same risky line. Each is refused, or what is written has nothing of it."""
    assert as_the_tool_reads_it("RU\\\n# x\nN --a\t--b=\"c d\" id\nCOPY --x a --b") == [("RUN", ["--a", "--b=c d"]), ("COPY", ["--x"])]
    import random
    chance = random.Random(20_261_230)
    risky = ["RUN --network=host id", f"RUN {CACHE} --network=host id", "RUN --mount=type=bind,from=localhost/a,target=/x id", "RUN --mount=type=cache,id=../../x,target=/x id", "RUN --security=insecure id",
             "RUN --device=/dev/fuse id", "COPY --from=localhost/a:b / /y", "COPY --chown=0 --from=localhost/a:b / /y", "ADD http://127.0.0.1/x /y", "ADD app.tar /y", "ONBUILD ADD x /y",
             f"RUN {CACHE} id", "ADD x /y", "COPY --link x /y", "RUN --network=default id"]
    ends = ["\\\n", "\\ \t\n", "\\\r\n", "\\\n# why \\\n", "\\\n\n", "\\\n \t\n\t# x\n", "\\\\\n", "\\\u00a0\n", "\n", "\r"]
    before = ["", "RUN echo '<<E'\n", "RUN cat <<E\n", "RUN echo \\\n", "RUN echo \"\n", "# x \\\n", "RUN echo '\\\n", "LABEL a='\n", "\\\n", " \t", "\u3000", "RUN echo \\\\\n"]
    accepted = 0
    for _ in range(20_000):
        line, foreign = chance.choice(risky), False
        for _change in range(chance.randrange(4)):
            place = chance.randrange(len(line) + 1)
            kind = chance.randrange(5)
            foreign |= kind > 2  # Another sign can turn an option into a harmless word of the shell.
            if kind == 0:
                line = line.replace(" ", chance.choice(["\t", "  ", " \t", "\u00a0", "\x0b", "\x0c", " \\\n"]), chance.choice([1, -1]))
            elif kind == 1:
                line = line[:place] + chance.choice(ends) + line[place:]
            elif kind == 2:
                line = "".join(chance.choice([char.upper(), char.lower(), char]) for char in line)
            elif kind == 3:
                line = line[:place] + chance.choice(["\"", "'", "\\", "\"\"", "''"]) + line[place:]
            else:
                line = line[:place] + chance.choice(["\t", " ", "\ufeff", "\u200b", "\x00", "$A", "{", ","]) + line[place:]
        text = "FROM python\nARG A\n" + chance.choice(before) + line + chance.choice(["", "\n", "\nRUN id\n", "\nE\n"])
        try:
            result = written(text)
        except containerfile.NotAllowed:
            continue
        accepted += 1
        read = as_the_tool_reads_it("\n".join(result) + "\n")
        assert [word for word, _options in read] == [item.split(" ")[0] for item in result]
        for (word, options), item in zip(read, result):
            assert word in {"FROM", "ARG", "RUN", "COPY", "LABEL"} and all(word == "COPY" and re.fullmatch(r"--chown=[a-z0-9]+|--from=docker\.io/[a-z0-9./:-]+", option) for option in options), (text, result)
            if not foreign and "echo" not in item:
                assert not re.search(r"--(network|mount|security|device|from=localhost)|https?:", item, re.IGNORECASE), (text, result)
        assert containerfile.check("\n".join(result) + "\n", REGISTRIES)[0].splitlines() == result
    assert accepted > 1000


def test_what_an_image_brings_along_is_checked():
    containerfile.check_later("python", ["COPY . /usr/src/app", "RUN npm install && npm cache clean", "ENV A $A", "ARG B"], REGISTRIES)
    for line in ("RUN --mount=type=cache,target=/x id", "RUN\tid", "COPY --from=python / /", "ADD . /x", "FROM python", "RUN echo a \\\n b", "RUN --network=host id", "copy . /x", "ONBUILD RUN id"):
        with pytest.raises(containerfile.NotAllowed, match="ONBUILD"):
            containerfile.check_later("python", ["RUN id", line], REGISTRIES)


def test_the_builder_checks_the_base_image_too():
    from apphelper.build import BuildFailed, Builder
    later: list[str] = []
    made = Builder.__new__(Builder)
    made.settings, made.podman = config.Settings(), type("P", (), {"image": lambda _self, _name: {"Id": "1", "Config": {"OnBuild": later}}})()  # type: ignore[assignment]
    made._check_later("1", "python")
    later.append("RUN --mount=type=cache,id=../../x,target=/x id")
    with pytest.raises(BuildFailed, match="ONBUILD"):
        made._check_later("1", "python")


# --- the door of an app

@pytest.fixture
def rude(monkeypatch):
    """A program that answers in a rude way. ``serve(first, again)`` sends ``first`` and then ``again`` for ever; the door leads to it."""
    import socket
    listener = socket.create_server(("127.0.0.1", 0))
    ended = threading.Event()

    def serve(first: bytes, again: bytes = b"", pause: float = 0.02) -> str:
        def talk(program: socket.socket) -> None:
            with program, contextlib.suppress(OSError):
                program.sendall(first)
                while not ended.wait(pause):
                    program.sendall(again)

        def wait() -> None:
            with contextlib.suppress(OSError):
                while True:
                    threading.Thread(target=talk, args=(listener.accept()[0],), daemon=True).start()
        threading.Thread(target=wait, daemon=True).start()
        return "door"

    monkeypatch.setattr(door, "dial", lambda _door, timeout: socket.create_connection(listener.getsockname(), timeout))
    yield serve
    ended.set()
    listener.close()


ENDLESS = [(b"+", b"HTTP/1.1 100 Continue\r\n\r\n"), (b"+HTTP/1.1 200 OK\r\nX: ", b"a"), (b"+", b"H"), (b"", b"")]


def limits_alive() -> int:
    return sum(1 for thread in threading.enumerate() if thread.name == "limit")


@pytest.mark.parametrize("first, again", ENDLESS)
def test_a_health_check_ends_whatever_the_program_sends(rude, first, again):
    began = time.monotonic()
    assert door.healthy(rude(first, again), "/", 8080, timeout=0.6) == (False, "The program did not answer the health check in time.")
    assert 0.5 < time.monotonic() - began < 3
    if not again and sys.platform == "win32":
        return  # Windows does not wake a silent wait, and no helper runs there.
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    began = time.monotonic()
    assert not door.healthy("door", "/", 8080, timeout=30, stop=stop.is_set)[0] and time.monotonic() - began < 3
    until = time.monotonic() + 3
    while limits_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert not limits_alive()


def test_a_good_health_check_leaves_nothing_behind(rude):
    place = rude(b"+HTTP/1.1 204 No Content\r\n\r\n")
    for path in ("/", ""):
        assert door.healthy(place, path, 8080, timeout=30)[0]
    until = time.monotonic() + 3
    while limits_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert not limits_alive()


@pytest.mark.parametrize("first, again, status", [
    *[(first, again, 504) for first, again in ENDLESS], (b"+HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"0", 504), (b"+HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n", b"a", 504),
    (b"+HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n", b"data: 1\n\n", 200), (b"-", b"", 503)])
def test_a_request_to_an_app_ends_in_time(rude, first, again, status):
    place = rude(first, again)
    runner = type("R", (), {"door": lambda _self, _instance: place, "look_now": threading.Event()})()
    made = Calls(None, None, runner, None, None, 1)  # type: ignore[arg-type]
    call, began = AppCall(call_id="apc_" + "3" * 24, app_id=APP, timeout_seconds=1), time.monotonic()
    try:
        found = made.ask({"instance_json": "{}"}, web_plan(), call, b"")[0]
    except CallFailed as exc:
        found = exc.status
    assert found == status and time.monotonic() - began < 4
    made.close()


# --- texts

def test_secrets_disappear_in_all_usual_forms():
    secret = 'p"a/ss word+1'
    import base64
    from urllib.parse import quote
    text = f"{secret} {quote(secret, safe='')} {json.dumps(secret)} {base64.b64encode(secret.encode()).decode()} \x1b[31mred\x1b[0m"
    assert clean(text, [secret]) == '[hidden] [hidden] "[hidden]" [hidden]' + ("" if len(secret) % 3 == 0 else "=" * (3 - len(secret) % 3)) + " red"
    assert hide("abc", [""]) == "abc"
    # Colours inside a secret must not bring it back.
    assert "topsecret" not in clean("top\x1b[1msecret", ["topsecret"])


def test_the_tail_keeps_the_end():
    tail = Tail(100)
    tail.add(b"a" * 500 + b"end")
    assert tail.text().endswith("end") and len(tail.text()) == 100
    assert clean("10%\r50%\r100%\nnext\r\nlast", []) == "100%\nnext\nlast"


# --- room

def test_memory_is_promised_before_a_start(tmp_path):
    room = Capacity(config.Settings(memory_mb=1000), tmp_path)
    room.take("a", 700, "This app")
    with pytest.raises(NoRoom, match="300 of 1000 MB"):
        room.take("b", 400, "This app")
    room.take("a", 900, "This app")  # The same one may change.
    done = threading.Event()
    threading.Thread(target=lambda: (room.wait("b", 400, "This build", lambda: None), done.set()), daemon=True).start()
    assert not done.wait(0.3)
    room.give_back("a")
    assert done.wait(3) and room.used_mb == 400
    # A build gives its memory back, so a start waits for it. Running apps do not, so waiting ends with a reason.
    room.take("build", 500, "This build")
    room.give_back("b")
    done.clear()
    threading.Thread(target=lambda: (room.wait("new:x", 800, "This app", lambda: None, patience=0), done.set()), daemon=True).start()
    assert not done.wait(0.3)
    room.give_back("build")
    assert done.wait(3)
    room.promise("app:x", 800)
    room.give_back("new:x")
    with pytest.raises(NoRoom, match="Stop another app"):
        room.wait("build", 400, "This build", lambda: None, patience=0)
    room.give_back("app:x")
    room.take("b", 400, "This build")
    with pytest.raises(NoRoom, match="larger computer"):
        room.wait("c", 2000, "This build", lambda: None)
    with pytest.raises(NoRoom, match="disk space"):
        room.check_disk(10**9, "This build")


def test_lanes_keep_the_order_of_one_app_and_do_not_block_others():
    lanes, seen, gate = Lanes(4, "test"), [], threading.Event()
    lanes.add("a", lambda: (gate.wait(5), seen.append("a1")))
    lanes.add("a", lambda: 1 / 0)
    lanes.add("a", lambda: seen.append("a2"))
    assert not lanes.add("a", lambda: None, only_if_free=True)
    other = threading.Event()
    lanes.add("b", other.set)
    assert other.wait(2) and seen == []
    gate.set()
    until = time.monotonic() + 3
    while lanes.busy("a") and time.monotonic() < until:
        time.sleep(0.01)
    assert seen == ["a1", "a2"]
    lanes.close()


def test_pauses_grow_to_the_longest():
    assert [pause_seconds(number, 5, 300) for number in (1, 2, 3, 4, 7, 8, 5000)] == [5, 10, 20, 40, 300, 300, 300]


# --- the journal

def test_the_journal_keeps_reports_until_they_are_taken(tmp_path):
    journal = Journal(tmp_path)
    for lease in ("a", "a", "b"):
        journal.queue_report("{}", lease)
    first = journal.reports()
    assert [row["lease_id"] for row in first] == ["a", "a"]
    journal.close()
    journal = Journal(tmp_path)
    journal.drop_reports([row["id"] for row in first])
    assert [row["lease_id"] for row in journal.reports()] == ["b"]
    mark = journal.mark()
    journal.add_session("token", "web", time.time() + 5)
    assert journal.session("token", "web") and not journal.session("token", "other") and not journal.session("wrong", "web")
    assert b"token\x00" not in (tmp_path / "helper.sqlite3").read_bytes() and journal.mark() == mark
    journal.close()


# --- the runner, with a Podman that only answers

class SilentPodman:
    """Gives fixed answers; ``None`` stands for no answer in time."""

    helper = "h"

    def __init__(self, containers=None, container=None):
        self.answers = {"containers": containers, "container": container}
        self.removed: list[str] = []

    def containers(self, role: str = ""):
        if self.answers["containers"] is None:
            raise PodmanUnknown("no answer")
        return self.answers["containers"]

    def container(self, name: str):
        if self.answers["container"] is None:
            raise PodmanUnknown("no answer")
        return self.answers["container"] or None

    def image(self, name):
        return None

    def ours(self, kind):
        return []

    def run(self, *words, **more):
        raise PodmanUnknown("no answer")

    def stream(self, *words, **more):
        raise PodmanUnknown("no answer")

    def remove_container(self, name, **more):
        self.removed.append(name)

    remove_network = remove_secret = remove_volume = remove_image = remove_container


@pytest.fixture
def runner(tmp_path):
    settings = config.Settings(memory_mb=1000)
    journal = Journal(tmp_path)
    made = Runner(SilentPodman(), None, journal, Capacity(settings, tmp_path), settings, tmp_path)  # type: ignore[arg-type]
    yield made
    made.close()
    journal.close()


def running(runner: Runner, plan=None, **changes) -> None:
    plan = plan or web_plan()
    runner.journal.put_app(**{**{
        "app_id": APP, "slug": "web", "project_id": "p", "version_id": VERSION, "plan_sha256": "0" * 64, "plan_json": plan.model_dump_json(), "image_id": "sha256:" + "1" * 64,
        "desired": "running", "state": "running", "instance_json": json.dumps({"base": "b", "container": "b", "gate": "b-gate", "network": "b-net", "secrets": {}}), "restarts": 0}, **changes})


def reports(runner: Runner) -> list[AppReport]:
    return [AppReport.model_validate_json(row["report_json"]) for row in runner.journal.reports(100)]


def settle(runner: Runner) -> None:
    until = time.monotonic() + 5
    while runner.lanes.busy(APP) and time.monotonic() < until:
        time.sleep(0.01)


def test_no_answer_of_podman_never_means_gone(runner):
    running(runner)
    with pytest.raises(PodmanUnknown):
        runner.look()
    runner.podman.answers["containers"] = {}  # The list is empty, but the second question gets no answer.
    runner.look()
    settle(runner)
    assert runner.journal.app(APP)["state"] == "running" and not runner.podman.removed and not reports(runner)


def state(**values) -> dict:
    return {"Id": "x", "State": {"Status": "exited", "Running": False, "ExitCode": 1, "OOMKilled": False, **values}, "Config": {"Labels": {}}}


@pytest.mark.parametrize("rule, facts, before, after, code", [
    ({}, state(), 0, "waiting_to_restart", "program_ended"),
    ({}, state(ExitCode=137), 500, "waiting_to_restart", "memory_over"),  # Limit 0: it never gives up.
    ({"limit": 3}, state(), 2, "waiting_to_restart", "program_ended"),
    ({"limit": 3}, state(), 3, "failed", "restarts_used_up"),
    ({"when": "never"}, state(), 0, "failed", "program_ended"),
    ({"when": "on_failure"}, state(ExitCode=0), 0, "stopped", ""),
    ({"when": "on_failure"}, state(ExitCode=2), 0, "waiting_to_restart", "program_ended"),
])
def test_what_happens_after_the_end_of_a_program(runner, rule, facts, before, after, code):
    running(runner, web_plan(restart=rule), restarts=before)
    runner.podman.answers.update(containers={}, container=facts)
    runner.look()
    settle(runner)
    app, report = runner.journal.app(APP), reports(runner)[-1]
    assert (app["state"], report.state, report.error_code) == (after, after, code)
    assert app["desired"] == ("running" if after == "waiting_to_restart" else "stopped")


def test_a_stop_does_not_wait_for_a_restart_that_hangs(runner, rude, monkeypatch):
    """The program runs but never answers, and the plan gives it an hour. The restart gives way to the order behind it."""
    place = rude(b"+", b"HTTP/1.1 100 Continue\r\n\r\n")
    running(runner, web_plan(health={"path": "/", "start_seconds": 3600}), state="waiting_to_restart", next_start=0)
    runner.podman.answers["container"] = state(Running=True, Status="running")
    monkeypatch.setattr(runner, "door", lambda _instance: place)
    monkeypatch.setattr("apphelper.run.healthy", lambda *words, **more: door.healthy(*words, **{**more, "timeout": 30}))
    runner.tick()
    time.sleep(0.5)
    assert runner.lanes.busy(APP) and not runner.lanes.followed(APP)
    stopped, began = threading.Event(), time.monotonic()
    runner.lanes.add(APP, stopped.set)
    assert stopped.wait(5) and time.monotonic() - began < 3
    app = runner.journal.app(APP)
    assert app["state"] == "waiting_to_restart" and app["restarts"] == 0 and [item.state for item in reports(runner)] == ["starting"]


def test_lost_secrets_are_asked_for_again(runner):
    running(runner, web_plan(secrets=[{"name": "A_TOKEN", "credential_ref": "a"}]), state="waiting_to_restart", next_start=0)
    runner.podman.answers["container"] = {}  # Podman says clearly that nothing is there.
    runner._restart(APP)
    assert reports(runner)[-1].error_code == SECRETS_NEEDED


def test_the_server_decides_what_should_run(runner):
    running(runner)
    stopped = []
    runner.stop = lambda app_id: (stopped.append(app_id), (runner.journal.app(app_id), ""))[1]
    row = {"app_id": APP, "version_id": VERSION, "image_id": "sha256:" + "1" * 64, "plan_sha256": "0" * 64, "desired": "running"}
    runner.reconcile([row], time.time() + 1)
    runner.reconcile([], time.time() - 60)  # The answer is older than the start of the app.
    settle(runner)
    assert not stopped
    runner.reconcile([{**row, "desired": "stopped"}], time.time() + 1)
    settle(runner)
    assert stopped == [APP]
    # An app that this computer does not know is reported once and never started by guessing.
    other = {**row, "app_id": "app_" + "9" * 24}
    runner.reconcile([row, other], time.time() + 1)
    runner.reconcile([row, other], time.time() + 1)
    assert [item.error_code for item in reports(runner) if item.app_id == other["app_id"]] == ["image_missing"]


def test_only_things_with_our_label_are_removed():
    calls = []

    class Fake(Podman):
        def container(self, name):
            return {"Id": "abc", "Config": {"Labels": {"lynewright.app-helper": "somebody else"}}}

        def run(self, *words, **more):
            calls.append(words)
            return b""
    with pytest.raises(PodmanFailed, match="belongs to something else"):
        Fake(helper="me").remove_container("x")
    assert not calls


@pytest.mark.skipif(sys.platform == "win32", reason="uses a small shell script")
def test_a_slow_podman_is_unknown_and_not_failed(tmp_path):
    slow = tmp_path / "podman"
    slow.write_text("#!/bin/sh\nsleep 5\n")
    slow.chmod(0o755)
    with pytest.raises(PodmanUnknown):
        Podman(str(slow), helper="h", timeout=0.3).run("ps")


# --- the self-test must also fail

@pytest.mark.parametrize("change, words", [
    ({"memory_stopped": False}, "memory limit"), ({"processes_stopped": False}, "number of processes"), ({"root_writable": True}, "write outside"),
    ({"capabilities": 1}, "administrator"), ({"user": 0}, "administrator"), ({"no_new_privileges": False}, "new rights"), ({"temporary_full": False}, "size limit"),
    ({"processor_limited": False}, "processor limit"), ({}, "")])
def test_a_missing_limit_is_named(monkeypatch, change, words):
    good = {"user": 10001, "capabilities": 0, "no_new_privileges": True, "memory_stopped": True, "processes_stopped": True, "temporary_full": True,
            "processor_limited": True, "root_writable": False}
    monkeypatch.setattr(selftest, "_answer", lambda *_a, **_m: {**good, **change})
    proof = selftest.Proof()
    selftest.limits(None, type("N", (), {"tool": lambda *_a, **_m: []})(), proof)  # type: ignore[arg-type]
    assert proof.limits_enforced is (not change) and (not change or words in " ".join(proof.problems))


# --- the client

def test_every_visitor_is_asked_about(monkeypatch):
    client, asked = Client("http://127.0.0.1:1", TOKEN), []

    def post(path, value, **_more):
        asked.append(value.get("visitors", []))
        assert len(asked[-1]) <= 1000
        return {"apps": [{"app_id": "a"}], "gone": [name for name in asked[-1] if name.endswith("00")]}
    monkeypatch.setattr(client, "post", post)
    people = [f"user:{number}" for number in range(1, 2502)]
    assert client.wanted(people) == ([{"app_id": "a"}], [f"user:{number}00" for number in range(1, 26)])
    assert [len(some) for some in asked] == [1000, 1000, 501] and sum(asked, []) == people
    assert client.wanted() == ([{"app_id": "a"}], []) and asked[3:] == [[]]


def test_the_client_tells_away_from_refused(tmp_path):
    server = FakeServer()
    client = Client(server.url, TOKEN)
    assert client.claim_order(0) is None and client.wanted() == ([], [])
    app = server.app("web", {"main.py": "print(1)"}, web_plan())
    server.order(app, "build")
    order, lease, _until = client.claim_order(0)
    client.source(order, lease, tmp_path / "a.tar.gz")
    server.sources[order.order_id] = pack({"main.py": "print(2)"})
    with pytest.raises(ServerRefused, match="not the one that was approved"):
        client.source(order, lease, tmp_path / "b.tar.gz")
    with pytest.raises(ServerRefused, match="409"):
        client.source(order, "wrong", tmp_path / "c.tar.gz")
    server.away = True
    with pytest.raises(ServerAway):
        client.wanted()
    server.close()
    with pytest.raises(ServerAway):
        client.wanted()
    with pytest.raises(ServerAway) as fault:
        Client("http://127.0.0.1:9", TOKEN).wanted()
    assert TOKEN not in str(fault.value)


# --- command programs

def jobs(tmp_path) -> CommandJobs:
    settings = config.Settings(memory_mb=1000)
    made = CommandJobs(None, None, type("R", (), {"hidden": {}})(), Journal(tmp_path), Capacity(settings, tmp_path), settings, tmp_path / "jobs")  # type: ignore[arg-type]
    made.pool.submit = lambda *arguments: made.__dict__.setdefault("started", []).append(arguments)  # type: ignore[method-assign, assignment]
    return made


def form(args: str, *uploads: tuple[str, str, bytes]) -> tuple[bytes, str]:
    parts = [b'--b\r\nContent-Disposition: form-data; name="args"\r\n\r\n' + args.encode()]
    parts += [f'--b\r\nContent-Disposition: form-data; name="{name}"; filename="{file}"\r\n\r\n'.encode() + data for name, file, data in uploads]
    return b"\r\n".join(parts) + b"\r\n--b--\r\n", "multipart/form-data; boundary=b"


def test_a_job_request_becomes_words(tmp_path):
    made, app = jobs(tmp_path), {"app_id": APP, "slug": "shout", "plan_json": command_plan().model_dump_json(), "instance_json": "{}"}

    def post(args: str, *uploads, command: str = "shout") -> tuple[int, dict]:
        body, kind = form(args, *uploads)
        call = AppCall(call_id="apc_" + "3" * 24, app_id=APP, method="POST", path=f"/jobs/{command}", headers={"content-type": kind}, commands=[SHOUT_COMMAND])
        status, _headers, answer = made.answer(app, call, body)
        return status, json.loads(answer)
    file = ("file", "a.txt", b"hello\r\nworld\x00")
    status, answer = post('{"times": 3}', file)
    assert status == 202
    argv = made.__dict__["started"][0][4]
    assert argv == ["/job/inputs/input-file.txt", "--times", "3", "--wait", "0", "--output", "/job/result.txt"]
    with tarfile.open(tmp_path / "jobs" / answer["job_id"] / "in.tar") as archive:
        assert archive.extractfile("input-file.txt").read() == file[2]
    # The same with one plain field for each value, as the forms of a line send it.
    body = (b'--b\r\nContent-Disposition: form-data; name="times"\r\n\r\n4\r\n--b\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nhi\r\n--b--\r\n')
    call = AppCall(call_id="apc_" + "3" * 24, app_id=APP, method="POST", path="/jobs/shout", headers={"content-type": "multipart/form-data; boundary=b"}, commands=[SHOUT_COMMAND])
    assert made.answer(app, call, body)[0] == 202 and made.__dict__["started"][1][4][1:3] == ["--times", "4"]
    assert post("{}", file)[0] == 429
    made.jobs.clear()
    for args, uploads, command, expected in (
            ("{}", [], "shout", 422), ("nonsense", [file], "shout", 422), ('{"times": 6}', [file], "shout", 422), ('{"times": "--x"}', [file], "shout", 422), ('{"x": 1}', [file], "shout", 422),
            ("{}", [("file", "../a.txt", b"")], "shout", 422), ("{}", [("file", "a.exe", b"")], "shout", 422), ("{}", [("file", "a.txt", b"x" * 100_001)], "shout", 422),
            ("{}", [file, ("more", "a.txt", b"")], "shout", 422), ("{}", [file], "other", 404)):
        assert post(args, *uploads, command=command)[0] == expected, (args, uploads and uploads[0][:2], command)
    call = AppCall(call_id="apc_" + "3" * 24, app_id=APP, path="/jobs/unknown", commands=[SHOUT_COMMAND])
    assert made.answer(app, call, b"")[0] == 404
    made.journal.close()


def test_forms_are_read_strictly():
    assert read_form(SHOUT_COMMAND, b'{"args": {"a": 1}}', "application/json") == ({"a": 1}, {}) == read_form(SHOUT_COMMAND, b'{"a": 1}', "application/json")
    assert read_form(SHOUT_COMMAND, b"", "") == ({}, {}) == read_form(SHOUT_COMMAND, b"--b--\r\n", "multipart/form-data; boundary=b")
    for body, kind in ((b"{", "application/json"), (b"[]", "application/json"), (b"x", "text/plain"), (b"x", "multipart/form-data; boundary=b")):
        with pytest.raises(Refused):
            read_form(SHOUT_COMMAND, body, kind)


def test_the_description_of_a_command_app():
    document = openapi("shout", [SHOUT_COMMAND, SHOUT_COMMAND.model_copy(update={"id": "hidden", "enabled": False})])
    assert set(document["paths"]) == {"/jobs/shout", "/jobs/{job_id}", "/jobs/{job_id}/files/{name}"}
    body = document["paths"]["/jobs/shout"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert body["required"] == ["file"] and body["properties"]["times"]["maximum"] == 5


# --- files inside the container

@pytest.fixture
def places(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "WORK", tmp_path / "work")
    monkeypatch.setattr(files, "JOB", tmp_path / "job")
    monkeypatch.setattr(files, "IMAGE", tmp_path / "image")
    (tmp_path / "job").mkdir()
    return tmp_path


def give(monkeypatch, data: bytes) -> None:
    monkeypatch.setattr(files.sys, "stdin", type("In", (), {"buffer": io.BytesIO(data)})())


def test_an_archive_cannot_leave_its_folder(places, monkeypatch):
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for name, link in (("good/a.txt", ""), ("../out.txt", ""), ("/abs.txt", ""), ("good/link", "/etc/passwd"), ("good/up", "../../../x")):
            item = tarfile.TarInfo(name)
            if link:
                item.type, item.linkname = tarfile.SYMTYPE, link
            else:
                item.size = 1
            archive.addfile(item, io.BytesIO(b"x"))
    give(monkeypatch, target.getvalue())
    found = files.unpack({"root": "good", "max_files": 100, "max_bytes": 1000})
    assert set(found["skipped"]) >= {"../out.txt", "good/link", "good/up"}
    assert not (places / "work" / "out.txt").exists() and not (places / "out.txt").exists() and (places / "work" / "src" / "good" / "a.txt").exists()


def test_too_much_source_and_wrong_folders_are_named(places, monkeypatch):
    for settings, words in (({"root": ".", "max_files": 1, "max_bytes": 1000}, "larger than"), ({"root": ".", "max_files": 9, "max_bytes": 3}, "larger than"),
                            ({"root": "nowhere", "max_files": 9, "max_bytes": 1000}, "not in the source"), ({"root": ".", "containerfile": "Dockerfile", "max_files": 9, "max_bytes": 1000}, "Dockerfile")):
        give(monkeypatch, pack({"a": "one", "b": "two"}))
        with pytest.raises(files.Problem, match=words):
            files.unpack(settings)


def test_pack_puts_the_program_in_its_place(places, monkeypatch):
    for name in ("src/sub/main.py", "src/sub/.out/old", "src/other.py", "out/bin/tool"):
        (places / "work" / name).parent.mkdir(parents=True, exist_ok=True)
        (places / "work" / name).write_text(name)
    target = io.BytesIO()
    monkeypatch.setattr(files.sys, "stdout", type("Out", (), {"buffer": target})())
    files.pack({"root": "sub"})
    target.seek(0)
    with tarfile.open(fileobj=target) as archive:
        found = {item.name: item for item in archive}
    assert {"app", "app/main.py", "app/.out", "app/.out/bin/tool"} <= set(found) and "app/.out/old" not in found and "app/other.py" not in found
    assert all(item.uid == 0 for item in found.values())


def test_only_real_files_of_the_job_are_results(places):
    job = places / "job"
    for name in ("a.txt", "b.png", "inputs/input-x.txt", "output/deep/c.txt"):
        (job / name).parent.mkdir(parents=True, exist_ok=True)
        (job / name).write_text(name)
    secret = places / "secret.txt"
    secret.write_text("secret")
    try:
        os.symlink(secret, job / "link.txt")
        os.symlink(places, job / "folder")
    except OSError:
        pass  # Windows allows links only with a special right.
    assert files.outputs("*.txt") == ["a.txt"] and files.outputs("*") == ["a.txt", "b.png"] and files.outputs("*/*") == []
    assert files.outputs("*", "output") == ["a.txt", "b.png", "output/deep/c.txt"]


# --- the browser side

@pytest.mark.parametrize("host, slug", [("my-app.localhost:8090", "my-app"), ("MY-APP.localhost", "my-app"), ("localhost:8090", ""), ("a.b.localhost", ""),
                                        ("my-app.localhost.evil.example", ""), ("my-app.evil.example", ""), ("127.0.0.1:8090", ""), ("-x.localhost", "")])
def test_the_host_name_names_the_app(host, slug):
    assert gateway.slug_of(host, "localhost") == slug


def test_cookies_are_kept_apart():
    given = [("Cookie", f"a=1; {gateway.COOKIE}=token; b=2; {gateway.COOKIE}=second"), ("Accept", "*/*")]
    assert gateway.own_cookie(given) == (["token", "second"], [("Cookie", "a=1; b=2"), ("Accept", "*/*")])
    assert gateway.own_cookie(given, "https") == ([], [("Cookie", "a=1; b=2"), ("Accept", "*/*")])
    assert gateway.own_cookie([("Cookie", f"__Host-{gateway.COOKIE}=token")], "https") == (["token"], [])
    assert gateway.safe_set_cookie("a=1; Domain=.example.com; Path=/; HttpOnly") == "a=1; Path=/; HttpOnly"
    for name in (gateway.COOKIE, "__Host-" + gateway.COOKIE, "__HOST-" + gateway.COOKIE.upper(), "=" + gateway.COOKIE, " = " + gateway.COOKIE):
        assert gateway.safe_set_cookie(f"{name}=stolen; Path=/") is None


@pytest.mark.parametrize("method, headers, foreign", [
    ("GET", {}, False), ("POST", {"Origin": "http://web.localhost:8090", "Sec-Fetch-Site": "same-origin"}, False),
    ("POST", {"Origin": "http://other.localhost:8090"}, True), ("POST", {"Origin": "null"}, True), ("GET", {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "no-cors"}, True),
    ("GET", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}, False),
    ("GET", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}, True),
    ("POST", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}, True)])
def test_other_pages_cannot_use_a_private_app(method, headers, foreign):
    assert gateway.from_elsewhere(method, list(headers.items()), "web.localhost:8090") is foreign


def visit(gate: gateway.Gateway, request: str) -> str:
    import socket
    browser, server = socket.socketpair()
    assert gate._come("127.0.0.1")
    threading.Thread(target=gate._serve, args=(server, "127.0.0.1"), daemon=True).start()
    browser.settimeout(5)
    browser.sendall(request.encode())
    data = b""
    while chunk := browser.recv(65_536):
        data += chunk
    browser.close()
    return data.decode("latin-1")


def test_tickets_and_public_apps(tmp_path):
    journal, asked = Journal(tmp_path), []
    for number, slug in enumerate(("private", "away", "second", "public")):
        app_here(journal, slug, number)

    def check(slug, ticket):
        asked.append((slug, ticket))
        if slug == "away":
            raise ServerAway("gone")
        return slug == "public" or ticket == "good", 600, "user:7"
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: ("", "It is stopped."), check)
    get = "GET {} HTTP/1.1\r\nHost: {}.localhost\r\n{}\r\n"
    assert " 401 " in visit(gate, get.format("/", "private", "")) and " 401 " in visit(gate, get.format("/", "away", ""))
    assert " 403 " in visit(gate, get.format("/?lynewright_ticket=bad", "private", ""))
    assert " 503 " in visit(gate, get.format("/?lynewright_ticket=good", "away", ""))
    answer = visit(gate, get.format("//evil.example/?lynewright_ticket=good&x=1", "private", ""))
    assert " 303 " in answer and "Location: /evil.example/?x=1" in answer or "Location: /?x=1" in answer
    token = answer.split(f"{gateway.COOKIE}=")[1].split(";")[0]
    assert "It is stopped." in visit(gate, get.format("/", "private", f"Cookie: {gateway.COOKIE}={token}\r\n"))
    assert " 401 " in visit(gate, get.format("/", "second", f"Cookie: {gateway.COOKIE}={token}\r\n"))
    assert "It is stopped." in visit(gate, get.format("/", "public", ""))
    count = len(asked)
    visit(gate, get.format("/", "public", ""))
    assert len(asked) == count  # The answer for a public app is remembered for a short time.
    for number in range(20):  # Names that are not here look like private apps, and the server is not bothered.
        assert " 401 " in visit(gate, get.format("/", f"unknown-{number}", "")) and " 403 " in visit(gate, get.format("/?lynewright_ticket=good", f"unknown-{number}", ""))
    assert len(asked) == count and not gate.addresses and not gate.live
    # Another app under the same domain added a wrong cookie before the right one.
    assert "It is stopped." in visit(gate, get.format("/", "private", f"Cookie: {gateway.COOKIE}=wrong; {gateway.COOKIE}={token}\r\n"))
    for bad in ("GET / HTTP/1.1\r\n\r\n", "GET http://x/ HTTP/1.1\r\nHost: public.localhost\r\n\r\n", "nonsense\r\n\r\n", "GET / HTTP/1.1\r\nHost: public.localhost\r\nBad Header: 1\r\n\r\n"):
        assert " 40" in visit(gate, bad)[:14]
    journal.close()


def app_here(journal: Journal, slug: str, number: int = 1) -> str:
    app_id = "app_" + f"{number:x}" * 24
    journal.put_app(app_id=app_id, slug=slug, project_id="p", version_id=VERSION, plan_sha256="0" * 64, plan_json="{}", image_id="", desired="running", state="running")
    return app_id


def test_with_https_the_cookie_belongs_to_one_address(tmp_path):
    journal = Journal(tmp_path)
    app_here(journal, "web")
    gate = gateway.Gateway(config.Settings(open_base="apps.example.net", open_scheme="https"), journal, lambda slug: ("", "It is stopped."), lambda slug, ticket: (ticket == "good", 600, "user:7"))
    answer = visit(gate, "GET /?lynewright_ticket=good HTTP/1.1\r\nHost: web.apps.example.net\r\n\r\n")
    cookie = next(line for line in answer.split("\r\n") if line.startswith("Set-Cookie: ")).removeprefix("Set-Cookie: ")
    assert cookie.startswith(f"__Host-{gateway.COOKIE}=") and "; Secure" in cookie and "; Path=/" in cookie and "Domain" not in cookie
    value = cookie.split(";")[0]
    assert "It is stopped." in visit(gate, f"GET / HTTP/1.1\r\nHost: web.apps.example.net\r\nCookie: {value}\r\n\r\n")
    assert " 401 " in visit(gate, f"GET / HTTP/1.1\r\nHost: web.apps.example.net\r\nCookie: {value.removeprefix('__Host-')}\r\n\r\n")
    journal.close()


def test_sign_ins_end_when_the_app_or_the_person_is_out(tmp_path):
    from apphelper.main import Helper
    journal = Journal(tmp_path)
    helper = Helper.__new__(Helper)
    helper.journal, helper.gateway = journal, gateway.Gateway(config.Settings(), journal, lambda slug: ("", ""), lambda slug, ticket: (False, 0, ""))
    ids = {slug: app_here(journal, slug, number) for number, slug in enumerate(("one", "two"))}

    def sign_in() -> None:
        for slug in ids:
            for person in ("user:7", "user:8"):
                journal.add_session(slug + person, slug, time.time() + 60, person)

    def open_now() -> list[str]:
        return [slug + person for slug in ids for person in ("user:7", "user:8") if journal.session(slug + person, slug)]

    def server_says(gone=(), **modes) -> None:
        helper._visitors([{"app_id": ids[slug], "slug": slug, **({"open_mode": mode} if mode else {})} for slug, mode in modes.items()], list(gone))

    sign_in()
    assert journal.visitors() == ["user:7", "user:8"]
    server_says(one="", two="")  # An older server says nothing about it.
    server_says(one="private", two="private")
    server_says(one="private", two="private")
    assert len(open_now()) == 4
    server_says(gone=["user:8"], one="private", two="private")
    assert open_now() == ["oneuser:7", "twouser:7"] and journal.visitors() == ["user:7"]
    server_says(one="closed", two="private")
    assert open_now() == ["twouser:7"]
    sign_in()
    server_says(one="closed", two="public")
    assert open_now() == []
    sign_in()
    journal.close()
    helper.journal = helper.gateway.journal = journal = Journal(tmp_path)  # The change came while the helper was off.
    server_says(one="private", two="private")
    assert open_now() == []
    journal.close()


def test_a_public_app_gives_no_sign_in_that_could_stay(tmp_path):
    from apphelper.main import Helper
    journal = Journal(tmp_path)
    app_id = app_here(journal, "web")
    person: list = [""]
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: ("", "It is stopped."), lambda slug, ticket: (True, 600, person[0]))
    link = "GET /a?lynewright_ticket=any&x=1 HTTP/1.1\r\nHost: web.localhost\r\n\r\n"
    answer = visit(gate, link)
    assert " 303 " in answer and "Location: /a?x=1" in answer and "Set-Cookie" not in answer and not journal._all("SELECT * FROM sessions")
    helper = Helper.__new__(Helper)
    helper.journal, helper.gateway = journal, gate

    def left_after(before: str, mode: str) -> list[str]:
        journal.drop_sessions("web")
        journal.set_fact("open:" + app_id, before)
        for item, whose in (("nameless", ""), ("named", "user:7")):
            journal.add_session(item, "web", time.time() + 60, whose)
        helper._visitors([{"app_id": app_id, "slug": "web", "open_mode": mode}], [])
        return [item for item in ("nameless", "named") if journal.session(item, "web")]
    # The first word of the server about an app: only a session with a name surely came from a ticket for a private app.
    assert left_after("", "private") == ["named"] and left_after("", "closed") == [] and left_after("", "public") == ["nameless", "named"]
    assert left_after("public", "private") == [] and left_after("private", "private") == ["nameless", "named"]
    person[0] = None  # An older server does not say for whom. Its private apps must still open.
    assert "Set-Cookie" in visit(gate, link) and journal.visitors() == ["user:7"]
    journal.close()


def answer_through(gate, *, wait: float = 10) -> tuple[bytes, float]:
    """All that a signed-in browser gets, and how long it took."""
    import socket
    browser, server = socket.socketpair()
    assert gate._come("127.0.0.1")
    began = time.monotonic()
    threading.Thread(target=gate._serve, args=(server, "127.0.0.1"), daemon=True).start()
    browser.settimeout(wait)
    browser.sendall(f"GET / HTTP/1.1\r\nHost: web.localhost\r\nCookie: {gateway.COOKIE}=token\r\n\r\n".encode())
    got = b""
    with contextlib.suppress(ConnectionError):
        while data := browser.recv(65_536):
            got += data
    browser.close()
    return got, time.monotonic() - began


@pytest.mark.parametrize("first, again, pause, notes", [
    (b"+", b"HTTP/1.1 103 Early Hints\r\n\r\n", 0.01, 0), (b"+", b"HTTP/1.1 100 Continue\r\n\r\n", 0.01, 10), (b"+" + b"HTTP/1.1 100 Continue\r\n\r\n" * 11 + b"HTTP/1.1 200 OK\r\n\r\n", b"", 0.01, 10),
    (b"+", b"HTTP/1.1 103 Early Hints\r\n\r\n", 0.3, 0), (b"+HTTP/1.1 100 Continue\r\n\r\n", b"H", 0.05, 1), (b"+HTTP/1.1 200 OK\r\nX: ", b"a", 0.05, 0)])
def test_an_app_cannot_send_notes_for_ever(tmp_path, rude, monkeypatch, first, again, pause, notes):
    journal = Journal(tmp_path)
    app_here(journal, "web")
    journal.add_session("token", "web", time.time() + 60, "user:7")
    place = rude(first, again, pause)
    monkeypatch.setattr(gateway, "connect", door.connect)
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: (place, ""), lambda slug, ticket: (False, 0, ""))
    gate.answer_seconds = 1
    got, took = answer_through(gate)
    assert got.count(b"100 Continue") == notes and b"HTTP/1.1 502 " in got and b"200 OK" not in got and took < 5
    until = time.monotonic() + 5
    while (limits_alive() or gate.live) and time.monotonic() < until:
        time.sleep(0.01)
    assert not limits_alive() and not gate.live
    journal.close()


def test_ten_notes_and_a_long_body_are_fine(tmp_path, rude, monkeypatch):
    """The limit is only for the beginning of an answer. What comes then, such as a stream, may take longer."""
    journal = Journal(tmp_path)
    app_here(journal, "web")
    journal.add_session("token", "web", time.time() + 60, "user:7")
    place = rude(b"+" + b"HTTP/1.1 100 Continue\r\n\r\n" * 10 + b"HTTP/1.1 200 OK\r\n\r\n", b"x", 0.05)
    monkeypatch.setattr(gateway, "connect", door.connect)
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: (place, ""), lambda slug, ticket: (False, 0, ""))
    gate.answer_seconds = 0.3
    threading.Timer(1.5, lambda: (journal.drop_sessions("web"), gate.look_again())).start()
    got, took = answer_through(gate)
    assert b"HTTP/1.1 200 OK" in got and got.count(b"x") > 10 and took > 1
    journal.close()


@pytest.mark.parametrize("answer, status", [
    (b"HTTP/1.1 200 OK\r\nSet-Cookie: a=1; Domain=localhost\r\nSet-Cookie: NAME=stolen\r\n\r\nhello", b"200"),
    (b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nSet-Cookie: NAME=stolen\r\n\r\nHTTP/1.1 200 OK\r\nSet-Cookie: NAME=stolen\r\nSet-Cookie: a=1; Domain=localhost\r\n\r\nhello", b"200"),
    (b"HTTP/1.1 200 OK\nSet-Cookie: NAME=stolen\n\nhello\r\n\r\n", b"502"), (b"HTTP/1.1 200 OK\r\nX: a\rSet-Cookie: NAME=stolen\r\n\r\nhello", b"502")])
def test_no_answer_of_an_app_brings_a_foreign_cookie(tmp_path, rude, monkeypatch, answer, status):
    """Also not behind a note such as "100 Continue", or with line ends that only the browser would see."""
    import socket
    journal = Journal(tmp_path)
    app_here(journal, "web")
    journal.add_session("token", "web", time.time() + 60)
    place = rude(b"+" + answer.replace(b"NAME", gateway.COOKIE.encode()))
    monkeypatch.setattr(gateway, "connect", door.connect)
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: (place, ""), lambda slug, ticket: (False, 0, ""))
    browser, server = socket.socketpair()
    assert gate._come("127.0.0.1")
    threading.Thread(target=gate._serve, args=(server, "127.0.0.1"), daemon=True).start()
    browser.settimeout(5)
    browser.sendall(f"GET / HTTP/1.1\r\nHost: web.localhost\r\nCookie: {gateway.COOKIE}=token\r\n\r\n".encode())
    got = b""
    while b"hello" not in got and b"</html>" not in got:
        got += browser.recv(65_536)
    last = got.removeprefix(b"HTTP/1.1 100 Continue\r\n\r\n")
    assert last.startswith(b"HTTP/1.1 " + status) and b"stolen" not in got and b"Domain" not in got
    assert (b"Set-Cookie: a=1" in got) == (status == b"200")
    browser.close()
    journal.close()


def test_an_open_connection_ends_with_its_sign_in(tmp_path, rude, monkeypatch):
    import socket
    journal = Journal(tmp_path)
    app_here(journal, "web")
    journal.add_session("token", "web", time.time() + 60, "user:7")
    place = rude(b"+HTTP/1.1 200 OK\r\n\r\n", b"x")
    monkeypatch.setattr(gateway, "connect", door.connect)
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: (place, ""), lambda slug, ticket: (False, 0, ""))
    browser, server = socket.socketpair()
    assert gate._come("127.0.0.1")
    thread = threading.Thread(target=gate._serve, args=(server, "127.0.0.1"), daemon=True)
    thread.start()
    browser.settimeout(5)
    browser.sendall(f"GET / HTTP/1.1\r\nHost: web.localhost\r\nCookie: {gateway.COOKIE}=token\r\n\r\n".encode())
    assert browser.recv(100).startswith(b"HTTP/1.1 200")
    gate.look_again()
    assert browser.recv(100)
    journal.drop_visitor("user:7")
    gate.look_again()
    with contextlib.suppress(OSError):
        while browser.recv(65_536):
            pass
    thread.join(10)
    assert not thread.is_alive() and not gate.live
    browser.close()
    journal.close()


def test_sessions_of_an_older_version_stay(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "helper.sqlite3")
    db.execute("CREATE TABLE sessions(token_sha256 TEXT PRIMARY KEY, slug TEXT NOT NULL, until REAL NOT NULL)")
    db.execute("INSERT INTO sessions VALUES(?,?,?)", (hashlib.sha256(b"old").hexdigest(), "web", time.time() + 60))
    db.commit()
    db.close()
    for _ in range(2):
        journal = Journal(tmp_path)
        assert journal.session("old", "web") and journal.visitors() == []
        journal.close()


def test_a_slow_visitor_is_sent_away(tmp_path):
    import socket
    journal = Journal(tmp_path)
    gate = gateway.Gateway(config.Settings(), journal, lambda slug: ("", ""), lambda slug, ticket: (False, 0, ""))
    gate.head_seconds = 0.6
    browser, server = socket.socketpair()
    assert gate._come("192.0.2.1")
    thread = threading.Thread(target=gate._serve, args=(server, "192.0.2.1"), daemon=True)
    began = time.monotonic()
    thread.start()
    with contextlib.suppress(OSError):
        while thread.is_alive() and time.monotonic() - began < 10:
            browser.sendall(b"X")
            time.sleep(0.02)
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - began < 5 and not gate.addresses
    browser.close()
    journal.close()


def test_one_address_cannot_take_every_place(tmp_path):
    journal = Journal(tmp_path)
    gate = gateway.Gateway(config.Settings(open_per_address=2), journal, lambda slug: ("", ""), lambda slug, ticket: (False, 0, ""))
    assert [gate._come("2001:db8::1"), gate._come("2001:db8::2"), gate._come("2001:db8::3"), gate._come("2001:db8:0:1::1"), gate._come("::ffff:192.0.2.1"), gate._come("192.0.2.1"), gate._come("192.0.2.1")] \
        == [True, True, False, True, True, True, False]
    gate._leave("2001:db8::2")
    assert gate._come("2001:db8::3")
    assert all(gate._come(address) for address in ["127.0.0.1", "::1", "::ffff:127.0.0.1"] * 5)  # A web server in front stands for everybody.
    for address in ["2001:db8::1", "2001:db8::3", "2001:db8:0:1::1", "192.0.2.1", "192.0.2.1", *["127.0.0.1"] * 15]:
        gate._leave(address)
    assert not gate.addresses
    gate.settings = config.Settings(open_per_address=0)
    assert all(gate._come("192.0.2.1") for _ in range(50))
    journal.close()


# --- the plan

@pytest.mark.parametrize("path, good", [("/data", True), ("/data/", True), ("/var/lib/app", True), ("/./data", True), ("/etc", False), ("/./etc", False), ("//etc", False), ("//data", False), ("/data/../etc", False),
                                        ("/.", False), ("/.//usr/x", False), ("data", False)])
def test_the_data_folder_is_its_own(path, good):
    if good:
        assert web_plan(data_path=path).data_path == path
    else:
        with pytest.raises(ValueError):
            web_plan(data_path=path)


# --- the folder of the helper

def test_the_helper_works_only_in_its_own_folder(tmp_path, monkeypatch, capsys):
    from apphelper.main import main, remove_own_files
    own_folder = config.own_folder
    for name in ("new", "empty", "begun", "own"):
        if name != "new":
            (tmp_path / name).mkdir()
    (tmp_path / "begun" / "helper.lock").touch()  # Ended before its journal was made.
    (tmp_path / "own" / "helper.sqlite3").touch()
    (tmp_path / "own" / "photo.png").touch()
    for name in ("new", "empty", "begun", "own"):
        own_folder(tmp_path / name)
    mine = tmp_path / "mine"
    for name in ("builds", "jobs"):
        (mine / name).mkdir(parents=True)
        (mine / name / "work.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(config.SettingError, match="holds other files"):
        own_folder(mine)
    remove_own_files(mine)
    monkeypatch.setenv("LYNEWRIGHT_APP_HELPER_DATA_DIR", str(mine))
    monkeypatch.setenv("LYNEWRIGHT_APP_HELPER_PODMAN", "no-such-podman")
    assert main(["remove", "--with-data"]) == 0 and "nothing was removed" in capsys.readouterr().out
    monkeypatch.setenv("LYNEWRIGHT_APP_HELPER_DATA_DIR", str(mine))
    assert main(["check"]) == 2 and "folder of its own" in capsys.readouterr().err
    assert sorted(item.name for item in mine.iterdir()) == ["builds", "jobs"] and (mine / "jobs" / "work.txt").read_text(encoding="utf-8") == "mine"


def test_the_mark_goes_only_when_the_rest_is_gone(tmp_path, monkeypatch):
    """The user can run the removal again, and until then the folder still belongs to the helper."""
    from apphelper import main as program
    root = tmp_path / "apps"
    (root / "builds" / "x").mkdir(parents=True)
    (root / "jobs").mkdir()
    (root / config.MARK).touch()
    (root / "helper.lock").touch()
    real = program.shutil.rmtree
    monkeypatch.setattr(program.shutil, "rmtree", lambda path, **more: None if path.name == "builds" else real(path, **more))  # Files with other user numbers.
    assert program.remove_own_files(root) is False
    assert {item.name for item in root.iterdir()} == {"builds", config.MARK, "helper.lock"}
    config.own_folder(root)
    monkeypatch.setattr(program.shutil, "rmtree", real)
    assert program.remove_own_files(root) is True and not root.exists()


def test_removal_takes_only_the_files_of_the_helper(tmp_path: Path) -> None:
    from apphelper.main import OWN_FILES, OWN_FOLDERS, remove_own_files
    OWN_FILES = (*OWN_FILES, config.MARK)

    def fill() -> None:
        for name in OWN_FOLDERS:
            (tmp_path / "apps" / name / "deep").mkdir(parents=True)
        for name in OWN_FILES:
            (tmp_path / "apps" / name).write_text("x", encoding="utf-8")

    fill()
    (tmp_path / "apps" / "my-photo.png").write_text("mine", encoding="utf-8")
    remove_own_files(tmp_path / "apps")
    assert [item.name for item in (tmp_path / "apps").iterdir()] == ["my-photo.png"]
    (tmp_path / "apps" / "my-photo.png").unlink()
    fill()
    remove_own_files(tmp_path / "apps")
    assert not (tmp_path / "apps").exists()
