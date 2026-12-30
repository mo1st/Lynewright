# SPDX-License-Identifier: AGPL-3.0-or-later
"""Small programs for the end-to-end test."""
from __future__ import annotations

from execution_contracts.apps import AppCommand, AppPlan

PYTHON = "docker.io/library/python:3.12-slim"
NODE = "docker.io/library/node:22-bookworm-slim"
LIMITS = {"memory_mb": 128, "pids": 64, "temporary_mb": 16, "data_mb": 64, "build_memory_mb": 512, "build_disk_mb": 512, "build_minutes": 5}

# It does what a curious or broken program could try, and says what happened.
WEB = r'''
import base64, hashlib, http.server, json, os, socket, sys, time, urllib.parse, urllib.request
VERSION = "one"
print("starting with", os.environ.get("APP_TOKEN", "no token"), flush=True)
def reach(host, port):
    try:
        with socket.create_connection((host, int(port)), 2): return "open"
    except OSError as exc: return "closed: " + str(exc)
class App(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def answer(self, value, status=200, kind="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.answer({"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path); query = dict(urllib.parse.parse_qsl(parts.query)); path = parts.path
        if self.headers.get("Upgrade") == "websocket":
            key = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.wfile.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {key}\r\n\r\n".encode()); self.wfile.flush()
            while data := self.connection.recv(100): self.connection.sendall(b"echo " + data)
            self.close_connection = True; return
        if path == "/": self.answer({"hello": VERSION, "user": os.getuid(), "cwd": os.getcwd(), "files": sorted(os.listdir(".")), "cookie": self.headers.get("Cookie", ""), "host": self.headers["Host"]})
        elif path == "/reach": self.answer(reach(query["host"], query["port"]))
        elif path == "/get":
            try:
                with urllib.request.urlopen(query["url"], timeout=20) as answer: self.answer({"status": answer.status, "bytes": len(answer.read(100000))})
            except Exception as exc: self.answer({"error": str(exc)})
        elif path == "/built": self.answer({"network_in_build": open(".out/network.txt").read(), "package": os.path.isdir("packages")})
        elif path == "/write":
            result = {}
            for place in ("/app/x", "/etc/x", "/tmp/x", query.get("data", "/data") + "/x"):
                try: open(place, "w").write("x"); result[place] = True
                except OSError: result[place] = False
            self.answer(result)
        elif path == "/shared":
            import multiprocessing
            lock = multiprocessing.Lock()
            now = lambda: int(open("/sys/fs/cgroup/memory.current").read()) // 1048576
            before = now(); full = False
            try:
                with open("/dev/shm/x", "wb") as file:
                    for _ in range(80): file.write(b"x" * 1048576)
            except OSError: full = True
            size = os.path.getsize("/dev/shm/x") // 1048576; grown = now() - before; os.remove("/dev/shm/x")
            self.answer({"lock": lock.acquire(), "full": full, "size": size, "grown": grown})
        elif path == "/data": open("/data/count", "a").write("x"); self.answer(len(open("/data/count").read()))
        elif path == "/fill": open("/data/big", "wb").write(b"x" * int(query["mb"]) * 1048576); self.answer("written")
        elif path == "/hog": x = bytearray(400 * 1048576); x[::4096] = b"1" * len(x[::4096]); self.answer("lived")
        elif path == "/crash": print("crash with", os.environ.get("APP_TOKEN"), flush=True); os._exit(3)
        elif path == "/slow": time.sleep(float(query["seconds"])); self.answer("slept")
        elif path == "/large": self.answer(b"y" * int(query["bytes"]), kind="application/octet-stream")
        elif path == "/stream":
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Set-Cookie", "own=1; Domain=localhost; Path=/"); self.send_header("Connection", "close"); self.end_headers()
            for number in range(3): self.wfile.write(f"data: {number}\n\n".encode()); self.wfile.flush(); time.sleep(0.5)
            self.close_connection = True
        else: self.answer("not here", 404)
    def log_message(self, *words): print(*words, flush=True)
class Server(http.server.ThreadingHTTPServer): daemon_threads = True
Server(("0.0.0.0", int(os.environ["PORT"])), App).serve_forever()
'''

# A build step that tries to get out and writes down what happened.
TRY_NETWORK = r'''
import multiprocessing, pathlib, socket
out = pathlib.Path("/work/out"); multiprocessing.Lock(); out.mkdir(exist_ok=True)
found = []
for host, port in (("1.1.1.1", 443), ("10.0.2.2", 22), ("169.254.169.254", 80)):
    try: socket.create_connection((host, port), 2).close(); found.append(f"open {host}")
    except OSError: pass
try: socket.getaddrinfo("pypi.org", 443); found.append("names")
except OSError: pass
(out / "network.txt").write_text(", ".join(found) or "closed")
print("The network in the build is", ", ".join(found) or "closed")
'''

NODE_WEB = r'''
const http = require("node:http");
http.createServer((request, answer) => {
  answer.setHeader("content-type", "application/json");
  answer.end(JSON.stringify({ hello: require("./dist/word.json").word, node: process.version, path: request.url }));
}).listen(process.env.PORT, "0.0.0.0");
'''

SHOUT = r'''
import argparse, multiprocessing, os, pathlib, sys, time
parser = argparse.ArgumentParser(prog="shout", description="Writes a text in capitals.")
parser.add_argument("file", help="text file to read")
parser.add_argument("-o", "--output", help="file to write")
parser.add_argument("--times", type=int, default=1, help="how often")
parser.add_argument("--wait", type=float, default=0, help="seconds to wait")
options = parser.parse_args(); multiprocessing.Lock()
print("working with", os.environ.get("APP_TOKEN", "nothing")); time.sleep(options.wait)
text = pathlib.Path(options.file).read_text().upper() * options.times
pathlib.Path(options.output).write_text(text) if options.output else print(text)
'''


def step(*argv: str, **more) -> dict:
    return {"argv": list(argv), **more}


def web_plan(**changes) -> AppPlan:
    values = {
        "language": "python", "recipe_sha256": "0" * 64, "build_image": PYTHON, "run_image": PYTHON, "argv": ["python", "main.py"], "port": 8080,
        "health": {"path": "/", "every_seconds": 5, "start_seconds": 20, "failures": 2}, "limits": LIMITS,
        "restart": {"first_pause_seconds": 2, "longest_pause_seconds": 8},
    }
    return AppPlan.model_validate({**values, **changes})


def node_plan() -> AppPlan:
    return web_plan(language="node", build_image=NODE, run_image=NODE, argv=["node", "server.js"], health={"path": "", "every_seconds": 5, "start_seconds": 20},
                    build=[step("node", "-e", "fs.mkdirSync('dist',{recursive:true});fs.writeFileSync('dist/word.json','{\"word\":\"from node\"}')")])


def command_plan(**changes) -> AppPlan:
    return web_plan(kind="command", speaks="none", argv=["python", "shout.py"], **changes)


SHOUT_COMMAND = AppCommand.model_validate({
    "id": "shout", "description": "Writes a text in capitals.", "argv": ["{file}", "--times", "{times}", "--wait", "{wait}", "--output", "{output}"],
    "params": {"times": {"type": "integer", "min": 1, "max": 5, "default": 1}, "wait": {"type": "number", "min": 0, "max": 60, "default": 0}},
    "inputs": {"file": {"extensions": [".txt"], "max_bytes": 100_000}}, "outputs": {"glob": "*.txt", "name": "result.txt"},
    "limits": {"timeout_seconds": 20, "max_output_bytes": 200_000, "max_concurrent_jobs": 2}})
