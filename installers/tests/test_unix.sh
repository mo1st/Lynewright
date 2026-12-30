#!/bin/bash
# Tests of the macOS file and of the Linux part inside the Windows file. Everything outside is replaced; nothing is installed.
#   bash installers/tests/test_unix.sh
# shellcheck disable=SC2016
set -u
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
passed=0 failed=0
check() { # text, then a command that must succeed
    local text=$1; shift
    if "$@"; then passed=$((passed + 1)); else failed=$((failed + 1)); printf 'FAILED: %s\n' "$text"; fi
}
has() { printf '%s' "$out" | grep -qF -- "$1"; }
lacks() { ! has "$1"; }

# ---- checksums and syntax
check 'the checksums are the right ones' sh -c "cd '$here' && sha256sum --check --quiet SHA256SUMS"
mac=$here/macos/Install-Lynewright.command
steps=$work/steps.sh
tr -d '\r' < "$here/windows/Install-Lynewright.cmd" | sed "1,/^\\\$LinuxSteps = @'\$/d; /^'@\$/,\$d" > "$steps"
check 'the Linux part is found in the Windows file' grep -q '^connect_apps() {' "$steps"
check 'the Linux part has no mistake in its grammar' bash -n "$steps"
check 'the macOS file has no mistake in its grammar' bash -n "$mac"
if command -v shellcheck >/dev/null; then
    check 'shellcheck accepts the Linux part' shellcheck -s bash "$steps"
    check 'shellcheck accepts the macOS file' shellcheck "$mac"
fi

# ---- the Linux part, without its last lines that start a step
sed '/^case "\$action" in$/,$d' "$steps" > "$work/parts.sh"
part() { bash -c 'words=$1; shift; . "$0" none "$@"; set +e; who=$(id -un); folder='"$work"'/ly; $words' "$work/parts.sh" "$@"; }
out=$(printf '%s\n' 'Generated admin password: abc123' 'podman create -e LYNEWRIGHT_BOOTSTRAP_PASSWORD=abc123 -e LYNEWRIGHT_SECRET_KEY=abc123 -e LYNEWRIGHT_PORT=8080 x' | part hide_secrets)
check 'secret values are hidden' lacks abc123
check 'other values are not' has LYNEWRIGHT_PORT=8080
mkdir -p "$work/ly" "$work/bin"
printf '%s\n' "LYNEWRIGHT_BOOTSTRAP_EMAIL='o\\'neil@example.com'" 'LYNEWRIGHT_BOOTSTRAP_PASSWORD=a=b' > "$work/ly/.env"
out=$(part 'setting LYNEWRIGHT_BOOTSTRAP_EMAIL'); check 'quotes in .env are read' [ "$out" = "o'neil@example.com" ]
out=$(part 'setting LYNEWRIGHT_BOOTSTRAP_PASSWORD'); check 'an equals sign in .env is read' [ "$out" = 'a=b' ]
printf '#!/bin/sh\necho "LISTEN 0 1 127.0.0.1:8080 0.0.0.0:*"; echo "LISTEN 0 1 [::1]:8082 [::]:*"\n' > "$work/bin/ss"; chmod +x "$work/bin/ss"
out=$(PATH=$work/bin:$PATH part free_port port=8080 busy=8081,8083); check 'a port is free on both sides' [ "$out" = PORT=8084 ]
out=$(bash "$steps" nonsense 2>&1); check 'an unknown step is refused' has 'PROBLEM: Unknown step'
out=$(bash "$steps" system 'bad=1' 2>&1); check 'an unknown value is refused' has 'PROBLEM: Unknown value: bad'

# The program that asks for the one-time code, against a small server that writes down what it is asked.
if command -v python3 >/dev/null; then
    sed -n "/^    LYNEWRIGHT_EMAIL=/,/^PY\$/p" "$steps" | sed "1,/<<'PY'\$/d; /^PY\$/d" > "$work/ask.py"
    cat > "$work/server.py" <<'PY'
import http.server, json, sys
class Answer(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        print(self.path, body, file=open(sys.argv[1], "a"), flush=True)
        self.do_GET()
    def do_GET(self):
        text = json.dumps({"token": "t", "tenants": [], "code": "one-time"}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(text))); self.end_headers(); self.wfile.write(text)
    def log_message(self, *_): pass
server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
print(server.server_port, file=open(sys.argv[1] + ".port", "w"), flush=True)
server.serve_forever()
PY
    python3 "$work/server.py" "$work/asked" & server=$!
    for _ in $(seq 50); do [ -s "$work/asked.port" ] && break; sleep 0.1; done
    out=$(LYNEWRIGHT_EMAIL=a@example.com LYNEWRIGHT_PASSWORD=b python3 "$work/ask.py" code "http://127.0.0.1:$(cat "$work/asked.port")" 2>&1)
    kill "$server"; wait "$server" 2>/dev/null
    check 'the one-time code arrives' [ "$out" = one-time ]
    check 'this computer is connected for all projects' grep -q '^/api/apps/helpers .*"all_projects": true' "$work/asked"
fi

