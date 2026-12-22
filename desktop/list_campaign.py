"""Session-only selection shared by the two desktop list pages."""

from PySide6.QtCore import QObject, Signal, Slot

from desktop import recipient_admin, sender_admin
from desktop.workspace_manager import campaign_paths


class ListCampaign(QObject):
    changed = Signal()

    def __init__(self, root_provider):
        super().__init__()
        self.root_provider = root_provider
        self.root = None
        self.names = []
        self.name = self.preferred = ""

    @Slot()
    def clear(self):
        self.root = None
        self.names = []
        self.name = self.preferred = ""
        self.changed.emit()

    def refresh(self):
        root = self.root_provider()
        files = sender_admin.LIST_NAMES + recipient_admin.LIST_NAMES
        names = [name for name, p in campaign_paths(root).items() if any((p / f).is_file() for f in files)]
        name = self.name if root == self.root and self.name in names else self.preferred
        if name not in names:
            name = names[0] if names else ""
        if (root, names, name) != (self.root, self.names, self.name):
            self.root, self.names, self.name = root, names, name
            self.changed.emit()

    def select(self, name):
        if name not in self.names or self.root_provider() != self.root:
            return False
        if name != self.name:
            self.name = name
            self.changed.emit()
        return True

    def folder(self):
        if self.name and self.root and self.root_provider() == self.root:
            return campaign_paths(self.root).get(self.name)
