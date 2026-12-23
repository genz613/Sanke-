"""QML-facing bridge: one QObject that the UI binds to.

Worker threads (engine, auth) never touch Qt objects except to emit a payload-free
signal: events go through a thread-safe queue and the GUI thread drains it. (Queued
signals carrying Python objects across threads crashed the test process.)
"""

import queue
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot

from desktop import workspace_snapshot
from desktop.auth_client import AuthError
from desktop.browser_test_engine import make_browser_test_runner
from desktop.consent import verify_consent
from desktop.engine_controller import EngineBusy, EngineController, EngineState, StartRefused
from desktop.schedules_bridge import schedule_problem
from desktop.simulated_engine import make_simulated_runner
from desktop.workspace_manager import WorkspaceError, WorkspaceManager
from desktop.workspace_setup import FAILED_FOLDER, KINDS, SetupError, check, import_file, is_temporary, rename_campaign

_LABELS = {
    EngineState.IDLE: "Idle", EngineState.RUNNING: "Running", EngineState.PAUSED: "Paused",
    EngineState.STOPPING: "Stopping…", EngineState.FINISHED: "Finished",
    EngineState.STOPPED: "Stopped", EngineState.ERROR: "Error",
}
_MAX_LOG = 2000
_BUSY = (EngineState.RUNNING, EngineState.PAUSED, EngineState.STOPPING)
_DONE = (EngineState.FINISHED, EngineState.STOPPED, EngineState.ERROR)
PAUSED_TEXT = "Account Paused by Administrator"
_RETRY_AFTER = (2, 10)                           # seconds, when the server cannot be reached


def _send_snapshot(root, auth, then=None):
    try:
        body = workspace_snapshot.payload(workspace_snapshot.build(root), datetime.now().astimezone().isoformat())
        for delay in (*_RETRY_AFTER, None):
            try:
                auth.post("/stats/snapshot", body)
                break
            except AuthError as exc:
                if delay is None or 0 < exc.status < 500:         # refused: sending it again will not help
                    raise
            time.sleep(delay)
    except Exception:                            # noqa: BLE001 never blocks the app; the next sign-in retries
        pass
    if then is not None:
        then()


