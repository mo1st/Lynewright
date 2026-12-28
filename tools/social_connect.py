"""Operator-run loopback OAuth connector for direct social publishing."""
from __future__ import annotations

import argparse
import hmac
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit
from typing import Any

class _OAuthCallback(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        expected = str(self.server.oauth_state)  # type: ignore[attr-defined]
        supplied = str((query.get("state") or [""])[0])
        if not hmac.compare_digest(expected, supplied):
            self.server.oauth_result = {"error": "state_mismatch"}  # type: ignore[attr-defined]
            status, message = 400, "Authorization failed. You may close this window."
        else:
            self.server.oauth_result = {  # type: ignore[attr-defined]
                "code": str((query.get("code") or [""])[0]),
                "error": str((query.get("error") or [""])[0]),
            }
            status = 200 if self.server.oauth_result["code"] else 400  # type: ignore[attr-defined]
            message = "Authorization received. You may close this window."
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def _callback(state: str, port: int, authorize_url: str) -> tuple[str, str]:
    server = HTTPServer(("127.0.0.1", port), _OAuthCallback)
    server.timeout = 1
    server.oauth_state = state  # type: ignore[attr-defined]
    server.oauth_result = None  # type: ignore[attr-defined]
    if not webbrowser.open(authorize_url):
        server.server_close()
        raise RuntimeError("browser_unavailable")
    try:
        deadline = time.monotonic() + 300
        while server.oauth_result is None and time.monotonic() < deadline:  # type: ignore[attr-defined]
            server.handle_request()
    finally:
        server.server_close()
    result = server.oauth_result  # type: ignore[attr-defined]
    if not isinstance(result, dict) or result.get("error") or not result.get("code"):
        raise RuntimeError("authorization_not_completed")
    return str(result["code"]), f"http://127.0.0.1:{port}/callback"


def connect(args: argparse.Namespace) -> str:
    import os
    from app.services.platform_services import PlatformStore
    from app.services.social.accounts import CredentialStore
    from app.services.social.adapters.base import UrllibHttpClient
    from app.services.social.oauth_connect import build_authorize_url, exchange_and_resolve, store_connection

    ref_env = ("LYNEWRIGHT_SOCIAL_YOUTUBE_CLIENT_CREDENTIAL_REF" if args.provider == "youtube"
               else "LYNEWRIGHT_SOCIAL_META_APP_CREDENTIAL_REF")
    app_ref = str(args.client_credential_ref or os.getenv(ref_env, "")).strip()
    if not app_ref:
        raise RuntimeError("client_credentials_unconfigured")
    store = PlatformStore()
    http = UrllibHttpClient()
    with store.connection() as db:
        client = CredentialStore(db).get(app_ref)
        client_id = client.get("client_id") or client.get("app_id")
        if not isinstance(client_id, str):
            raise RuntimeError("client_credentials_invalid")
    state = secrets.token_urlsafe(32)
    redirect_uri = f"http://127.0.0.1:{args.port}/callback"
    authorize_url = build_authorize_url(args.provider, client_id, redirect_uri, state)
    code, redirect_uri = _callback(state, args.port, authorize_url)
    exchange = exchange_and_resolve(
        args.provider, code, client, redirect_uri, http, args.remote_account_id or None,
    )
    if len(exchange.candidates) != 1:
        raise RuntimeError("choose_remote_account_id")
    selected = exchange.candidates[0]
    with store.connection() as db:
        return store_connection(
            db, args.provider, args.brand_id, args.locale, selected.remote_account_id,
            selected.payload, exchange.scopes, token_expiry=selected.token_expiry,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Connect one social account through a loopback OAuth flow.")
    parser.add_argument("--provider", required=True, choices=("youtube", "facebook", "instagram"))
    parser.add_argument("--brand-id", default="main")
    parser.add_argument("--locale", default="en", help="language tag, for example en or pt-BR")
    parser.add_argument("--remote-account-id", default="")
    parser.add_argument("--client-credential-ref", default="")
    parser.add_argument("--port", type=int, default=8765)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not 1024 <= args.port <= 65535:
        print("Invalid loopback port.", file=sys.stderr)
        return 2
    try:
        print(connect(args))
        return 0
    except Exception:
        print("Social account connection failed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
