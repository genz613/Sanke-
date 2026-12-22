import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Item {
    id: page
    required property var theme

    ColumnLayout {
        anchors.fill: parent
        spacing: 16
        Text { text: "Logs"; color: page.theme.text; font.bold: true
               font.family: page.theme.font; font.pixelSize: 30 }
        // Outlook check: signs one owned test account in and saves a synthetic draft. Never sends.
        Rectangle {
            Layout.fillWidth: true; implicitHeight: checkCol.implicitHeight + 24
            radius: page.theme.radius; color: page.theme.panel; border.color: page.theme.panelBorder
            ColumnLayout {
                id: checkCol
                anchors.fill: parent; anchors.margins: 12; spacing: 8
                Text { text: "Outlook check (nothing is sent)"; color: page.theme.text; font.bold: true
                       font.family: page.theme.font; font.pixelSize: 15 }
                Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
                       font.family: page.theme.font; font.pixelSize: 12
                       text: "Opens Firefox, signs your own test account in to Outlook, fills a test draft and checks it is "
                             + "saved in Drafts. Send is never clicked. If Microsoft asks for a code or a check, finish it "
                             + "yourself in the Firefox window. The password is used only for this check and is not saved." }
                RowLayout {
                    Layout.fillWidth: true; spacing: 8
                    TextField { id: checkEmail; objectName: "checkEmail"; Layout.preferredWidth: 260
                                placeholderText: "Test account e-mail"; enabled: !app.checkRunning }
                    PasswordField { id: checkPassword; objectName: "checkPassword"; Layout.preferredWidth: 220
                                    placeholderText: "Its password"; enabled: !app.checkRunning }
                    CheckBox { id: checkOwned; objectName: "checkOwned"; text: "This is my own test account"
                               enabled: !app.checkRunning }
                    Button {
                        objectName: "checkStart"; text: "Start check"
                        enabled: !app.checkRunning && checkEmail.text.length > 0 && checkPassword.text.length > 0
                        onClicked: if (app.startOutlookCheck(checkEmail.text, checkPassword.text, checkOwned.checked))
                                       checkPassword.text = ""
                    }
                    Button { objectName: "checkStop"; text: "Stop"; enabled: app.checkRunning
                             onClicked: app.stopOutlookCheck() }
                    Item { Layout.fillWidth: true }
                }
                Text { Layout.fillWidth: true; wrapMode: Text.Wrap; visible: app.checkMessage.length > 0
                       text: app.checkMessage; color: page.theme.text; font.family: page.theme.font; font.pixelSize: 12 }
            }
        }
        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true
            radius: page.theme.radius; color: page.theme.panel; border.color: page.theme.panelBorder
            ScrollView {
                anchors.fill: parent; anchors.margins: 12; clip: true
                TextArea {
                    readOnly: true; wrapMode: TextArea.Wrap; selectByMouse: true
                    text: app.logText.length ? app.logText : "No output yet."
                    color: page.theme.text; font.family: "Consolas"; font.pixelSize: 12
                    background: null
                    onTextChanged: cursorPosition = length
                }
            }
        }
    }
}
