import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Shown when sign-in is refused because this computer (or the account) still awaits administrator approval.
Rectangle {
    id: page
    required property var theme
    color: theme.bg

    Rectangle {
        anchors.centerIn: parent
        width: 460
        height: col.implicitHeight + 56
        radius: 18
        color: page.theme.panel
        border.color: page.theme.panelBorder

        ColumnLayout {
            id: col
            anchors.fill: parent
            anchors.margins: 28
            spacing: 12
            Rectangle { width: 44; height: 44; radius: 22; color: page.theme.warn
                        Text { anchors.centerIn: parent; text: "⏳"; font.pixelSize: 20 } }
            Text { text: "Waiting for approval"; color: page.theme.accentDark; font.bold: true
                   font.family: page.theme.font; font.pixelSize: 22 }
            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.text
                   font.family: page.theme.font; font.pixelSize: 13; text: app.authMessage }
            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
                   font.family: page.theme.font; font.pixelSize: 12
                   text: "The dashboard and all automation stay locked until an administrator approves. " +
                         "Sign in again once you have been told it is approved." }
            ActionButton { Layout.fillWidth: true; theme: page.theme; text: "Back to sign in"
                           onClicked: app.leavePending() }
        }
    }
}
