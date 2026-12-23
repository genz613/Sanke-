"""QML bridge for Admin.exe: sign in as administrator, approve, pause, resume and remove users, approve device
transfers, read each user's last synced dashboard snapshot and the audit log.

Nothing is polled: data loads at sign-in, after each admin action and when the admin presses Refresh.
All server calls run on a worker thread and come back through a signal (delivered on the GUI thread).
"""

import queue
import threading
from datetime import datetime

from PySide6.QtCore import Property, QObject, Signal, Slot

from desktop.auth_client import AuthError

STATUS_LABELS = {"pending": "Not approved", "approved": "Approved", "paused": "Paused", "removed": "Blocked",
                 "rejected": "Blocked", "suspended": "Blocked"}
# Dashboard sections -> the server statuses they show. Blocked = removed / revoked and rejected registrations.
FILTERS = {"all": None, "active": None, "approved": ("approved",), "pending": ("pending",), "blocked": ("removed", "rejected", "suspended"),
           "paused": ("paused",)}
SENDER_LABELS = {"new": "Not used yet", "ready": "Ready", "completed": "Completed today",
                 "limit_reached": "Limit reached", "blocked": "Blocked", "need_verification": "Needs verification",
                 "failed": "Sign-in failed", "paused": "Paused", "removed": "Removed from list"}


def _local(stamp):
    """ISO time from the server (UTC) -> 'YYYY-MM-DD HH:MM' in this computer's time zone."""
    if not stamp:
        return ""
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp


