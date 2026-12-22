import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Sender accounts of one campaign. Changes go through the campaign's sender list (with a backup) or the
// engine's active flag; saved passwords can only be revealed after confirmation.
Item {
    id: page
    required property var theme
    readonly property var activeStates: ["new", "ready", "completed", "limit_reached", "blocked", "need_verification", "failed"]
    readonly property var listed: ["new", "ready", "completed", "limit_reached", "blocked", "need_verification", "failed", "paused"]

    Connections {
        target: senders
        function onSelectionChanged() {
            history.close()
            history.dataSet = ({})
            search.clear()
            filterBox.currentIndex = 0
            addPopup.close()
            editPopup.close()
            removePopup.close()
            addEmail.clear()
            editEmail.clear()
            addPassword.text = ""
            editPassword.text = ""
        }
    }

    component Field: TextField {
        Layout.fillWidth: true; implicitHeight: 38; font.family: page.theme.font; font.pixelSize: 13
        color: page.theme.text; placeholderTextColor: page.theme.muted
        background: Rectangle { radius: 8; color: "#FFFFFF"; border.color: parent.activeFocus ? page.theme.accent : page.theme.panelBorder }
    }
    component SecretField: PasswordField {
        Layout.fillWidth: true; implicitHeight: 38; font.family: page.theme.font; font.pixelSize: 13
        color: page.theme.text; placeholderTextColor: page.theme.muted
        background: Rectangle { radius: 8; color: "#FFFFFF"; border.color: parent.activeFocus ? page.theme.accent : page.theme.panelBorder }
    }

    ColumnLayout {
        anchors.fill: parent; spacing: 12

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Text { text: "Senders"; color: page.theme.text; font.bold: true; font.family: page.theme.font; font.pixelSize: 30 }
            Text { Layout.fillWidth: true; elide: Text.ElideMiddle; color: page.theme.muted
                   text: senders.fileName; font.family: page.theme.font }

            ComboBox {
                implicitWidth: 200; implicitHeight: 34; font.family: page.theme.font; font.pixelSize: 13
                enabled: senders.campaigns.length > 1; model: senders.campaigns
                currentIndex: senders.campaigns.indexOf(senders.campaign)
                onActivated: function (i) { senders.setCampaign(senders.campaigns[i]) }
            }
            ActionButton { objectName: "senderReport"; theme: page.theme; text: "Sender report"
                           implicitWidth: 125; implicitHeight: 34; enabled: senders.fileName.length > 0
                           onClicked: { history.dataSet = senders.recordedResults(); history.open() } }
            ActionButton { objectName: "addSender"; theme: page.theme; text: "Add sender"; implicitWidth: 110
                           implicitHeight: 34; enabled: senders.fileName.length > 0
                           onClicked: { addEmail.text = ""; addPassword.text = ""; addPopup.open() } }
        }

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Field { id: search; objectName: "senderSearch"; placeholderText: "Search by address"
                    onTextChanged: senders.setSearch(text) }
            ComboBox {
                id: filterBox; implicitWidth: 230; implicitHeight: 38; font.family: page.theme.font; font.pixelSize: 13
                model: senders.filters; textRole: "label"
                displayText: model[currentIndex].label + " (" + senders.counts[model[currentIndex].key] + ")"
                onActivated: function (i) { senders.setFilter(senders.filters[i].key) }
            }
        }

        Rectangle {
            Layout.fillWidth: true; visible: senders.message.length > 0; implicitHeight: note.implicitHeight + 20
            radius: 10; color: senders.messageIsError ? "#FDECEC" : "#E8F7EF"
            border.color: senders.messageIsError ? page.theme.danger : page.theme.ok
            Text { id: note; anchors.fill: parent; anchors.margins: 10; wrapMode: Text.Wrap; text: senders.message
                   color: page.theme.text; font.family: page.theme.font; font.pixelSize: 13 }
        }

        AdminTable {
            objectName: "senderTable"
            Layout.fillWidth: true; Layout.fillHeight: true; theme: page.theme
            scrollWhenNarrow: true; listDetails: true
            emptyText: senders.campaign.length ? "No sender matches." : "No campaign has a sender list yet."
            columns: [{title: "Sender", key: "email", width: 0, numbered: true},
                      {title: "State", key: "state_label", width: 190}]
            rows: senders.rows
            actions: [{label: "Remove", op: "remove", tone: page.theme.danger, outline: true, show: page.listed},
                      {label: "Pause", op: "pause", tone: page.theme.warn, outline: true, show: page.activeStates},
                      {label: "Resume", op: "resume", tone: page.theme.ok, show: ["paused"]},
                      {label: "Edit", op: "edit", show: page.listed}]
            onAct: function (op, row) {
                if (op === "edit") editPopup.openFor(row.email)
                else if (op === "remove") { removePopup.email = row.email; removePopup.open() }
                else if (op === "pause") senders.pause(row.email)
                else if (op === "resume") senders.resume(row.email)
            }
        }

        Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted; font.family: page.theme.font
               font.pixelSize: 11
               text: "Changes are written to this campaign's sender list (a backup is saved in its backups folder first) "
                     + "and picked up by the next run. Nothing can be changed while the automation is running." }
    }

    Sheet {
        id: history
        objectName: "recordedResults"
        property var dataSet: ({})
        width: Math.min(980, page.width)
        height: Math.min(560, page.height)
        onClosed: dataSet = ({})
        ColumnLayout {
            anchors.fill: parent
            RowLayout {
                Layout.fillWidth: true
                Text { Layout.fillWidth: true; elide: Text.ElideRight; textFormat: Text.PlainText
                       text: "Sender report · " + senders.campaign; color: page.theme.text
                       font.bold: true; font.pixelSize: 20 }
                ActionButton { theme: page.theme; text: "Close"; onClicked: history.close() }
            }
            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
                   text: "Only dates still in the selected file are shown. Daily resets can remove earlier values." }
            AdminTable {
                Layout.fillWidth: true; Layout.fillHeight: true; theme: page.theme
                scrollWhenNarrow: true; listDetails: true; flexMinWidth: 240
                columns: history.dataSet.columns || []
                rows: history.dataSet.rows || []
                emptyText: "No dated sender results in this file."
            }
        }
    }

    component Sheet: Popup {
        anchors.centerIn: Overlay.overlay; modal: true; padding: 22; width: 440
        background: Rectangle { radius: 14; color: page.theme.panel; border.color: page.theme.panelBorder }
    }

    Sheet {
        id: addPopup; objectName: "addPopup"
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            Text { text: "Add sender account"; color: page.theme.text; font.bold: true; font.family: page.theme.font; font.pixelSize: 18 }
            Field { id: addEmail; placeholderText: "E-mail address" }
            SecretField { id: addPassword; placeholderText: "Password" }
            RowLayout {
                Layout.fillWidth: true; spacing: 8
                Item { Layout.fillWidth: true }
                ActionButton { theme: page.theme; text: "Cancel"; outline: true; implicitWidth: 90; implicitHeight: 34
                               onClicked: addPopup.close() }
                ActionButton { theme: page.theme; text: "Add"; implicitWidth: 90; implicitHeight: 34
                               enabled: addEmail.text.length > 0 && addPassword.text.length > 0
                               onClicked: { if (senders.add(addEmail.text, addPassword.text)) addPopup.close()
                                            addPassword.text = "" } }
            }
        }
    }

    Sheet {
        id: editPopup; objectName: "editSenderPopup"
        property string email: ""
        property string originalPassword: ""
        property bool confirming: false
        property string passwordMessage: ""
        readonly property string newEmail: editEmail.text.trim() === email ? "" : editEmail.text.trim()
        readonly property string newPassword: editPassword.text === originalPassword ? "" : editPassword.text

        function openFor(address) {
            email = address
            editEmail.text = address
            if (credentials.unlocked) loadPassword(false)
            open()
        }
        function loadPassword(show) {
            originalPassword = credentials.reveal(senders.campaign, email)
            editPassword.text = originalPassword
            editPassword.revealed = show && originalPassword.length > 0
            passwordMessage = originalPassword.length ? "" : credentials.message
        }
        function confirmPassword() {
            if (credentials.unlock(confirmField.text)) {
                confirming = false
                confirmField.clear()
                confirmField.revealed = false
                loadPassword(true)
            } else {
                passwordMessage = credentials.message
            }
        }
        onClosed: {
            email = ""
            editEmail.clear()
            originalPassword = ""
            editPassword.clear()
            editPassword.revealed = false
            confirmField.clear()
            confirmField.revealed = false
            confirming = false
            passwordMessage = ""
        }
        Connections {
            target: credentials
            function onChanged() {
                if (!credentials.unlocked && editPopup.originalPassword.length) {
                    editPopup.originalPassword = ""
                    editPassword.clear()
                    editPassword.revealed = false
                }
            }
        }
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            Text { text: "Edit " + editPopup.email; color: page.theme.text; font.bold: true; font.family: page.theme.font
                   font.pixelSize: 18; elide: Text.ElideMiddle; Layout.fillWidth: true }
            Text { text: "Edit the address or replace the saved password. Changing the address starts a new account history."
                   wrapMode: Text.Wrap; Layout.fillWidth: true; color: page.theme.muted; font.family: page.theme.font; font.pixelSize: 12 }
            Field { id: editEmail; objectName: "editSenderEmail"; placeholderText: "E-mail address" }
            SecretField {
                id: editPassword; objectName: "editSenderPassword"
                placeholderText: "••••••••  Keep existing password"
                revealAllowed: text.length > 0
                onRevealRequested: {
                    if (credentials.unlocked) editPopup.loadPassword(true)
                    else {
                        editPopup.confirming = true
                        confirmField.forceActiveFocus()
                    }
                }
            }
            RowLayout {
                Layout.fillWidth: true; visible: editPopup.confirming
                SecretField { id: confirmField; objectName: "editSenderConfirmPassword"; placeholderText: "Your account password"
                              onAccepted: editPopup.confirmPassword() }
                ActionButton { theme: page.theme; text: "Confirm"; implicitWidth: 90; implicitHeight: 34
                               enabled: confirmField.text.length > 0; onClicked: editPopup.confirmPassword() }
            }
            Text { visible: editPopup.passwordMessage.length > 0; text: editPopup.passwordMessage
                   wrapMode: Text.Wrap; Layout.fillWidth: true; color: page.theme.danger; font.pixelSize: 12 }
            RowLayout {
                Layout.fillWidth: true; spacing: 8
                Item { Layout.fillWidth: true }
                ActionButton { theme: page.theme; text: "Cancel"; outline: true; implicitWidth: 90; implicitHeight: 34
                               onClicked: editPopup.close() }
                ActionButton { objectName: "saveSenderEdit"; theme: page.theme; text: "Save"; implicitWidth: 90; implicitHeight: 34
                               enabled: editPopup.newEmail.length > 0 || editPopup.newPassword.length > 0
                               onClicked: { if (senders.edit(editPopup.email, editPopup.newEmail, editPopup.newPassword)) editPopup.close() } }
            }
        }
    }

    Sheet {
        id: removePopup; property string email: ""
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            Text { text: "Remove sender?"; color: page.theme.text; font.bold: true; font.family: page.theme.font; font.pixelSize: 18 }
            Text { text: removePopup.email + " will be removed from the sender list. Its send history stays in reports, "
                         + "and a backup of the list is kept."
                   wrapMode: Text.Wrap; Layout.fillWidth: true; color: page.theme.text; font.family: page.theme.font; font.pixelSize: 13 }
            RowLayout {
                Layout.fillWidth: true; spacing: 8
                Item { Layout.fillWidth: true }
                ActionButton { theme: page.theme; text: "Cancel"; outline: true; implicitWidth: 90; implicitHeight: 34
                               onClicked: removePopup.close() }
                ActionButton { theme: page.theme; text: "Remove"; tone: page.theme.danger; implicitWidth: 90; implicitHeight: 34
                               onClicked: { senders.remove(removePopup.email); removePopup.close() } }
            }
        }
    }
}
