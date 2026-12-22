import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: page
    required property var theme
    property bool registering: false
    property bool allowRegister: true
    property string blurb: ""
    color: theme.bg
    // Never leave a password in the field once the page is left (sign-in, sign-out, pending).
    onVisibleChanged: password.text = ""

    // Shown after an administrator paused this account (Automation.exe only; Admin.exe has no such flag).
    Rectangle {
        objectName: "accountPausedBanner"
        visible: app.accountPaused === true
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: card.top
        anchors.bottomMargin: 18
        width: 520
        height: pausedText.implicitHeight + 36
        radius: 14
        color: page.theme.danger
        Column {
            id: pausedText
            anchors.centerIn: parent
            width: parent.width - 40
            spacing: 6
            Text { width: parent.width; horizontalAlignment: Text.AlignHCenter; color: page.theme.invertText
                   text: "Account Paused by Administrator"; font.family: page.theme.font; font.bold: true
                   font.pixelSize: 22 }
            Text { width: parent.width; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.Wrap
                   color: page.theme.invertText; font.family: page.theme.font; font.pixelSize: 13
                   text: "You were signed out. Your results are saved. Contact your administrator to resume the account." }
        }
    }

    Rectangle {
        id: card
        anchors.centerIn: parent
        width: 420
        height: form.implicitHeight + 56
        radius: 18
        color: page.theme.panel
        border.color: page.theme.panelBorder

        ColumnLayout {
            id: form
            anchors.fill: parent
            anchors.margins: 28
            spacing: 10

            Text { text: "Mail Automation"; color: page.theme.accentDark; font.bold: true
                   font.family: page.theme.font; font.pixelSize: 24 }
            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
                   font.family: page.theme.font; font.pixelSize: 12
                   text: page.blurb.length > 0 ? page.blurb : page.registering
                         ? "Request an account. An administrator must approve it before you can sign in."
                         : "Sign in with the account an administrator approved. Each account works on one approved computer." }

            TextField { id: name; Layout.fillWidth: true; visible: page.registering
                        placeholderText: "Full name"; selectByMouse: true; enabled: !app.authBusy }
            TextField { id: email; Layout.fillWidth: true; placeholderText: "E-mail"; selectByMouse: true
                        enabled: !app.authBusy; inputMethodHints: Qt.ImhEmailCharactersOnly }
            PasswordField { id: password; objectName: "passwordField"; Layout.fillWidth: true
                        placeholderText: "Password (10+ characters)"; enabled: !app.authBusy
                        onAccepted: go.clicked() }

            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; visible: app.authMessage.length > 0
                   text: app.authMessage; color: app.authMessageOk ? page.theme.ok : page.theme.danger; font.family: page.theme.font; font.pixelSize: 12 }

            ActionButton {
                id: go
                Layout.fillWidth: true; theme: page.theme
                text: app.authBusy ? "Please wait…" : (page.registering ? "Request account" : "Sign in")
                enabled: !app.authBusy && email.text.length > 0 && password.text.length > 0
                         && (!page.registering || name.text.length > 0)
                onClicked: page.registering ? app.register(email.text, name.text, password.text)
                                            : app.signIn(email.text, password.text)
            }
            ActionButton {
                visible: page.allowRegister
                Layout.fillWidth: true; theme: page.theme; outline: true; tone: page.theme.accentDark
                text: page.registering ? "I already have an account" : "Request an account"
                onClicked: page.registering = !page.registering
            }
        }
    }
}
