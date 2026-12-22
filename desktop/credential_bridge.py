"""Local sender password reveal / copy for manual checking (Automation.exe only).

- Masked by default. Revealing or copying needs the signed-in user's own account password again
  (checked by the server; only that password travels). Access then stays open for 2 minutes.
- The sender password is read from the campaign's own sender list on this computer. It is never sent,
  logged or stored anywhere new; a copied password is cleared from the clipboard after 30 seconds.
"""

import time

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from desktop import sender_admin
from desktop.auth_client import AuthError
from desktop.workspace_manager import campaign_paths

UNLOCK_SECONDS = 120
CLIPBOARD_SECONDS = 30


def _system_clipboard():
    from PySide6.QtGui import QGuiApplication
    app = QGuiApplication.instance()
    return app.clipboard() if isinstance(app, QGuiApplication) else None


class CredentialBridge(QObject):
    changed = Signal()

    def __init__(self, root_provider, confirm, clipboard=None, clock=time.monotonic, parent=None):
        super().__init__(parent)
        self._root_provider = root_provider      # signed-in workspace root, or "" when none
        self._confirm = confirm                  # confirm(password): raises AuthError when refused
        self._clipboard = clipboard
        self._clock = clock
        self._until = 0.0
        self._message = ""
        self._relock = QTimer(self)
        self._relock.setSingleShot(True)
        self._relock.timeout.connect(self.lock)

    def _board(self):
        return self._clipboard or _system_clipboard()

    @Property(bool, notify=changed)
    def unlocked(self):
        return self._clock() < self._until

    @Property(str, notify=changed)
    def message(self):
        return self._message

    def _note(self, text):
        self._message = text
        self.changed.emit()

    @Slot(str, result=bool)
    def unlock(self, password):
        if not self._root_provider():
            self._note("Sign in first.")
            return False
        try:
            self._confirm(password)
        except AuthError as exc:
            self._note(str(exc))
            return False
        self._until = self._clock() + UNLOCK_SECONDS
        self._relock.start(UNLOCK_SECONDS * 1000)
        self._note("")
        return True

    @Slot()
    def lock(self):
        self._until = 0.0
        self._relock.stop()
        self.changed.emit()

    def _campaign_dir(self, campaign):
        root = self._root_provider()
        folder = campaign_paths(root).get(campaign)
        if folder is None:
            raise sender_admin.SenderAdminError("Unknown campaign.")
        return folder

    @Slot(str, str, result=str)
    def reveal(self, campaign, email):
        if not self.unlocked:
            self._note("Confirm your account password first.")
            return ""
        try:
            return sender_admin.sender_password(self._campaign_dir(campaign), email)
        except (sender_admin.SenderAdminError, OSError, ValueError) as exc:
            self._note(str(exc))
            return ""

    @Slot(str, str, result=bool)
    def copyPassword(self, campaign, email):
        secret = self.reveal(campaign, email)
        board = self._board()
        if not secret or board is None:
            return False
        board.setText(secret)

        def clear():                             # unless the user has copied something else meanwhile
            if board.text() == secret:
                board.setText("")
        QTimer.singleShot(CLIPBOARD_SECONDS * 1000, self, clear)
        self._note(f"Password copied. It is cleared from the clipboard in {CLIPBOARD_SECONDS} seconds.")
        return True

    @Slot(str)
    def copyText(self, text):
        board = self._board()
        if board is not None:
            board.setText(text)