# ---- the version that belongs to the files
copy=$work/copy; mkdir -p "$copy"; cp -R "$here/." "$copy/"
version_of() { tr -d '\r' < "$1" | sed -n "s/^\\\$\{0,1\}[Rr]eleased *= *'\(.*\)'\$/\1/p"; }
check 'both files belong to the same version' [ "$(version_of "$copy/windows/Install-Lynewright.cmd")" = "$(version_of "$copy/macos/Install-Lynewright.command")" ]
check 'a version can be set' sh "$copy/set-version.sh" v9.0.0
check 'it is in the Windows file' [ "$(version_of "$copy/windows/Install-Lynewright.cmd")" = v9.0.0 ]
check 'it is in the macOS file' [ "$(version_of "$copy/macos/Install-Lynewright.command")" = v9.0.0 ]
check 'the checksums follow' sh -c "cd '$copy' && sha256sum --check --quiet SHA256SUMS"
check 'the Windows file keeps its line endings' [ "$(grep -c '' "$copy/windows/Install-Lynewright.cmd")" = "$(grep -c "$(printf '\r')\$" "$copy/windows/Install-Lynewright.cmd")" ]
check 'something else than a version is refused' sh -c "! sh '$copy/set-version.sh' \"v1'; x\" 2>/dev/null"
was=$(version_of "$here/macos/Install-Lynewright.command"); sh "$copy/set-version.sh" "$was"
check 'and back, byte for byte' cmp -s "$here/windows/Install-Lynewright.cmd" "$copy/windows/Install-Lynewright.cmd"
sh "$copy/set-version.sh" ''; cp "$copy/macos/Install-Lynewright.command" "$work/main.command"      # as on the branch main
sh "$copy/set-version.sh" v9.0.0

# ---- the macOS file, on a pretended Mac
fake() { printf '#!/bin/sh\n%s\n' "$2" > "$work/mac/$1"; chmod +x "$work/mac/$1"; }
fresh() {
    rm -rf "${work:?}/mac" "${work:?}/home"; mkdir -p "$work/mac" "$work/home"; : > "$work/log"
    fake uname 'echo Darwin'; fake id 'echo 501'; fake xcode-select 'exit 0'; fake lsof 'exit 1'; fake sleep 'exit 0'
    fake docker 'exit 0'; fake open "echo \"open \$*\" >> '$work/log'"
}
printf '%s\n' '#!/bin/sh' 'mkdir -p "$HOME/lynewright"' 'echo "LYNEWRIGHT_PORT=$LYNEWRIGHT_PORT" > "$HOME/lynewright/.env"' 'echo "email $LYNEWRIGHT_ADMIN_EMAIL"' 'echo "ref $LYNEWRIGHT_REF"' > "$work/install.sh"
run_mac() { # answers, then options
    local answers=$1; shift
    out=$(printf '%b' "$answers" | env HOME="$work/home" PATH="$work/mac:$PATH" LYNEWRIGHT_INSTALL_PATIENCE=2 LYNEWRIGHT_INSTALL_SCRIPT="file://$work/install.sh" LYNEWRIGHT_REF="${wanted:-}" bash "${file:-$mac}" "$@" 2>&1); code=$?
}
fresh; run_mac '' --plan
check 'the plan ends well' [ "$code" -eq 0 ]
check 'the plan says that nothing was changed' has 'Nothing was changed'
check 'the plan opens nothing and makes nothing' sh -c "[ ! -s '$work/log' ] && [ ! -e '$work/home/lynewright' ]"
check 'it says plainly that apps need Linux' has 'does not run on a Mac itself'
fresh; fake lsof 'case "$*" in *:8080*) exit 0 ;; esac; exit 1'; run_mac 'me@example.com\nyes\n'
check 'it installs' [ "$code" -eq 0 ]
check 'the email arrives' has 'email me@example.com'
check 'a used port is left alone and the browser opens' grep -q 'open http://localhost:8081' "$work/log"
fresh; file=$copy/macos/Install-Lynewright.command
run_mac '\nyes\n'; check 'a released file installs its own version' has 'ref v9.0.0'
fake curl 'case "$*" in *releases/latest*) echo https://github.com/mo1st/Lynewright/releases/tag/v9.1.0 ;; *) exec /usr/bin/curl "$@" ;; esac'
run_mac 'yes\n'; check 'later it brings the newest release' has 'ref v9.1.0'
wanted=main; run_mac 'yes\n'; check 'or what the person wishes' has 'ref main'; wanted=
fake curl 'case "$*" in *releases/latest*) echo https://github.com/mo1st/Lynewright/releases ;; *) exec /usr/bin/curl "$@" ;; esac'
run_mac 'yes\n'; check 'without an answer it changes nothing' has 'The newest version of Lynewright could not be found'
file=
fresh; file=$work/main.command; run_mac '\nyes\n'; check 'a file from main installs main' has 'ref main'
file=
fresh; run_mac '\nno\n'
check 'no means no' sh -c "[ $code -eq 1 ] && [ ! -e '$work/home/lynewright' ]"
fresh; fake docker '[ "$1" = compose ]'; run_mac ''
check 'Docker that does not start is explained' has 'Open Docker Desktop'
fresh; fake docker 'exit 127'; fake podman 'exit 127'; run_mac ''
check 'Podman that is not ready is explained' has 'Open Podman Desktop'
fresh; fake xcode-select 'exit 1'; fake git 'exit 0'; rm "$work/mac/git"; ln -s /usr/bin/git "$work/mac/none"; run_mac 'no\n'
if [ "$(command -v git)" = /usr/bin/git ]; then check 'missing Git is explained' has 'Git is missing'; fi
fresh; fake uname 'echo Linux'; run_mac ''; check 'on Linux it stops' has 'This file is for a Mac'

printf '%s passed, %s failed\n' "$passed" "$failed"
[ "$failed" -eq 0 ]
