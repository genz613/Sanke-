"""Client for the central auth service. Stdlib only; shared by Automation.exe and Admin.exe.

The access token lives in memory only. The password is sent once per sign-in and never stored.
"""

import hashlib
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


class AuthError(Exception):
    def __init__(self, code, message, status=0):
        super().__init__(message)
        self.code, self.status = code, status


def _check_url(base_url):
    u = urllib.parse.urlparse(base_url)
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        raise AuthError("insecure_url", "The authorization server address must use https.")
    return base_url.rstrip("/")


def http_transport(base_url, timeout=8):
    """Return call(method, path, body=None, token=None) -> (status, json). Network trouble raises AuthError."""
    base = _check_url(base_url)

    def call(method, path, body=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}
        except (urllib.error.URLError, OSError, ValueError):
            raise AuthError("unreachable", "Cannot reach the authorization server.")
    return call


def device_identity(fallback_dir):
    """(device_id, device_name). Prefers the Windows MachineGuid (hashed); falls back to a stored random id."""
    name = socket.gethostname()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as k:
            guid = winreg.QueryValueEx(k, "MachineGuid")[0]
        return hashlib.sha256(("outlook-automation|" + guid).encode()).hexdigest()[:32], name
    except (ImportError, OSError):
        f = Path(fallback_dir) / "device.id"
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(uuid.uuid4().hex)
        return f.read_text().strip(), name


def _raise(status, body):
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        raise AuthError(detail.get("code", "error"), detail.get("message", "Request failed."), status)
    if status == 422:
        raise AuthError("invalid", "Check the name and e-mail address, and use a password of at least 10 characters.",
                        status)
    if status == 404:                            # our own refusals carry a code, so this address does not exist there
        raise AuthError("not_supported", "The server does not have this feature yet. The backend must be updated first.",
                        status)
    if status >= 500:
        raise AuthError("server_error", f"The server had a problem (error {status}). Try again in a few minutes.", status)
    raise AuthError("error", f"Request failed (error {status}).", status)


class AuthClient:
    def __init__(self, transport, client="automation", device_id="", device_name=""):
        self._call, self._client = transport, client
        self.device_id, self.device_name = device_id, device_name
        self._token = None
        self._renew_at = 0.0
        self._lock = threading.Lock()
        self.user_name = ""
        self.role = ""
        self.notice = ""                         # the server's words after a password change or request

    @property
    def signed_in(self):
        return self._token is not None

    def _do(self, method, path, body=None, auth=False):
        status, data = self._call(method, path, body, self._token if auth else None)
        if status >= 400:
            _raise(status, data)
        return data

    def login(self, email, password):
        data = self._do("POST", "/auth/login", {"email": email.strip(), "password": password, "client": self._client,
                                                 "device_id": self.device_id, "device_name": self.device_name})
        self._keep(data)
        self.user_name, self.role = data.get("full_name", ""), data.get("role", "")

    def _keep(self, data):
        self._token = data["access_token"]
        self._renew_at = time.monotonic() + data.get("expires_in", 0) / 2

    def change_password(self, email, password, new_password):
        data = self._do("POST", "/auth/change-password", {"email": email.strip(), "password": password,
                                                          "new_password": new_password})
        self.notice = data["message"]

    def register(self, email, full_name, password):
        self._do("POST", "/auth/register", {"email": email.strip(), "full_name": full_name.strip(), "password": password})

    def check(self):
        """Re-validate the session. Raises AuthError (status 401/403) if access was withdrawn.
        Halfway through its life the token is renewed, so a long run is not cut off when it expires."""
        self._do("GET", "/auth/me" if self._client == "automation" else "/admin/users?status=none", auth=True)
        if self._client == "automation" and time.monotonic() >= self._renew_at:
            old = self._token
            try:
                data = self._do("POST", "/auth/refresh", auth=True)
            except AuthError:                        # still allowed until the token expires; the next check retries
                return
            with self._lock:
                if self._token is old and old is not None:       # not signed out meanwhile
                    self._keep(data)

    def sign_out(self):
        with self._lock:
            self._token, self.user_name, self.role = None, "", ""

    # Admin API (Admin.exe)
    def get(self, path):
        return self._do("GET", path, auth=True)

    def post(self, path, body=None):
        return self._do("POST", path, body, auth=True)