def _tz_offset_minutes():
    return int(datetime.now().astimezone().utcoffset().total_seconds() // 60)


def _short_status(u):
    """List cell: 'Blocked: <admin's reason>' (or what happened); the full reason with who and when is in details."""
    reason = u.get("blocked_reason") or ""
    if not reason:
        return STATUS_LABELS.get(u.get("status"), u.get("status", ""))
    return "Blocked: " + (reason.split(": ", 1)[1] if ": " in reason else reason.split(" by ")[0].lower())


def _user_row(u):
    n = u.get("last_run_recipients")
    return dict(u, status_label=STATUS_LABELS.get(u.get("status"), u.get("status", "")),
                name=u.get("full_name") or u.get("email", ""),
                status_text=_short_status(u),
                last_login=_local(u.get("last_login_at")) or "never",
                last_run=("—" if n is None else str(n)), synced=_local(u.get("snapshot_at")))


class AdminBridge(QObject):
    authChanged = Signal()
    dataChanged = Signal()
    detailChanged = Signal()
    messageChanged = Signal()
    refreshChanged = Signal()
    _wake = Signal()                             # payload-free; results travel through a thread-safe queue

    def __init__(self, auth=None, parent=None):
        super().__init__(parent)
        self._auth = auth
        self._signed_in = self._busy = False
        self._session = 0                        # changes at every sign-out; late replies are dropped
        self._auth_message = self._message = ""
        self._users, self._requests, self._audit, self._summary = [], [], [], {}
        self._password_requests = []
        self._detail = {}
        self._refresh_status = ""
        self._filter, self._search = "all", ""
        self._results = queue.SimpleQueue()
        self._wake.connect(self._drain)

    # --------------------------------------------------------------- plumbing
    def _run(self, action, work):
        if self._auth is None:
            self._auth_message = "The authorization server is not configured on this computer."
            self.authChanged.emit()
            return
        if self._busy:
            return
        self._busy = True
        self.authChanged.emit()
        session = self._session

        def go():
            try:
                payload, err = work(), None
            except AuthError as exc:
                payload, err = None, exc
            self._results.put((session, action, payload, err))
            self._wake.emit()
        threading.Thread(target=go, daemon=True).start()

    def _load(self):
        a = self._auth
        return (a.get("/admin/users"), a.get("/admin/device-requests"), a.get("/admin/audit?limit=100"),
                a.get(f"/admin/summary?tz_offset_minutes={_tz_offset_minutes()}"), self._load_password_requests())

    def _load_password_requests(self):
        try:
            return [dict(r, requested=_local(r["requested_at"])) for r in self._auth.get("/admin/password-requests")]
        except AuthError as exc:
            if exc.status == 404:                # a server from before this feature
                return []
            raise

    def _set_data(self, payload):
        users, self._requests, self._audit, self._summary, self._password_requests = payload
        # Registrations waiting for approval first, then everyone else in sign-up order.
        self._users = sorted((_user_row(u) for u in users), key=lambda u: (u.get("status") != "pending", u.get("created_at", "")))
        self.dataChanged.emit()
        self._refresh_status = f"Updated {datetime.now().strftime('%H:%M:%S')}. Press Refresh for newer data."
        self.refreshChanged.emit()

    def _lost_session(self, err):
        self.signOut()
        self._auth_message = str(err)

    @Slot()
    def _drain(self):
        while True:
            try:
                self._on_done(*self._results.get_nowait())
            except queue.Empty:
                return

    def _on_done(self, session, action, payload, err):
        if session != self._session:
            return
        self._busy = False
        if action == "password":
            self._auth_message = self._auth.notice if err is None else str(err)
            self.authChanged.emit()
            return
        if err is not None:
            if action == "signin":
                self._auth_message = str(err)
            elif err.status in (401, 403):                         # session withdrawn or expired
                self._lost_session(err)
            else:
                self._message = str(err)
            self.authChanged.emit()
            self.messageChanged.emit()
            return
        if action == "signin":
            self._signed_in, self._auth_message = True, ""
            self.authChanged.emit()
            self.refresh()
            return
        if action == "detail":
            snap = payload.get("snapshot")
            if snap:
                snap["senders"] = [dict(r, status=SENDER_LABELS.get(r.get("status"), r.get("status")))
                                   for r in snap.get("senders", [])]
            self._detail = dict(payload, user=_user_row(payload["user"]))
            self.detailChanged.emit()
        else:
            self._set_data(payload)
        if action == "act":
            self._message = getattr(self, "_done_text", "Done.")
            self.messageChanged.emit()
        self.authChanged.emit()

    # ------------------------------------------------------------- properties
    @Property(bool, notify=authChanged)
    def signedIn(self):
        return self._signed_in

    @Property(bool, constant=True)
    def authConfigured(self):
        return self._auth is not None

    @Property(bool, notify=authChanged)
    def authBusy(self):
        return self._busy

    @Property(str, notify=authChanged)
    def authMessage(self):
        return self._auth_message

    @Property(bool, notify=authChanged)
    def authMessageOk(self):
        return self._auth_message.startswith(("Password changed.", "Request sent."))

    @Property(str, notify=authChanged)
    def userName(self):
        return self._auth.user_name if self._auth is not None and self._signed_in else ""

    @Property(str, notify=messageChanged)
    def message(self):
        return self._message

    @Property(str, notify=refreshChanged)
    def refreshStatus(self):
        return self._refresh_status

    @Property("QVariantList", notify=dataChanged)
    def users(self):
        return self._users

    @Property(str, notify=dataChanged)
    def filter(self):
        return self._filter

    @Property(str, notify=dataChanged)
    def search(self):
        return self._search

    @Property("QVariantList", notify=dataChanged)
    def visibleUsers(self):
        """The All Users list after the section filter and the search text (name, e-mail or status)."""
        states, needle = FILTERS.get(self._filter), self._search.strip().lower()
        today = datetime.now().strftime("%Y-%m-%d")
        return [u for u in self._users if (states is None or u.get("status") in states)
                and (self._filter != "active" or u.get("last_login", "").startswith(today))
                and (not needle or any(needle in str(u.get(k, "")).lower() for k in ("name", "email", "status_text")))]

    @Slot(str)
    def setFilter(self, name):
        self._filter = name if name in FILTERS else "all"
        self.dataChanged.emit()

    @Slot(str)
    def setSearch(self, text):
        self._search = text
        self.dataChanged.emit()

    @Property("QVariantList", notify=dataChanged)
    def requests(self):
        return self._requests

    @Property("QVariantList", notify=dataChanged)
    def passwordRequests(self):
        """Users waiting for a new password: who and when, never the password."""
        return self._password_requests

    @Property("QVariantList", notify=dataChanged)
    def audit(self):
        return self._audit

    @Property("QVariantMap", notify=dataChanged)
    def summary(self):
        """Approved, pending, paused, removed and active-today user counts."""
        return self._summary

    @Property("QVariantMap", notify=detailChanged)
    def detail(self):
        """The opened user and their last synced snapshot (counts and sender IDs; never passwords or lists)."""
        return self._detail

    # ------------------------------------------------------------------ slots
    @Slot(str, str)
    def signIn(self, email, password):
        self._run("signin", lambda: self._auth.login(email, password))

    @Slot(str, str, str)
    def changePassword(self, email, password, new_password):
        self._run("password", lambda: self._auth.change_password(email, password, new_password))

    @Slot()
    def signOut(self):
        if self._auth is not None:
            self._auth.sign_out()
        self._session += 1
        self._signed_in = self._busy = False
        self._message = self._refresh_status = ""
        self.messageChanged.emit()
        self.refreshChanged.emit()
        self._users, self._requests, self._audit, self._summary, self._detail = [], [], [], {}, {}
        self._password_requests = []
        self.authChanged.emit()
        self.dataChanged.emit()
        self.detailChanged.emit()

    @Slot()
    def refresh(self):
        self._message = ""
        self.messageChanged.emit()
        self._run("load", self._load)

    @Slot(int)
    def openUser(self, user_id):
        self._run("detail", lambda: self._auth.get(f"/admin/users/{int(user_id)}/snapshot"))

    def _act(self, path, body=None, done="Done."):
        def work():
            result = self._auth.post(path, body)
            self._done_text = done.format(**result) if isinstance(result, dict) else done
            return self._load()
        self._message = ""
        self.messageChanged.emit()
        self._run("act", work)

    @Slot(int)
    def approveUser(self, user_id):
        self._act(f"/admin/users/{user_id}/approve")

    @Slot(int)
    def rejectUser(self, user_id):
        self.rejectUserWithReason(user_id, "")

    @Slot(int, str)
    def rejectUserWithReason(self, user_id, reason):
        self._act(f"/admin/users/{user_id}/reject", {"reason": reason.strip()[:300]})

    @Slot(int)
    def pauseUser(self, user_id):
        self._act(f"/admin/users/{user_id}/pause")

    @Slot(int)
    def resumeUser(self, user_id):
        self._act(f"/admin/users/{user_id}/resume")

    @Slot(int)
    def removeUser(self, user_id):
        self.removeUserWithReason(user_id, "")

    @Slot(int, str)
    def removeUserWithReason(self, user_id, reason):
        self._act(f"/admin/users/{user_id}/remove", {"reason": reason.strip()[:300]})

    @Slot()
    def pauseAll(self):
        """Graceful pause of every approved user (running automations finish first). Confirmed in the UI."""
        self._act("/admin/users/pause-all", done="Paused {changed} user(s). Running automations finish first.")

    @Slot()
    def resumeAll(self):
        self._act("/admin/users/resume-all", done="Resumed {changed} paused user(s).")

    @Slot(int)
    def reinstateUser(self, user_id):
        self._act(f"/admin/users/{user_id}/reinstate")

    @Slot(int)
    def revokeDevice(self, user_id):
        self._act(f"/admin/users/{user_id}/revoke-device")

    @Slot(int)
    def resetPassword(self, user_id):
        self._act(f"/admin/users/{user_id}/reset-password",
                  done="Temporary password for {email}: {temporary_password}  Give it to them privately. It is shown "
                       "only once, and they must choose a new password before they can sign in.")

    @Slot(int, str)
    def approvePassword(self, user_id, requested_at):
        self._act(f"/admin/users/{user_id}/approve-password", {"requested_at": requested_at},
                  done="{email} now signs in with the new password.")

    @Slot(int, str)
    def rejectPassword(self, user_id, requested_at):
        self._act(f"/admin/users/{user_id}/reject-password", {"requested_at": requested_at},
                  done="Request rejected. {email} keeps the current password.")

    @Slot(int)
    def approveTransfer(self, request_id):
        self._act(f"/admin/device-requests/{request_id}/approve")

    @Slot(int)
    def denyTransfer(self, request_id):
        self._act(f"/admin/device-requests/{request_id}/deny")
