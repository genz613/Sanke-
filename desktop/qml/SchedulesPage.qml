import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Item {
    id: page
    objectName: "schedulesPage"
    required property var theme
    readonly property bool idle: app.canStart && !app.checkRunning

    component Copy: Text {
        color: page.theme.text
        font.family: page.theme.font
        font.pixelSize: 13
        textFormat: Text.PlainText
        wrapMode: Text.Wrap
    }
    component LimitField: TextField {
        id: field
        Layout.fillWidth: true
        Layout.preferredWidth: 1
        implicitHeight: 38
        font.family: page.theme.font
        font.pixelSize: 14
        color: page.theme.text
        selectedTextColor: page.theme.invertText
        selectionColor: page.theme.accentDark
        validator: IntValidator { bottom: 1; top: 2147483647 }
        inputMethodHints: Qt.ImhDigitsOnly
        selectByMouse: true
        background: Rectangle {
            radius: 8
            color: page.theme.panel
            border.color: field.activeFocus ? page.theme.accent : page.theme.panelBorder
            border.width: field.activeFocus ? 2 : 1
        }
    }

    ColumnLayout {
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: 12

        RowLayout {
            Layout.fillWidth: true
            spacing: 12
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 4
                Copy {
                    text: "Sending schedule"
                    font.pixelSize: 30
                    font.bold: true
                    Layout.fillWidth: true
                }
                Copy {
                    text: schedules.folder.length > 0 ? "Workspace · " + app.userName : "Workspace sending limits"
                    color: page.theme.muted
                    Layout.fillWidth: true
                }
            }
            ActionButton {
                objectName: "reloadSchedule"
                theme: page.theme
                text: "Reload"
                outline: true
                implicitHeight: 36
                onClicked: schedules.refresh()
            }
        }

        AdminTable {
            id: scheduleTable
            objectName: "scheduleTable"
            Layout.fillWidth: true
            Layout.preferredHeight: 38 + 48 * Math.max(1, schedules.rows.length)
            theme: page.theme
            columns: [{title: "Day", key: "day", width: 0},
                      {title: "Daily recipient cap", key: "recipient_cap", width: Math.max(130, scheduleTable.width * 0.23)},
                      {title: "Max emails / day", key: "emails", width: Math.max(118, scheduleTable.width * 0.22)},
                      {title: "BCC per email", key: "bcc", width: Math.max(100, scheduleTable.width * 0.16)}]
            rows: schedules.rows
            actionsWidth: 82
            actions: page.idle ? [{label: "Edit", op: "edit", width: 76, outline: true}] : []
            emptyText: schedules.messageIsError ? "Schedule unavailable" : "No schedule configured for this workspace."
            onAct: function(op, row) {
                if (schedules.select(row.day)) editor.open()
            }
        }

        Copy {
            objectName: "scheduleMessage"
            Layout.fillWidth: true
            visible: text.length > 0 && !editor.visible
            color: page.idle && schedules.messageIsError ? page.theme.danger : page.theme.text
            text: page.idle ? schedules.message : "Stop the current run to edit the schedule."
        }
    }

    Popup {
        id: editor
        objectName: "scheduleEditor"
        anchors.centerIn: Overlay.overlay
        width: Math.min(440, page.width)
        height: editorContent.implicitHeight + 2 * padding
        modal: true
        focus: true
        closePolicy: Popup.CloseOnEscape
        padding: 22
        background: Rectangle { radius: 14; color: page.theme.panel; border.color: page.theme.panelBorder }

        readonly property bool valuesValid: recipientCap.acceptableInput && bccMin.acceptableInput
                                          && bccMax.acceptableInput && /^[0-9]+$/.test(recipientCap.text)
                                          && /^[0-9]+$/.test(bccMin.text) && /^[0-9]+$/.test(bccMax.text)
        readonly property bool ordered: Number(bccMin.text) <= Number(bccMax.text)
        readonly property int calculatedMax: valuesValid && ordered
                                              ? Math.floor(Number(recipientCap.text) / Number(bccMax.text)) : 0

        onAboutToShow: {
            const row = schedules.selected
            recipientCap.text = String(row.recipient_cap)
            bccMin.text = String(row.bcc[0])
            bccMax.text = String(row.bcc[1])
        }
        onOpened: {
            recipientCap.forceActiveFocus()
            recipientCap.selectAll()
        }
        onClosed: schedules.cancel()

        Connections {
            target: app
            function onSetupChanged() {
                if (app.stage !== "dashboard") editor.close()
            }
        }

        ColumnLayout {
            id: editorContent
            anchors.fill: parent
            spacing: 10

            Copy { text: "Edit " + (schedules.selected.day || "daily limits"); font.pixelSize: 18; font.bold: true }
            Copy { text: "Recipient cap per sender / day"; Layout.topMargin: 4; font.bold: true }
            LimitField { id: recipientCap; objectName: "scheduleRecipientCap"; Accessible.name: "Daily recipient cap" }
            Copy { text: "BCC recipients per email"; Layout.topMargin: 4; font.bold: true }
            GridLayout {
                Layout.fillWidth: true
                columns: 2
                columnSpacing: 12
                rowSpacing: 4
                Copy { text: "Minimum"; color: page.theme.muted }
                Copy { text: "Maximum"; color: page.theme.muted }
                LimitField { id: bccMin; objectName: "scheduleBccMin"; Accessible.name: "Minimum BCC recipients" }
                LimitField { id: bccMax; objectName: "scheduleBccMax"; Accessible.name: "Maximum BCC recipients" }
            }
            Copy {
                objectName: "scheduleCalculatedEmails"
                Layout.fillWidth: true
                font.bold: true
                text: "Max emails per sender / day: " + (editor.calculatedMax > 0 ? editor.calculatedMax : "—")
            }
            Copy {
                objectName: "scheduleEditorMessage"
                Layout.fillWidth: true
                color: page.theme.danger
                visible: text.length > 0
                text: !page.idle ? "Stop the current run to edit the schedule."
                    : !editor.valuesValid ? "Enter a positive whole number in each field."
                    : !editor.ordered ? "Minimum cannot exceed maximum."
                    : editor.calculatedMax < 1 ? "Maximum BCC cannot exceed the daily recipient cap."
                    : schedules.messageIsError ? schedules.message : ""
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.topMargin: 8
                spacing: 8
                Item { Layout.fillWidth: true }
                ActionButton {
                    objectName: "scheduleCancel"
                    theme: page.theme
                    text: "Cancel"
                    outline: true
                    implicitHeight: 34
                    onClicked: editor.close()
                }
                ActionButton {
                    objectName: "scheduleSave"
                    theme: page.theme
                    text: "Save changes"
                    enabled: page.idle && editor.calculatedMax > 0
                    implicitHeight: 34
                    onClicked: {
                        if (schedules.save(recipientCap.text, bccMin.text, bccMax.text)) editor.close()
                    }
                }
            }
        }
    }
}
