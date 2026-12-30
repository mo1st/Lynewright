# SPDX-License-Identifier: AGPL-3.0-or-later
"""The gate of one app or one build: the only way out, and the only way in.

Out: an HTTP proxy that lets through only the listed host names. The name is looked up here, every
address is checked, and the connection goes to exactly the checked address.
In: a Unix socket in a private folder of the helper. Each connection is passed to the port of the app.
The first byte of the reply says whether the app accepted (``+``) or not (``-``). So no app needs an
open port on the computer.

It runs in its own container with Python only; the settings are one JSON text in LYNEWRIGHT_GATE.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import sys
from urllib.parse import urlsplit

MAX_HEAD = 65_536
CHUNK = 65_536
METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
HOP_HEADERS = {"proxy-authorization", "proxy-connection", "connection", "keep-alive", "host", "te", "upgrade"}


class Refused(Exception):
    """The rules do not allow this connection."""


def host_allowed(host: str, allowed: list[str]) -> bool:
    """``*.example.com`` fits every name below example.com, but not example.com itself."""
    return any(host == rule or (rule.startswith("*.") and host.endswith(rule[1:]) and len(host) > len(rule) - 1)
               for rule in allowed)


def public_address(text: str, blocked=()) -> bool:
    address = ipaddress.ip_address(text.split("%", 1)[0])
    if isinstance(address, ipaddress.IPv6Address):
        if (address.ipv4_mapped or address.sixtofour or address.teredo
                or address in ipaddress.ip_network("64:ff9b::/96") or address in ipaddress.ip_network("64:ff9b:1::/48")):
            return False
    if (not address.is_global or address.is_multicast or address.is_reserved or address.is_unspecified
            or address.is_loopback or address.is_link_local or address.is_private):
        return False
    return not any(address.version == network.version and address in network for network in blocked)


def split_target(method: str, target: str) -> tuple[str, int, str]:
    """Host, port and the path for the other side."""
    parts = urlsplit("//" + target if method == "CONNECT" else target)
    if parts.username is not None or parts.password is not None or parts.fragment or not parts.hostname:
        raise Refused("This address is not allowed.")
    if method == "CONNECT":
        if parts.path or parts.query or parts.port is None:
            raise Refused("This address is not allowed.")
        return parts.hostname.lower().rstrip("."), parts.port, ""
    if parts.scheme != "http":
        raise Refused("Only http and https are possible.")
    return (parts.hostname.lower().rstrip("."), parts.port or 80,
            (parts.path or "/") + ("?" + parts.query if parts.query else ""))


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, idle: float) -> None:
    try:
        while data := await asyncio.wait_for(reader.read(CHUNK), idle):
            writer.write(data)
            await writer.drain()
    except (OSError, asyncio.TimeoutError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except (OSError, RuntimeError):
            pass


async def join(left, right, idle: float) -> None:
    try:
        await asyncio.gather(pipe(left[0], right[1], idle), pipe(right[0], left[1], idle))
    finally:
        left[1].close()
        right[1].close()


class Gate:
    def __init__(self, settings: dict, *, resolver=None, connector=asyncio.open_connection):
        self.allowed = [str(host).lower() for host in settings.get("hosts", [])]
        self.ports = {int(port) for port in settings.get("ports", [80, 443])}
        self.blocked = [ipaddress.ip_network(value) for value in settings.get("blocked", [])]
        self.listen = settings.get("listen", "")
        self.port = int(settings.get("port", 3128))
        self.target = settings.get("target") or []
        self.socket = settings.get("socket", "")
        self.idle = float(settings.get("idle_seconds", 3600))
        self.connect_seconds = float(settings.get("connect_seconds", 15))
        self.slots = asyncio.Semaphore(int(settings.get("max_connections", 256)))
        self.resolver, self.connector = resolver, connector
        self.said: set[str] = set()

    def say(self, **record) -> None:
        """One line for each refused host, so the helper can tell the person what is missing."""
        line = json.dumps(record, sort_keys=True)
        if line not in self.said and len(self.said) < 500:
            self.said.add(line)
            print(line, flush=True)

    async def addresses(self, host: str, port: int) -> list[str]:
        resolver = self.resolver or asyncio.get_running_loop().getaddrinfo
        try:
            found = await asyncio.wait_for(resolver(host, port, type=socket.SOCK_STREAM), self.connect_seconds)
        except (OSError, UnicodeError, asyncio.TimeoutError) as exc:
            raise ConnectionError("The name of the host was not found.") from exc
        values = list(dict.fromkeys(str(item[4][0]) for item in sorted(found, key=lambda item: item[0] != socket.AF_INET)))
        if not values or len(values) > 64:
            raise ConnectionError("The name of the host was not found.")
        if not all(public_address(value, self.blocked) for value in values):
            raise Refused("The host has a private address.")
        return values

    async def reach(self, host: str, port: int):
        if not host_allowed(host, self.allowed):
            raise Refused("The host is not on the list.")
        if port not in self.ports:
            raise Refused(f"Port {port} is not allowed.")
        for address in (await self.addresses(host, port))[:4]:
            try:
                return await asyncio.wait_for(self.connector(address, port), self.connect_seconds)
            except (OSError, asyncio.TimeoutError):
                continue
        raise ConnectionError("The host did not answer.")

    async def out(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host = ""
        async with self.slots:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
                lines = head.decode("latin-1").split("\r\n")
                method, target, version = lines[0].split(" ")
                if version not in {"HTTP/1.0", "HTTP/1.1"} or (method != "CONNECT" and method not in METHODS):
                    raise Refused("This kind of request is not possible.")
                host, port, path = split_target(method, target)
                upstream = await self.reach(host, port)
                if method == "CONNECT":
                    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                else:
                    kept = [line for line in lines[1:] if line and line.split(":", 1)[0].strip().lower() not in HOP_HEADERS]
                    if any("\n" in line or "\r" in line or ":" not in line or line[0] in " \t" for line in kept):
                        upstream[1].close()
                        raise Refused("The request has a wrong header.")
                    named = host if port == 80 else f"{host}:{port}"
                    text = "\r\n".join([f"{method} {path} HTTP/1.1", f"Host: {named}", *kept, "Connection: close", "", ""])
                    upstream[1].write(text.encode("latin-1"))
                await join((reader, writer), upstream, self.idle)
                return
            except Refused as exc:
                self.say(refused=host[:253], reason=str(exc))
                await self.refuse(writer, "403 Refused", f"Lynewright refused {host[:253] or 'the request'}: {exc}")
            except ConnectionError as exc:
                self.say(unreachable=host[:253], reason=str(exc))
                await self.refuse(writer, "502 Not reachable", f"Lynewright could not reach {host[:253]}: {exc}")
            except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                await self.refuse(writer, "400 Bad request", "Lynewright did not understand the request.")

    @staticmethod
    async def refuse(writer: asyncio.StreamWriter, status: str, text: str) -> None:
        body = (text + "\n").encode("utf-8", "replace")
        try:
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nX-Lynewright-Gate: refused\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        except OSError:
            pass
        writer.close()

    async def inward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            app = await asyncio.wait_for(asyncio.open_connection(*self.target), self.connect_seconds)
        except (OSError, asyncio.TimeoutError):
            try:
                writer.write(b"-")
                await writer.drain()
            except OSError:
                pass
            writer.close()
            return
        writer.write(b"+")
        await join((reader, writer), app, self.idle)

    async def serve(self) -> None:
        servers = []
        if self.listen:
            servers.append(await asyncio.start_server(self.out, self.listen, self.port, limit=MAX_HEAD))
        if self.socket:
            try:
                os.unlink(self.socket)
            except FileNotFoundError:
                pass
            servers.append(await asyncio.start_unix_server(self.inward, self.socket, limit=MAX_HEAD))
            os.chmod(self.socket, 0o666)  # Only the owner of the helper can enter the folder around it.
        print(json.dumps({"ready": True}), flush=True)
        await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    try:
        asyncio.run(Gate(json.loads(os.environ["LYNEWRIGHT_GATE"])).serve())
    except KeyboardInterrupt:
        sys.exit(0)
