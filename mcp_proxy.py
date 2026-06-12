#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["databricks-sdk==0.102.0"]
# ///
"""MCP stdio-to-HTTP proxy with Databricks OAuth.

Self-contained script for customer laptops:
- Reads JSON-RPC messages from stdin
- Relays to a remote MCP endpoint over HTTPS
- Injects Databricks bearer auth + caller identity headers
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from databricks.sdk import WorkspaceClient

try:
    from databricks.sdk.errors import DatabricksError
except ImportError:
    DatabricksError = Exception

log = logging.getLogger("mcp-proxy")
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="[mcp-proxy] %(levelname)s: %(message)s",
)

PROXY_SESSION_ID = str(uuid.uuid4())

parser = argparse.ArgumentParser(description="MCP stdio-to-HTTP proxy with Databricks OAuth")
parser.add_argument("--server-url", required=True, help="Remote MCP URL, e.g. https://.../mcp/")
parser.add_argument("--host", default="", help="Databricks workspace host for auth")
parser.add_argument("--email-header", default="X-MCP-Caller-Email", help="Caller email header name")
parser.add_argument("--session-header", default="X-MCP-Session-Id", help="Caller session header name")
args = parser.parse_args()

MCP_SERVER_URL = args.server_url
DATABRICKS_HOST = args.host
EMAIL_HEADER = args.email_header
SESSION_HEADER = args.session_header

mcp_session_id: str | None = None
last_init_params: dict | None = None
_cached_user_email: str | None = None
_ws: WorkspaceClient | None = None


class SessionExpiredError(Exception):
    pass


@contextmanager
def _oauth_port_lock():
    """Serialize auth flows that bind localhost:8020."""
    lock_path = os.path.join(tempfile.gettempdir(), "databricks-cli-oauth-port.lock")
    try:
        lockf = open(lock_path, "w", encoding="utf-8")
    except OSError as exc:
        log.warning("Could not open OAuth lock (%s). Continuing unlocked.", exc)
        yield
        return
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        except OSError:
            pass
        lockf.close()


def _try_cli_auth() -> WorkspaceClient | None:
    try:
        client = WorkspaceClient(host=DATABRICKS_HOST, auth_type="databricks-cli")
        client.config.authenticate()
        return client
    except (DatabricksError, ValueError, OSError):
        return None


def _bootstrap_cli_login() -> bool:
    with _oauth_port_lock():
        try:
            subprocess.run(
                ["databricks", "auth", "login", "--host", DATABRICKS_HOST],
                check=True,
                timeout=300,
                stdin=subprocess.DEVNULL,
                stdout=sys.stderr,
                stderr=sys.stderr,
                start_new_session=True,
            )
            return True
        except FileNotFoundError:
            log.error("databricks CLI not found on PATH.")
            return False
        except subprocess.TimeoutExpired:
            log.error("databricks auth login timed out.")
            return False
        except subprocess.CalledProcessError as exc:
            log.error("databricks auth login failed (exit %d).", exc.returncode)
            return False


def _build_external_browser_client() -> WorkspaceClient:
    kwargs: dict = {"auth_type": "external-browser"}
    if DATABRICKS_HOST:
        kwargs["host"] = DATABRICKS_HOST
    with _oauth_port_lock():
        client = WorkspaceClient(**kwargs)
        client.config.authenticate()
        return client


def _build_client() -> WorkspaceClient:
    if shutil.which("databricks") and DATABRICKS_HOST:
        client = _try_cli_auth()
        if client is not None:
            return client
        if _bootstrap_cli_login():
            client = _try_cli_auth()
            if client is not None:
                return client
        log.info("Falling back to SDK external-browser auth.")
    return _build_external_browser_client()


def _get_client() -> WorkspaceClient:
    global _ws
    if _ws is None:
        _ws = _build_client()
    return _ws


def _get_user_email() -> str:
    global _cached_user_email
    if _cached_user_email:
        return _cached_user_email
    me = _get_client().current_user.me()
    email = (me.user_name or "").strip().lower()
    if not email:
        raise RuntimeError("Authenticated user has no email in current_user.me()")
    _cached_user_email = email
    return email


def _send_request(body: bytes) -> list[str]:
    global mcp_session_id

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        SESSION_HEADER: PROXY_SESSION_ID,
        EMAIL_HEADER: _get_user_email(),
    }
    headers.update(_get_client().config.authenticate())
    if mcp_session_id:
        headers["Mcp-Session-Id"] = mcp_session_id

    req = Request(MCP_SERVER_URL, data=body, headers=headers, method="POST")
    try:
        resp = urlopen(req, timeout=120)
    except HTTPError as exc:
        if exc.code == 404 and mcp_session_id:
            raise SessionExpiredError() from exc
        error_body = exc.read().decode(errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {error_body}") from exc

    session = resp.headers.get("Mcp-Session-Id")
    if session:
        mcp_session_id = session

    if resp.status == 202:
        return []

    content_type = resp.headers.get("Content-Type", "")
    data = resp.read().decode()
    if "text/event-stream" in content_type:
        out: list[str] = []
        lines: list[str] = []
        for line in data.split("\n"):
            if line.startswith("data: "):
                lines.append(line[6:])
            elif line == "" and lines:
                out.append("\n".join(lines))
                lines = []
        if lines:
            out.append("\n".join(lines))
        return out
    return [data] if data.strip() else []


def _reinitialize() -> bool:
    global mcp_session_id
    mcp_session_id = None
    init_request = {
        "jsonrpc": "2.0",
        "method": "initialize",
        "params": last_init_params
        or {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "mcp-proxy", "version": "1.0"},
        },
        "id": f"reinit-{uuid.uuid4()}",
    }
    try:
        _send_request(json.dumps(init_request).encode())
        _send_request(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode())
        return True
    except Exception as exc:
        log.error("Session re-init failed: %s", exc)
        return False


def _process_line(line: str) -> None:
    global last_init_params
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        log.warning("Skipping malformed JSON line.")
        return

    if request.get("method") == "initialize" and "params" in request:
        last_init_params = request["params"]

    try:
        responses = _send_request(line.encode())
    except SessionExpiredError:
        if _reinitialize():
            responses = _send_request(line.encode())
        else:
            responses = None
            error_msg = "Session expired and re-init failed."
    except Exception as exc:
        responses = None
        error_msg = str(exc)

    if responses is not None:
        for resp in responses:
            sys.stdout.write(resp + "\n")
            sys.stdout.flush()
        return

    if "id" in request:
        err = {"jsonrpc": "2.0", "error": {"code": -32603, "message": error_msg}, "id": request["id"]}
        sys.stdout.write(json.dumps(err) + "\n")
        sys.stdout.flush()


def main() -> None:
    log.info("Starting proxy to %s", MCP_SERVER_URL)
    _get_client()
    log.info("Authenticated as %s", _get_user_email())
    for line in sys.stdin:
        line = line.strip()
        if line:
            _process_line(line)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log.error("Fatal: %s", exc)
        sys.exit(1)
