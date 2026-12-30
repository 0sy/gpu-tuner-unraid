"""gpu-tuner UI server (the hub) — runs as the desktop user, never as root.

Serves the page and its API. Every machine it shows — this one included — is a `gpu-tuner node`
process (hub.py): a plain subprocess here, an ssh session elsewhere (hosts.py). Change requests go
to the machine the page names, whose own gpu-tunerd is the authority. This process validates
nothing itself, so a bug here cannot widen a limit anywhere. With no daemon on a machine, that
machine is monitor-only.

Why a localhost page needs auth at all: a GPU box often runs untrusted agents and containers, and
any local process can reach 127.0.0.1. So: loopback bind only, a session cookie whose secret never
appears in a URL or a log (`gpu-tuner open` trades a single-use 60 s nonce for it), a Host check
(DNS rebinding) and an Origin check on writes (CSRF from any page open in the browser).
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__, configcheck, hosts, hub, proto
from .daemon import DEFAULT_SOCKET
from .nvml import REASONS
from .browser_sessions import BrowserSessions
from .login_limit import LoginLimiter
from .password_auth import verify_password, valid_password_hash

DEFAULT_PORT = 8765
COOKIE = "gpu_tuner"
REMEMBER_SECONDS = 400 * 24 * 60 * 60  # Renewed during authenticated use.
NONCE_TTL_S = 60
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
WEB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/help.js": ("help.js", "text/javascript; charset=utf-8"),
          "/config.js": ("config.js", "text/javascript; charset=utf-8"),
          "/help.en.json": ("help.en.json", "application/json"),
          "/info.en.json": ("info.en.json", "application/json"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/theme.js": ("theme.js", "text/javascript; charset=utf-8"),
          "/login": ("login.html", "text/html; charset=utf-8"),
          "/login.js": ("login.js", "text/javascript; charset=utf-8")}
APPLY_MAX_BODY = 16384
# /api/validate-config carries a whole draft file as a JSON string: the loader's own 64 KiB cap,
# plus room for JSON escaping. It reads, parses and answers; it never writes or runs anything.
VALIDATE_MAX_BODY = 2 * configcheck.MAX_TEXT + 1024
VALIDATE_SLOTS = 2                    # parsing is cheap, but a local process must not pin every thread
BODY_DEADLINE_S = 10                  # a whole request body, not each recv: a trickle can't hold a thread


def config_dir():
    # ~/.config on purpose, not $XDG_CONFIG_HOME: a snap-launched terminal points that at
    # ~/snap/<app>/…, and `gpu-tuner open` from the launcher must find the same token dir.
    path = os.path.join(os.path.expanduser("~"), ".config", "gpu-tuner")
    nonces = os.path.join(path, "nonces")
    os.makedirs(nonces, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
        os.chmod(nonces, 0o700)
    except OSError:
        pass
    return path


def _read_small_text_file(path, limit):
    """Read a small regular file without following symlinks; fail closed on anything odd."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with os.fdopen(fd, "r", encoding="ascii") as f:
            fd = None
            return f.read(limit + 1)
    except (OSError, UnicodeError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def desktop_auth_enabled():
    return os.environ.get("GPU_TUNER_DESKTOP_AUTH", "1").strip() != "0"


def session_token():
    path = os.path.join(config_dir(), "token")
    stored = _read_small_text_file(path, 256)
    if stored is not None:
        tok = stored.strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", tok):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return tok
    tok = secrets.token_urlsafe(32)
    directory = config_dir()
    fd, temporary = tempfile.mkstemp(prefix=".token-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(tok)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return tok


def mint_nonce():
    nonce = secrets.token_urlsafe(32)
    fd = os.open(os.path.join(config_dir(), "nonces", nonce), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    return nonce


def redeem_nonce(nonce):
    """Single use: the file is removed whether or not it was still fresh."""
    ndir = os.path.join(config_dir(), "nonces")
    now = time.time()
    for name in os.listdir(ndir):                     # sweep anything stale while we are here
        p = os.path.join(ndir, name)
        try:
            info = os.lstat(p)
            if not stat.S_ISREG(info.st_mode):
                continue
            if now - info.st_mtime > NONCE_TTL_S and name != nonce:
                os.unlink(p)
        except OSError:
            pass
    if not nonce or not NONCE_RE.match(nonce):
        return False
    path = os.path.join(ndir, nonce)
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return False
        fresh = now - info.st_mtime <= NONCE_TTL_S
        os.unlink(path)
        return fresh
    except OSError:
        return False


def state_json(h: hub.Hub, demo=False):
    out = {"version": __version__, "reasons": {k: label for _bit, k, label in REASONS},
           "windows": list(hub.WINDOWS), **h.state_json()}
    if demo:
        out["demo"] = True
    return out



def public_url_host(value):
    """Return the canonical Host for a configured HTTP or HTTPS URL."""
    import ipaddress

    if not value:
        return None

    try:
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("whitespace and control characters are not allowed")

        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.netloc
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or "?" in value
            or "#" in value
        ):
            raise ValueError(
                "expected an HTTP or HTTPS URL without credentials, "
                "a path, query or fragment"
            )

        hostname = url.hostname
        port = url.port
        if not hostname:
            raise ValueError("hostname required")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("invalid port")

        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            if len(hostname) > 253 or not all(
                re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label
                )
                for label in hostname.split(".")
            ):
                raise ValueError("invalid hostname")
            host = hostname
        else:
            host = f"[{address}]" if address.version == 6 else str(address)

        # Reject ambiguous authorities, empty ports and noncanonical ports.
        authority = host if port is None else f"{host}:{port}"
        if url.netloc.lower() != authority:
            raise ValueError("noncanonical host or port")

        # Browsers omit the scheme's default port in Host and Origin.
        default_port = 443 if url.scheme == "https" else 80
        return host if port in (None, default_port) else authority

    except ValueError as exc:
        raise ValueError(f"Invalid GPU_TUNER_PUBLIC_URL: {exc}") from exc


def _tilde(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def config_json(h: hub.Hub, demo=False, hosts_from_file=False, hosts_path=None):
    """GET /api/config: what the config builder may load. Read-only, and nothing secret: the hosts
    the page is running with (already validated at startup, re-serialized from the parsed objects),
    the shipped example, and a config.json template from the daemon's own defaults. See
    configcheck's docstring for why each is safe; demo mode reads nothing real."""
    uid = configcheck.DEMO_UID if demo else os.getuid()
    if demo:
        hosts_display = "~/.config/gpu-tuner/hosts.json"
    else:
        hosts_display = (
            os.environ.get("GPU_TUNER_HOSTS_DISPLAY_PATH", "").strip()
            or _tilde(hosts_path or hosts.HOSTS_FILE)
        )
    config_path = (
        os.environ.get("GPU_TUNER_CONFIG_DISPLAY_PATH", "").strip()
        or "/etc/gpu-tuner/config.json"
    )
    return {
        "demo": demo,
        "hosts": {
            "path": hosts_display,
            "from_file": bool(hosts_from_file and not demo),
            "running": configcheck.hosts_doc(h.hosts),
            "example": configcheck.example_doc(),
            "restart": os.environ.get(
                "GPU_TUNER_UI_RESTART_CMD", "systemctl --user restart gpu-tuner-ui"
            ),
            "check": os.environ.get(
                "GPU_TUNER_HOSTS_CHECK_CMD", "./gpu-tuner hosts --check"
            ),
            "owner": os.environ.get("GPU_TUNER_HOSTS_OWNER", "").strip(),
        },
        "config": {
            "path": config_path,
            "template": configcheck.config_template(uid),
            "restart": os.environ.get(
                "GPU_TUNER_DAEMON_RESTART_CMD", "sudo systemctl restart gpu-tunerd"
            ),
            "log": os.environ.get(
                "GPU_TUNER_DAEMON_LOG_CMD", "journalctl -u gpu-tunerd -n 5"
            ),
            "sudo": os.environ.get("GPU_TUNER_CONFIG_USE_SUDO", "1") != "0",
            "dir_mode": os.environ.get("GPU_TUNER_CONFIG_DIR_MODE", "755"),
        },
    }


def make_handler(h: hub.Hub, token: str, port: int, cookie: str = COOKIE, demo: bool = False,
                 hosts_from_file: bool = False, hosts_path: str = None):
    """The page's request handler. `cookie` names the session cookie: demo mode uses its own, so
    signing in to a demo never replaces the real page's cookie (cookies ignore the port).
    hosts_from_file/hosts_path only describe where the page's machine list came from, for the
    config builder; nothing here reads that file again."""
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    lan_ip = os.environ.get("GPU_TUNER_LAN_IP", "").strip()
    if lan_ip:
        import ipaddress
        lan_ip = str(ipaddress.IPv4Address(lan_ip))
        allowed_hosts.add(f"{lan_ip}:{port}")
    token = token or ""
    public_url = os.environ.get("GPU_TUNER_PUBLIC_URL", "").strip()
    public_host = public_url_host(public_url)

    origins = {f"http://{x}" for x in allowed_hosts}
    if public_host:
        allowed_hosts.add(public_host)
        origins.add(f"{urlsplit(public_url).scheme}://{public_host}")
    login_limiter = LoginLimiter()
    browser_sessions = BrowserSessions(
        persistence_path=os.path.join(config_dir(), "browser-sessions.json"),
    )
    validate_slots = threading.BoundedSemaphore(VALIDATE_SLOTS)

    class Handler(BaseHTTPRequestHandler):
        server_version = "gpu-tuner"
        sys_version = ""
        timeout = 10                            # a local process can't park a request thread forever

        def log_message(self, fmt, *args):      # request lines carry the nonce: never log them
            pass

        def _send(self, code, body, ctype="application/json", extra=()):
            # allow_nan=False: one NaN would make the browser's JSON.parse throw and blank the page
            data = body if isinstance(body, bytes) else json.dumps(body, allow_nan=False).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), usb=()")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                if (
                    urlsplit(public_url).scheme == "https"
                    and self.headers.get("Host") == public_host
                ):
                    self.send_header("Strict-Transport-Security", "max-age=31536000")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; script-src 'self'; style-src 'self'; "
                                 "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
                                 "form-action 'none'; frame-ancestors 'none'")
                refresh = getattr(self, "_remembered_token", None)
                if refresh and not any(k.lower() == "set-cookie" for k, _ in extra):
                    self.send_header("Set-Cookie", self._browser_cookie(refresh, True))
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                # A client that disconnects mid-response must not fill the service log with traces.
                pass

        def _authed(self):
            jar = cookies.SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except cookies.CookieError:
                return False
            got = jar.get(cookie)
            if got is None:
                return False
            if token and hmac.compare_digest(
                got.value.encode("utf-8", "surrogatepass"),
                token.encode("utf-8", "surrogatepass"),
            ):
                return True
            try:
                if not browser_sessions.valid(got.value, self._password_credential()):
                    return False
            except UnicodeError:
                return False
            if browser_sessions.remembered(got.value):
                self._remembered_token = got.value
            return True

        def _cookie_security(self):
            if (
                urlsplit(public_url).scheme == "https"
                and self.headers.get("Host") == public_host
            ):
                return "; Secure"
            return ""

        def _browser_cookie(self, browser_token, remember):
            persistence = f"; Max-Age={REMEMBER_SECONDS}" if remember else ""
            return f"{cookie}={browser_token}; HttpOnly; SameSite=Strict{self._cookie_security()}; Path=/{persistence}"

        def _password_credential(self):
            """Read the current credential without performing password hashing."""
            stored = _read_small_text_file(
                os.path.join(config_dir(), "password.hash"), 256
            )
            if stored is not None:
                stored = stored.strip()
                if valid_password_hash(stored):
                    return stored
            return None

        def _read_body(self, length):
            """Exactly `length` bytes within BODY_DEADLINE_S overall, or None (too slow, or the
            client went away). The class timeout alone is per recv, so a byte every few seconds
            would hold this thread for as long as the client liked."""
            deadline = time.monotonic() + BODY_DEADLINE_S
            chunks, got = [], 0
            try:
                while got < length:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return None
                    self.connection.settimeout(left)
                    chunk = self.rfile.read1(length - got)
                    if not chunk:
                        return None
                    chunks.append(chunk)
                    got += len(chunk)
            except OSError:                   # includes the socket timeout
                return None
            finally:
                try:
                    self.connection.settimeout(self.timeout)
                except OSError:
                    pass
            return b"".join(chunks)

        def _body(self, max_len):
            """The request body, or None after answering (400 bad length, 408 too slow)."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 < length <= max_len:
                self._send(400, {"ok": False, "error": "bad request: bad length"})
                return None
            data = self._read_body(length)
            if data is None:
                self.close_connection = True
                try:
                    self._send(408, {"ok": False, "error": "the request body did not arrive in time"})
                except OSError:
                    pass
                return None
            return data

        def _gate(self):
            if self.headers.get("Host") not in allowed_hosts:
                self._send(421, {"error": "bad host"})
                return False
            return True

        def _split_target(self):
            try:
                return urlsplit(self.path)
            except ValueError:
                self._send(400, {"error": "bad request"})
                return None

        def setup(self):
            super().setup()
            self._connection_timer = threading.Timer(15.0, self._abort_connection)
            self._connection_timer.daemon = True
            self._connection_timer.start()

        def finish(self):
            timer = getattr(self, "_connection_timer", None)
            if timer is not None:
                timer.cancel()
            try:
                super().finish()
            except OSError:
                pass

        def _abort_connection(self):
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.connection.close()
            except OSError:
                pass

        def _static_body(self, name):
            with open(os.path.join(WEB, name), "rb") as f:
                body = f.read()
            if name == "login.html":
                container = os.environ.get("HOST_CONTAINERNAME", "gpu-tuner")
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container):
                    container = "gpu-tuner"
                body = body.replace(
                    b"docker exec -it gpu-tuner ",
                    f"docker exec -it {container} ".encode("ascii"),
                )
            return body

        def do_GET(self):
            if not self._gate():
                return
            url = self._split_target()
            if url is None:
                return
            qs = parse_qs(url.query)
            if url.path == "/" and "nonce" in qs:
                if token and redeem_nonce(qs["nonce"][0]):
                    self._send(303, b"", "text/plain", extra=(
                        ("Location", "/"),
                        ("Set-Cookie", f"{cookie}={token}; HttpOnly; SameSite=Strict{self._cookie_security()}; Path=/")))
                else:
                    self._send(403, b"That link has expired or was already used. Run: gpu-tuner open\n",
                               "text/plain; charset=utf-8")
                return
            password_enabled = os.path.isfile(
                os.path.join(config_dir(), "password.hash"))

            if password_enabled and url.path in (
                "/login", "/login.js", "/theme.js", "/style.css"
            ):
                name, ctype = STATIC[url.path]
                self._send(200, self._static_body(name), ctype)
                return

            if not self._authed():
                if password_enabled and url.path == "/":
                    self._send(303, b"", "text/plain", extra=(("Location", "/login"),))
                else:
                    self._send(401, b"Not signed in. Open gpu-tuner from the app launcher, or run:\n\n"
                                    b"    gpu-tuner open\n", "text/plain; charset=utf-8")
                return
            if url.path in STATIC:
                name, ctype = STATIC[url.path]
                try:
                    data = self._static_body(name)
                except FileNotFoundError:
                    self._send(404, {"error": "not found"})
                    return
                except OSError:
                    self._send(500, {"error": "cannot read that file"})
                    return
                self._send(200, data, ctype)
            elif url.path == "/api/state":
                self._send(200, state_json(h, demo))
            elif url.path == "/api/config":
                self._send(200, config_json(h, demo, hosts_from_file, hosts_path))
            elif url.path == "/api/history":
                try:
                    window = int(qs.get("window", ["300"])[0])
                except ValueError:
                    window = 300
                hid = qs.get("host", [h.hosts[0]["id"]])[0]
                if hid not in h.links:
                    self._send(404, {"error": "no such machine"})
                    return
                self._send(200, h.history_json(hid, window if window in hub.WINDOWS else 300))
            else:
                self._send(404, {"error": "not found"})

        def _password_login(self):
            if self.headers.get("Origin") not in origins:
                self._send(403, {"error": "cross-origin request refused"})
                return

            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._send(415, {"error": "application/json only"})
                return

            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= 4096:
                    raise ValueError("invalid length")
            except ValueError:
                self._send(400, {"error": "invalid request"})
                return

            raw_body = self._read_body(length)
            if raw_body is None:
                self.close_connection = True
                try:
                    self._send(408, {"error": "the request body did not arrive in time"})
                except OSError:
                    pass
                return
            try:
                body = json.loads(raw_body)
                if (not isinstance(body, dict) or "password" not in body
                        or set(body) - {"password", "remember"}):
                    raise ValueError("invalid body")
                remember = body.get("remember", False)
                if not isinstance(remember, bool):
                    raise ValueError("invalid remember choice")
                password = body["password"]
                if (
                    not isinstance(password, str)
                    or not 12 <= len(password) <= 1024
                    or "\x00" in password
                ):
                    raise ValueError("invalid password")
            except (ValueError, UnicodeError, TypeError):
                self._send(400, {"error": "invalid request"})
                return

            stored = self._password_credential()
            if stored is None:
                self._send(503, {"error": "password authentication unavailable"})
                return

            client = self.client_address[0]
            if not login_limiter.allow(client):
                self._send(429, {"error": "too many login attempts"})
                return

            if not verify_password(password, stored):
                self._send(401, {"error": "invalid credentials"})
                return

            login_limiter.reset(client)
            browser_token = browser_sessions.create(
                stored, remember=remember,
            )
            self._send(
                200,
                {"ok": True},
                extra=((
                    "Set-Cookie",
                    self._browser_cookie(browser_token, remember),
                ),),
            )

        def do_POST(self):
            if not self._gate():
                return
            url = self._split_target()
            if url is None:
                return
            if url.path == "/api/login":
                self._password_login()
                return
            if not self._authed():
                self._send(401, {"error": "not signed in"})
                return
            if self.headers.get("Origin") not in origins:
                self._send(403, {"error": "cross-origin request refused"})
                return
            if url.path == "/api/logout":
                jar = cookies.SimpleCookie()
                try:
                    jar.load(self.headers.get("Cookie", ""))
                except cookies.CookieError:
                    self._send(400, {"error": "invalid cookie"})
                    return
                current = jar.get(cookie)
                if current is not None and (
                    not token or not hmac.compare_digest(current.value, token)
                ):
                    browser_sessions.revoke(current.value)
                self._send(
                    200,
                    {"ok": True},
                    extra=((
                        "Set-Cookie",
                        f"{cookie}=; HttpOnly; SameSite=Strict{self._cookie_security()}; Path=/; Max-Age=0",
                    ),),
                )
                return
            if url.path not in ("/api/apply", "/api/validate-config"):
                self._send(404, {"error": "not found"})
                return
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._send(415, {"error": "application/json only"})
                return
            if url.path == "/api/validate-config":
                self._validate()
                return
            body = self._body(APPLY_MAX_BODY)
            if body is None:
                return
            try:
                req = proto.decode_line(body)
                if req.get("op") not in proto.APPLY_OPS:
                    raise ValueError("unknown op")
                # Which machine: required once there is more than one; never inferred from a GPU UUID.
                hid = req.get("host")
                if hid is None and len(h.hosts) == 1:
                    hid = h.hosts[0]["id"]
                if not isinstance(hid, str) or hid not in h.links:
                    raise ValueError("no such machine")
            except ValueError as e:
                self._send(400, {"ok": False, "error": f"bad request: {e}"})
                return
            code, resp = h.apply(hid, {k: req[k] for k in proto.APPLY_KEYS if k in req})
            self._send(code, resp)

        def _validate(self):
            """POST /api/validate-config {"kind": "hosts"|"config", "text": "..."}: the real loaders'
            rules on a draft. Reads the body, parses, answers. It reads no file contents and writes
            none, and involves no socket, daemon op or subprocess, so it cannot change anything
            anywhere. (The only file it looks at is whether the page's ssh key EXISTS, for a hint.)"""
            body = self._body(VALIDATE_MAX_BODY)
            if body is None:
                return
            if not validate_slots.acquire(blocking=False):
                self._send(429, {"ok": False, "error": "busy: try again in a moment"})
                return
            try:
                try:
                    req = proto.decode_line(body)
                    if set(req) != {"kind", "text"}:
                        raise ValueError('send exactly {"kind", "text"}')
                    resp = configcheck.check(req["kind"], req["text"], demo=demo,
                                             page_uid=None if demo else os.getuid())
                except ValueError as e:
                    self._send(400, {"ok": False, "error": f"bad request: {e}"})
                    return
                except Exception as e:        # a checker bug: answer, never drop the connection
                    # Only the exception's type is logged: its message could quote the draft.
                    sys.stderr.write(f"gpu-tuner: validate-config failed: {type(e).__name__}\n")
                    self._send(500, {"ok": False, "error": "internal error"})
                    return
                self._send(200, resp)
            finally:
                validate_slots.release()

    return Handler


def make_link(host, socket_path):
    if host.get("ssh"):
        try:
            argv = hosts.ssh_argv(host)
        except hosts.NoHubKey as e:
            # Shown on that machine's tab; never a fallback to your personal keys.
            msg = str(e)
            argv = [sys.executable, "-c", "import sys; sys.stderr.write(sys.argv[1] + '\\n'); sys.exit(78)", msg]
        return hub.NodeLink(host, argv, hosts.ssh_env())
    return hub.NodeLink(host, hosts.local_argv(socket_path))


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard cap on concurrent client connections."""

    daemon_threads = True
    request_queue_size = 64
    max_connections = 64

    def __init__(self, server_address, RequestHandlerClass, *args, **kwargs):
        self._connection_slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__(server_address, RequestHandlerClass, *args, **kwargs)

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def cmd_serve(args):
    if args.demo:
        from . import demo
        return demo.serve(args.port or demo.DEMO_PORT)
    args.port = args.port or DEFAULT_PORT
    use_desktop_auth = desktop_auth_enabled()
    token = session_token() if use_desktop_auth else ""
    try:
        machines = hosts.load_hosts(args.hosts)
    except hosts.HostsError as e:
        sys.exit(f"gpu-tuner: {args.hosts}: {e}")
    h = hub.Hub(machines, lambda m: make_link(m, args.socket))
    h.start()
    bind = os.environ.get("GPU_TUNER_BIND", "127.0.0.1").strip() or "127.0.0.1"
    try:
        httpd = BoundedThreadingHTTPServer(
            (bind, args.port),
            make_handler(
                h, token, args.port,
                hosts_from_file=os.path.isfile(args.hosts),
                hosts_path=os.path.abspath(args.hosts),
            ),
        )
    except OSError as e:
        h.stop()
        sys.exit(f"gpu-tuner: cannot listen on {bind}:{args.port}: {e}")
    names = ", ".join(m["id"] + (f" (ssh {m['ssh']})" if m["ssh"] else "") for m in machines)
    sign_in = "sign in with: gpu-tuner open" if use_desktop_auth else "sign in with the WebUI password"
    print(f"gpu-tuner {__version__} on http://{bind}:{args.port}/  managing {names}\n"
          f"{sign_in}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        h.stop()
    return 0


def cmd_open(args):
    if not args.port:
        if args.demo:
            from .demo import DEMO_PORT
            args.port = DEMO_PORT
        else:
            args.port = DEFAULT_PORT
    try:
        socket.create_connection(("127.0.0.1", args.port), timeout=1).close()
    except OSError:
        if args.demo:
            sys.exit(f"gpu-tuner: nothing is listening on 127.0.0.1:{args.port}. Start the demo with\n"
                     f"    gpu-tuner serve --demo")
        sys.exit(f"gpu-tuner: nothing is listening on 127.0.0.1:{args.port}. Start it with\n"
                 f"    systemctl --user start gpu-tuner-ui      (after install.sh), or\n"
                 f"    gpu-tuner serve")
    url = f"http://127.0.0.1:{args.port}/?nonce={mint_nonce()}"
    if args.print_url:
        # The nonce is single-use and expires in 60 s; the cookie value itself is never printed.
        print(url)
        return 0
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        sys.exit("gpu-tuner: xdg-open not found; use `gpu-tuner open --print-url`")
    print("opened gpu-tuner in your browser")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gpu-tuner", description="GPU power, fan and clock tuning GUI",
                                 epilog="also: gpu-tuner node --stdio|--check · gpu-tuner probe · "
                                        "gpu-tuner hosts --check|--init-key")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("serve", cmd_serve), ("open", cmd_open)):
        p = sub.add_parser(name)
        p.add_argument("--port", type=int, default=None,
                       help=f"default {DEFAULT_PORT}, or 8766 with --demo")
        p.add_argument("--demo", action="store_true",
                       help="three simulated machines, nothing real is read or changed (serve), "
                            "or sign in to that demo page (open)")
        p.set_defaults(fn=fn)
    sub.choices["serve"].add_argument("--socket", default=DEFAULT_SOCKET,
                                      help="this machine's gpu-tunerd control socket")
    sub.choices["serve"].add_argument("--hosts", default=hosts.HOSTS_FILE,
                                      help="machines to manage (default: just this one if the file is absent)")
    sub.choices["open"].add_argument("--print-url", action="store_true",
                                     help="print a single-use sign-in URL instead of opening a browser")
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