class AppBridge(QObject):
    stateChanged = Signal()
    logChanged = Signal()
    workspacesChanged = Signal()
    modeChanged = Signal()
    messageChanged = Signal()
    authChanged = Signal()
    setupChanged = Signal()
    _wake = Signal()
    checkChanged = Signal()

    def __init__(self, workspace_root, key_path=None, allow_live=False, auth=None, recheck_ms=60000, locator=None,
                 parent=None, browser_test=False):
        super().__init__(parent)
        self._root = Path(workspace_root)
        self._campaign = ""
        self._key_path = key_path            # seals consent records; None = live runs are always refused
        self._allow_live = allow_live        # account workspace layout, and live mode may be selected
        self._browser_test = browser_test   # Test mode drives a real Firefox on a local page
        self._auth = auth                    # None = server not configured: nothing can start
        self._signed_in = False
        self._auth_busy = self._checking = False
        self._starting = False               # the server is being asked whether this account may start
        self._session = 0                    # changes at every sign-in and sign-out; late replies are dropped
        self._held = 0
        self._auth_message = ""
        self._auth_ok = False
        self._account_paused = False         # the login screen shows the administrator-pause banner
        self._admin_paused = False           # paused while a run was going: sign out once it ends
        self._synced = False                 # the dashboard snapshot is sent once per sign-in
        self._locator = locator              # None = no per-user workspace check (workspace_root is used as is)
        self._owner = self._pending_email = self._log_owner = ""
        self._pending = False                # sign-in refused: computer or account awaits approval
        self._ws_ready = locator is None
        self._setup_mode = "first"
        self._setup_campaign = ""
        self._setup_message = ""
        self._setup_error = False
        self._imported = {}
        self._needed = set()
        self._mode = "test"
        self._log = []
        self._message = ""
        self._workspaces = []
        self._manager = WorkspaceManager(self._root)
        self._engine = self._build_engine()
        self._check, self._check_message = None, ""
        self._checks_dir = Path(workspace_root).parent / "checks"   # next to the app, never in a workspace
        self._events = queue.SimpleQueue()
        self._wake.connect(self._drain)
        # While pausing/stopping, how many workers have reached a safe point changes silently.
        self._poll = QTimer(self)
        self._poll.setInterval(400)
        self._poll.timeout.connect(self._poll_tick)
        self._poll.start()
        self._recheck = QTimer(self)
        self._recheck.setInterval(recheck_ms)
        self._recheck.timeout.connect(self._recheck_tick)
        self._recheck.start()
        self.refreshWorkspaces()

    # ------------------------------------------------------------ engine wiring
    def _build_engine(self):
        if self._mode == "live":
            engine = EngineController(runner=self._run_live, start_guard=self._live_guard)
        elif self._browser_test:
            engine = EngineController(runner=make_browser_test_runner(), start_guard=self._firefox_guard)
        else:
            engine = EngineController(runner=make_simulated_runner())
        engine.subscribe(lambda kind, value: self._post(kind, value))
        return engine

    @staticmethod
    def _firefox_guard():
        from desktop.outlook_check import FirefoxMissing, require_firefox
        try:
            require_firefox()
        except FirefoxMissing as exc:
            raise StartRefused(str(exc)) from None

    def _run_live(self, retry_verified=False):
        from mail_engine.desktop_entry import main
        from mail_engine.failed_checker import capture_failure, get_failed_checker

        # All browser workers use this same checker until the CLI has joined them.
        checker = get_failed_checker()
        previous_root = checker.root
        checker.root = self._root / FAILED_FOLDER
        try:
            main(retry_verified=retry_verified, campaign=self._campaign)
        except Exception as exc:
            # A run-level error may have no live browser. Still retain the failure details.
            capture_failure(None, stage="automation", operation="desktop live run", exception=exc)
            raise
        finally:
            checker.root = previous_root

    def _live_guard(self):
        """Start only with the signed-in account's complete, persistent workspace."""
        if not self._signed_in:
            raise StartRefused("Live run blocked: not signed in.")
        if not self._locator or not self._locator.owns(self._root, self._owner, self._campaign):
            raise StartRefused("Live run blocked: sign in again to verify your workspace.")
        if not self._ws_ready or not check(self._root).ready:
            self._check_workspace()
            raise StartRefused("Live run blocked: the workspace is missing required files.")
        if is_temporary(self._root) and not self._locator._allow_temp:
            raise StartRefused("Live run blocked: the workspace is in a temporary folder.")
        problem = schedule_problem(self._campaign, datetime.now().strftime("%A"))
        if problem:
            raise StartRefused("Live run blocked: " + problem)
        ok, reasons = verify_consent(self._root, self._key_path) if self._key_path else (False, ["not set up"])
        if not ok:
            raise StartRefused("Live run blocked, recipient consent is not verified: " + "; ".join(reasons) + ".")
        self._firefox_guard()
        self._bind_engine_root()

    def _bind_engine_root(self):
        """Hand the authorized root to the engine (path only; the engine reads the files itself)."""
        if self._locator is not None:
            from mail_engine.config import config as engine_config
            engine_config.set_workspace_root(str(self._root))

    def _poll_tick(self):
        held = self._engine.paused_workers if self._engine.state in (EngineState.PAUSED, EngineState.STOPPING) else 0
        if held != self._held:
            self._held = held
            self.stateChanged.emit()

    # ------------------------------------------------------------------ authentication
    def _run_in_thread(self, action, work):
        session = self._session

        def run():
            try:
                work()
                err = None
            except AuthError as exc:
                err = exc
            self._post("auth", (action, err, session))
        threading.Thread(target=run, daemon=True).start()

    def _auth_task(self, action, work):
        if self._auth is None:
            self._auth_message = "The authorization server is not configured on this computer."
            self.authChanged.emit()
            return
        if self._auth_busy:
            return
        self._auth_busy, self._auth_message, self._auth_ok = True, "", False
        self.authChanged.emit()
        self._run_in_thread(action, work)

    def _recheck_tick(self):
        # Emergency revocation check: only while a run is going. Idle, the app makes no server calls.
        if self._signed_in and not self._checking and self._engine.state in _BUSY:
            self._checking = True
            self._run_in_thread("check", self._auth.check)

    def _end_session(self):
        self._session += 1
        self._signed_in = self._starting = self._checking = False

    def _sign_out_because(self, message, paused=False):
        self._end_session()
        self._ws_ready = self._locator is None
        self._auth.sign_out()
        self._auth_message, self._auth_ok, self._account_paused = message, False, paused
        self.setupChanged.emit()
        self.authChanged.emit()
        self.stateChanged.emit()

    def _on_auth_result(self, action, err, session=None):
        if session is not None and session != self._session:
            return                                               # the reply belongs to a session that has ended
        if action == "start":
            self._starting = False
            self.stateChanged.emit()
            if err is None:
                self._begin_run()
                return
            if err.status not in (401, 403):
                self._set_message("The authorization server could not be reached: " + str(err))
                return
        if action in ("check", "runend", "start"):
            self._checking = self._checking and action != "check"
            if not self._signed_in or err is None or err.status not in (401, 403):
                return                                           # still allowed; network trouble is ignored
            if err.code == "account_paused":
                if self._engine.state in _BUSY:                  # normal pause: the run finishes first
                    if not self._admin_paused:
                        self._admin_paused = True
                        self._set_message(PAUSED_TEXT + ": the current run will finish, then you will be "
                                          "signed out.")
                    return
                self._sign_out_because(PAUSED_TEXT, paused=True)
                return
            self._engine.stop()                                  # removed, withdrawn or expired: stop at once
            self._sign_out_because(str(err) if err.code == "token_expired" else "Access was withdrawn: " + str(err))
            return
        self._auth_busy = False
        if err is not None:
            self._auth_message = str(err)
            if action == "signin" and err.code in ("device_not_approved", "pending_approval"):
                self._pending = True
            self._account_paused = err.code == "account_paused"
        elif action == "signin":
            self._session += 1
            if self._pending_email != self._log_owner:           # never show one user's log to the next
                self._log.clear()
                self.logChanged.emit()
                self._set_message("")
            self._log_owner = self._pending_email
            self._signed_in, self._auth_message, self._pending = True, "", False
            self._account_paused = self._admin_paused = self._synced = False
            self._owner = self._pending_email
            self._check_workspace()
            self._sync_snapshot()
        elif action == "password":
            self._auth_ok, self._auth_message = True, self._auth.notice
        else:
            self._auth_ok = True
            self._auth_message = ("Request received. If this e-mail is not already registered, it now waits under "
                                  "Approvals until an administrator approves it. An address that already has an "
                                  "account (including an administrator account) is never registered a second time.")
        self.authChanged.emit()
        self.setupChanged.emit()

    def _post(self, kind, value):                      # any thread
        self._events.put((kind, value))
        self._wake.emit()

    @Slot()
    def _drain(self):                                  # GUI thread
        while True:
            try:
                kind, value = self._events.get_nowait()
            except queue.Empty:
                return
            self._on_incoming(kind, value)

    def _on_incoming(self, kind, value):
        if kind == "auth":
            self._on_auth_result(*value)
        elif kind == "snapshot":                         # paused at the end of a run: save results, then sign out
            self._sync_snapshot(then=value)
        elif kind == "check":
            if value is EngineState.ERROR:
                self._check_message = f"Outlook check stopped with an error: {self._check.error}"
            elif value in _DONE:
                self._check_message = "Outlook check finished. The results are in the log."
            self.checkChanged.emit()
        elif kind == "log":
            self._log.append(value)
            del self._log[:-_MAX_LOG]
            self.logChanged.emit()
        else:
            if value is EngineState.ERROR:
                self._set_message(f"Engine error: {self._engine.error}")
            if value in _DONE:
                self._after_run()
            self.stateChanged.emit()

    # ------------------------------------------------------------ dashboard snapshot
    def _sync_snapshot(self, then=None):
        """Send the locally saved dashboard figures once per sign-in (counts and sender IDs only)."""
        if self._auth is None or not self._signed_in or not self._ws_ready or (self._synced and then is None):
            return
        self._synced = True
        # The thread holds no reference to this QObject unless it must report back: a bridge released
        # while a worker still held it was destroyed on that worker thread (Qt crash).
        session = self._session
        post = (lambda: self._post("auth", ("runend", then, session))) if then is not None else None
        threading.Thread(target=_send_snapshot, args=(self._root, self._auth, post), daemon=True).start()

    def _after_run(self):
        """A run ended: ask the server once whether the account is still allowed (and send results if paused)."""
        if self._auth is None or not self._signed_in:
            return
        auth, session = self._auth, self._session

        def run():
            try:
                status = auth.get("/auth/status").get("status")
            except AuthError as exc:
                self._post("auth", ("runend", exc, session))
                return
            except Exception:                    # noqa: BLE001 server unreachable: the next start checks again
                return
            if status == "paused":
                self._post("snapshot", AuthError("account_paused", PAUSED_TEXT, 403))
            else:
                self._post("auth", ("runend", None, session))
        threading.Thread(target=run, daemon=True).start()

    def _set_message(self, text):
        self._message = text
        self.messageChanged.emit()

    # --------------------------------------------------------------- properties
    @Property(bool, notify=authChanged)
    def signedIn(self):
        return self._signed_in

    @Property(bool, constant=True)
    def authConfigured(self):
        return self._auth is not None

    @Property(bool, notify=authChanged)
    def authBusy(self):
        return self._auth_busy

    @Property(str, notify=authChanged)
    def authMessage(self):
        return self._auth_message

    @Property(bool, notify=authChanged)
    def accountPaused(self):
        return self._account_paused

    @Property(bool, notify=authChanged)
    def authMessageOk(self):                         # True: neutral/positive notice, False: error
        return self._auth_ok

    @Property(str, notify=setupChanged)
    def stage(self):
        """login | pending | setup | dashboard. Only "dashboard" shows the main app."""
        if not self._signed_in:
            return "pending" if self._pending else "login"
        return "dashboard" if self._ws_ready else "setup"

    @Property(str, notify=setupChanged)
    def workspaceRoot(self):
        return str(self._root)

    @property
    def schedule_campaign(self):
        if self.stage != "dashboard":
            return ""
        if not self._allow_live:
            return self.userName
        if self._locator and self._locator.owns(self._root, self._owner, self._campaign):
            return self._campaign
        return ""

    @Property(str, notify=setupChanged)
    def setupMode(self):
        return self._setup_mode

    @Property(str, notify=setupChanged)
    def setupCampaign(self):
        return self._setup_campaign

    @Property(str, notify=setupChanged)
    def setupMessage(self):
        return self._setup_message

    @Property(bool, notify=setupChanged)
    def setupMessageError(self):
        return self._setup_error

    @Property("QVariantList", notify=setupChanged)
    def setupSteps(self):
        """Wizard steps: every input on first setup, only the missing ones afterwards."""
        if not self._setup_campaign:
            return []
        camp = self._root if self._allow_live else self._root / self._setup_campaign
        missing = set(check(self._root).missing.get(self._setup_campaign, ()))
        steps = []
        for kind, (label, required, exts) in KINDS.items():
            present = (kind not in missing) if required else any((camp / "Attachments").glob("*"))
            if self._setup_mode == "missing" and kind not in self._needed:
                continue
            steps.append({"kind": kind, "label": label, "required": required, "present": present,
                          "types": ", ".join(exts) if exts else "any file",
                          "filters": [f"{label} ({' '.join('*' + e for e in exts)})"] if exts else ["All files (*)"],
                          "imported": ", ".join(self._imported.get(kind, []))})
        return steps

    @Property(str, notify=authChanged)
    def userName(self):
        return self._auth.user_name if self._auth is not None and self._signed_in else ""

    @Property(str, notify=stateChanged)
    def state(self):
        return self._engine.state.value

    @Property(str, notify=stateChanged)
    def stateLabel(self):
        return _LABELS[self._engine.state]

    @Property(bool, notify=stateChanged)
    def canStart(self):
        return not self._starting and self._engine.state in (EngineState.IDLE, EngineState.FINISHED,
                                                              EngineState.STOPPED, EngineState.ERROR)

    @Property(bool, notify=stateChanged)
    def canPause(self):
        return self._engine.state is EngineState.RUNNING

    @Property(bool, notify=stateChanged)
    def canResume(self):
        return self._engine.state is EngineState.PAUSED

    @Property(bool, notify=stateChanged)
    def canStop(self):
        return self._engine.state in (EngineState.RUNNING, EngineState.PAUSED)

    @Property(int, notify=stateChanged)
    def pausedWorkers(self):
        return self._engine.paused_workers

    @Property(str, notify=modeChanged)
    def mode(self):
        return self._mode

    @Property(bool, constant=True)
    def liveAllowed(self):
        return self._allow_live

    @Property(str, notify=logChanged)
    def logText(self):
        return "\n".join(self._log)

    @Property(str, notify=messageChanged)
    def message(self):
        return self._message

    @Property("QVariantList", notify=workspacesChanged)
    def workspaces(self):
        return self._workspaces

    @Property(int, notify=workspacesChanged)
    def readyCount(self):
        return sum(1 for w in self._workspaces if w["ready"])

    # -------------------------------------------------------------------- slots
    @Slot(str)
    def setMode(self, mode):
        if self._engine.state in _BUSY or self._starting:
            self._set_message("Stop the current run before changing mode.")
            return
        if mode == "live" and not self._allow_live:
            self._set_message("Live sending is disabled in this build.")
            return
        if mode not in ("test", "live"):
            return
        self._mode = mode
        self._engine = self._build_engine()
        self._set_message("")
        self.modeChanged.emit()
        self.stateChanged.emit()

    @Slot(str, str)
    def signIn(self, email, password):
        if self._engine.state in _BUSY:                          # a withdrawn run still reaching its safe point
            self._auth_message, self._auth_ok = "The previous run is still stopping. Try again in a moment.", False
            self.authChanged.emit()
            return
        self._account_paused = False
        self._pending_email = email.strip().lower()
        self._auth_task("signin", lambda: self._auth.login(email, password))

    @Slot()
    def leavePending(self):
        self._pending, self._auth_message = False, ""
        self.authChanged.emit()
        self.setupChanged.emit()

    # ----------------------------------------------------------- workspace setup
    def _setup_note(self, text, error=False):
        self._setup_message, self._setup_error = text, error
        self.setupChanged.emit()

    def _check_workspace(self):
        """After sign-in: find/create this user's root and decide between the wizard and the dashboard."""
        if self._locator is None:
            return
        try:
            if self._allow_live:
                self._campaign = " ".join(self.userName.split())
                status = self._locator.account_status(self._owner, self._campaign)
            else:
                status = self._locator.status(self._owner)
        except (ValueError, OSError) as exc:
            self._ws_ready, self._setup_campaign = False, ""
            self._setup_note(f"The workspace could not be prepared: {exc}", True)
            return
        self._use_root(status.root)
        first = status.created or self._locator.configured_root(self._owner) is None
        self._open_setup_or_finish(status, "first" if first else "missing")

    def _use_root(self, root):
        self._root = Path(root)
        self._manager = WorkspaceManager(self._root)
        self.refreshWorkspaces()

    def _open_setup_or_finish(self, status, mode):
        if not status.campaigns:                     # someone removed every campaign folder meanwhile
            self._check_workspace()
            return
        if status.ready:
            self._locator.save(self._owner, status.root)
            self._bind_engine_root()
            self._ws_ready, self._setup_campaign, self._setup_message = True, "", ""
            self.setupChanged.emit()
            self._sync_snapshot()
            return
        self._ws_ready = False
        self._setup_mode = mode
        self._imported = {}
        missing = status.missing
        self._setup_campaign = next(iter(missing)) if missing else status.campaigns[0][0]
        self._needed = set(missing.get(self._setup_campaign, ()))
        self._setup_note("")

    @Slot(str, "QVariantList")
    def importFiles(self, kind, urls):
        if self.stage != "setup" or not self._setup_campaign:
            return
        if self._allow_live and not self._locator.owns(self._root, self._owner, self._campaign):
            self._setup_note("Sign in again to verify your workspace.", True)
            return
        done, errors = [], []
        for u in urls:
            url = u if isinstance(u, QUrl) else QUrl(str(u))
            path = url.toLocalFile() if url.isLocalFile() else str(u)
            try:
                folder = self._root if self._allow_live else self._root / self._setup_campaign
                dest = import_file(folder, kind, path)
                done.append(dest.name)
            except (SetupError, OSError) as exc:
                errors.append(str(exc))
        self._imported.setdefault(kind, []).extend(done)
        text = (f"Imported {len(done)} file(s). " if done else "") + " ".join(errors)
        self._setup_note(text.strip(), bool(errors))
        self.refreshWorkspaces()

    @Slot(str)
    def renameSetupCampaign(self, name):
        name = name.strip()
        if self._allow_live or self._setup_mode != "first" or name == self._setup_campaign:
            return
        try:
            rename_campaign(self._root, self._setup_campaign, name)
            self._setup_campaign = name
            self._setup_note(f"Campaign renamed to '{name}'.")
        except (SetupError, OSError) as exc:
            self._setup_note(str(exc), True)
        self.refreshWorkspaces()

    @Slot()
    def finishSetup(self):
        """Re-validate everything; save the configuration and open the dashboard only when complete."""
        if self.stage != "setup" or self._locator is None:
            return
        if not self._setup_campaign:                 # the root itself could not be prepared: retry that
            self._check_workspace()
            return
        if self._allow_live and not self._locator.owns(self._root, self._owner, self._campaign):
            self._setup_note("Sign in again to verify your workspace.", True)
            return
        try:
            status = check(self._root)
        except OSError as exc:
            self._setup_note(str(exc), True)
            return
        if status.ready:
            self._open_setup_or_finish(status, "missing")
            return
        names = "; ".join(f"{c}: {', '.join(KINDS[k][0] for k in ks)}" for c, ks in status.missing.items())
        if self._setup_campaign in status.missing:
            self._needed = set(status.missing[self._setup_campaign])
            self._setup_note("Still missing — " + names, True)
        else:
            self._open_setup_or_finish(status, "missing")
            self._setup_note("This campaign is complete. Another campaign needs files — " + names, True)

    @Slot()
    def recheckWorkspace(self):
        if self._signed_in:
            self._check_workspace()

    @Slot(str, str, str)
    def register(self, email, full_name, password):
        self._auth_task("register", lambda: self._auth.register(email, full_name, password))

    @Slot(str, str, str)
    def changePassword(self, email, password, new_password):
        self._auth_task("password", lambda: self._auth.change_password(email, password, new_password))

    @Slot()
    def signOut(self):
        if self._engine.state in _BUSY or self.checkRunning:
            self._set_message("Stop the current run before signing out.")
            return
        if self._auth is not None:
            self._auth.sign_out()
        self._end_session()
        self._ws_ready = self._locator is None
        self.authChanged.emit()
        self.setupChanged.emit()
        self.stateChanged.emit()

    @Slot()
    def start(self):
        if not self._signed_in:
            self._set_message("Sign in first.")
            return
        if self.checkRunning:
            self._set_message("Stop the Outlook check before starting automation.")
            return
        if self._engine.state in _BUSY or self._starting:
            return
        self._starting = True
        self._set_message("")
        self.stateChanged.emit()
        self._run_in_thread("start", self._auth.check)   # one call: a paused or removed account cannot start

    def _begin_run(self):
        if self.checkRunning:
            self._set_message("Stop the Outlook check before starting automation.")
            return
        try:
            self._log.clear()
            self.logChanged.emit()
            self._set_message("")
            self._engine.start()
        except (StartRefused, EngineBusy, OSError) as exc:
            self._set_message(str(exc))

    # ------------------------------------------------------------ Outlook check (no sending)
    @Property(bool, notify=checkChanged)
    def checkRunning(self):
        return self._check is not None and self._check.state in _BUSY

    @Property(str, notify=checkChanged)
    def checkMessage(self):
        return self._check_message

    @Slot(str, str, bool, result=bool)
    def startOutlookCheck(self, email, password, owned):
        """Sign one owned account in, save a synthetic draft, never send. The password stays in memory only."""
        from desktop.outlook_check import FirefoxMissing, require_firefox, run_outlook_check
        from mail_engine.automation.run_control import RunControl

        def refuse(text):
            self._check_message = text
            self.checkChanged.emit()
            return False

        email = email.strip()
        if not self._signed_in:
            return refuse("Sign in first.")
        if "@" not in email or not password:
            return refuse("Enter the test account's e-mail and password.")
        if not owned:
            return refuse("Tick the box to confirm this is your own test account.")
        if self._engine.state in _BUSY or self._starting or self.checkRunning:
            return refuse("Stop the running automation first.")
        try:
            require_firefox()
        except FirefoxMissing as exc:
            return refuse(str(exc))
        control, root = RunControl(), self._checks_dir
        self._check = EngineController(
            runner=lambda **_: run_outlook_check(email, password, root, control=control), control=control)
        self._check.subscribe(lambda kind, value: self._post("log" if kind == "log" else "check", value))
        self._log.clear()
        self.logChanged.emit()
        self._check_message = "Outlook check running: watch the Firefox window and the log."
        self._check.start()
        self.checkChanged.emit()
        return True

    @Slot()
    def stopOutlookCheck(self):
        if self._check is not None:
            self._check.stop()

    @Slot()
    def pause(self):
        self._engine.pause()

    @Slot()
    def resume(self):
        self._engine.resume()

    @Slot()
    def stop(self):
        self._engine.stop()

    @Slot()
    def refreshWorkspaces(self):
        self._workspaces = [
            {"name": w.name, "ready": w.ready, "problems": "; ".join(w.problems),
             "bodies": w.body_files, "subjects": w.subject_files,
             "modified": w.modified}
            for w in self._manager.list()]
        self.workspacesChanged.emit()

    @Slot(str)
    def createWorkspace(self, name):
        if self._allow_live:
            return
        try:
            self._manager.create(name.strip())
            self._set_message(f"Created workspace '{name.strip()}'.")
        except (WorkspaceError, OSError) as exc:
            self._set_message(str(exc))
        self.refreshWorkspaces()

