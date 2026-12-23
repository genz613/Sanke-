import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ApplicationWindow {
    id: win
    width: 1180
    height: 760
    minimumWidth: 900
    minimumHeight: 600
    visible: true
    title: "Outlook Mail Automation"
    color: theme.bg
    property bool closingAfterStop: false
    onClosing: function(event) {
        if (!app.canStart || app.checkRunning) {
            event.accepted = false
            closingAfterStop = true
            if (app.canStop) app.stop()
            if (app.checkRunning) app.stopOutlookCheck()
        }
    }
    function finishClose() {
        if (closingAfterStop && app.canStart && !app.checkRunning) Qt.callLater(win.close)
    }

    Theme { id: theme }
    property int pageIndex: 0
    Connections {
        target: app
        function onStateChanged() { win.finishClose() }
        function onCheckChanged() { win.finishClose() }
        function onAuthChanged() {
            if (app.stage !== "dashboard") win.pageIndex = 0
        }
    }

    RowLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 16
        visible: app.stage === "dashboard"

        Rectangle {
            Layout.preferredWidth: 220
            Layout.fillHeight: true
            radius: 18
            gradient: Gradient {
                GradientStop { position: 0.0; color: theme.sidebarTop }
                GradientStop { position: 1.0; color: theme.sidebarBottom }
            }
            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 14
                spacing: 6
                Text { text: "Mail Automation"; color: theme.invertText; font.bold: true
                       font.family: theme.font; font.pixelSize: 18; Layout.topMargin: 6; Layout.bottomMargin: 18 }
                NavButton { theme: theme; text: "Dashboard"; current: win.pageIndex === 0
                            Layout.fillWidth: true; onClicked: win.pageIndex = 0 }
                NavButton { objectName: "navSenders"; theme: theme; text: "Senders"; current: win.pageIndex === 3
                            Layout.fillWidth: true; onClicked: { win.pageIndex = 3; senders.refresh() } }
                NavButton { objectName: "navRecipients"; theme: theme; text: "Recipients"; current: win.pageIndex === 4
                            Layout.fillWidth: true; onClicked: { win.pageIndex = 4; recipients.refresh() } }
                NavButton { objectName: "navSchedules"; theme: theme; text: "Sending schedule"; current: win.pageIndex === 5
                            Layout.fillWidth: true; onClicked: { win.pageIndex = 5; schedules.refresh() } }
                NavButton { theme: theme; text: "Logs"; current: win.pageIndex === 1
                            Layout.fillWidth: true; onClicked: win.pageIndex = 1 }
                NavButton { objectName: "navReports"; theme: theme; text: "Reports"; current: win.pageIndex === 2
                            Layout.fillWidth: true; onClicked: { win.pageIndex = 2; reports.refresh() } }
                Item { Layout.fillHeight: true }
                Text { Layout.fillWidth: true; elide: Text.ElideRight; color: theme.invertText; font.bold: true
                       font.family: theme.font; font.pixelSize: 12; text: app.userName }
                NavButton { theme: theme; text: "Sign out"; current: false; Layout.fillWidth: true
                            onClicked: app.signOut() }
                Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: theme.invertText; opacity: 0.85
                       font.family: theme.font; font.pixelSize: 11
                       text: app.mode === "live" ? "Live mode" : "Test mode: simulated run, synthetic data only" }
                AbstractButton {
                    id: guideButton; objectName: "guideButton"; Layout.fillWidth: true; Layout.topMargin: 6; implicitHeight: 40
                    hoverEnabled: true; onClicked: guide.open()
                    contentItem: Text { text: "GUIDE"; color: theme.invertText; font.bold: true; font.family: theme.font
                                        font.pixelSize: 14; font.letterSpacing: 1.5
                                        horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter }
                    background: Rectangle { radius: 10; border.width: 1.5; border.color: Qt.rgba(1, 1, 1, 0.8)
                                            color: guideButton.hovered ? Qt.rgba(1, 1, 1, 0.18) : "transparent" }
                }
            }
        }

        StackLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: win.pageIndex
            DashboardPage { theme: theme }
            LogsPage { theme: theme }
            ReportsPage { theme: theme }
            SendersPage { theme: theme }
            RecipientsPage { theme: theme }
            SchedulesPage { theme: theme }
        }
    }

    // Local guide: plain text bundled with the app, no network.
    Popup {
        id: guide; objectName: "guidePopup"
        anchors.centerIn: Overlay.overlay; modal: true; padding: 22
        width: Math.min(720, win.width - 80); height: Math.min(620, win.height - 60)
        background: Rectangle { radius: 14; color: theme.panel; border.color: theme.panelBorder }
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            RowLayout {
                Layout.fillWidth: true
                Text { text: "Guide"; font.bold: true; font.pixelSize: 22; font.family: theme.font; color: theme.text
                       Layout.fillWidth: true }
                ActionButton { theme: theme; text: "Close"; outline: true; implicitWidth: 80; implicitHeight: 32
                               onClicked: guide.close() }
            }
            ScrollView {
                Layout.fillWidth: true; Layout.fillHeight: true; clip: true; contentWidth: availableWidth
                Text {
                    width: parent.width; wrapMode: Text.Wrap; textFormat: Text.MarkdownText
                    color: theme.text; font.family: theme.font; font.pixelSize: 13
                    text: "### Dashboard (Automation)\n"
                        + "- **▶ Play** starts a run, or resumes a paused one. **❚❚ Pause** and **■ Stop** take effect at the next "
                        + "safe point between batches, so nothing is sent twice or left half done.\n"
                        + "- The **graph** shows recipients processed per day (Week, Month) or per month (Year): confirmed "
                        + "(Outlook confirmed the send; this is not proof of inbox delivery), not confirmed (outcome unknown) and "
                        + "failed (not sent). Test-mode runs are simulated and never counted.\n"
                        + "- **Edit Report** changes the period, dates, campaign and which parts of the graph are shown. "
                        + "**Print Report** captures the sender list with the passwords hidden, after you confirm your account password. "
                        + "It replaces the image in the workspace’s Report folder. The image a completed live run saves there still shows passwords.\n"
                        + "- **List of Used Senders**: accounts the automation has used, with their status and last activity.\n"
                        + "- **List of Blocked / Problem / Limit Reached**: accounts that need attention. Click a part of the "
                        + "third card, or use the filter, to narrow it. Passwords stay hidden until you confirm your own "
                        + "account password; access then stays open for 2 minutes and a copied password is cleared from the "
                        + "clipboard after 30 seconds.\n\n"
                        + "### Senders and Recipients\nBoth pages follow the same campaign. Search the full recipient list or filter by domain, duplicates and invalid addresses. "
                        + "Import file adds new addresses. Change file replaces the active recipient list after preview and backup. "
                        + "Previously excluded recipients stay excluded.\n\n"
                        + "### Logs and Reports\n**Logs** shows the live run log. **Reports** shows per-sender figures for one "
                        + "campaign and one day or month.\n\n"
                        + "### Test mode and live mode\nThe app opens in test mode, where nothing is sent. Live mode needs a recorded recipient consent and a sending schedule for today. It runs one campaign for "
                        + "the signed-in user using the files directly in the workspace.\n\n"
                        + "### Signing out\n**Sign out** ends your session. A running automation must be stopped first. If your "
                        + "administrator pauses your account, a running automation finishes safely and you are signed out."
                }
            }
        }
    }

    LoginPage {
        anchors.fill: parent; theme: theme; visible: app.stage === "login"
        blurb: app.authConfigured ? "" : "This copy has no sign-in server address. Ask for a new copy of Automation."
    }
    PendingPage { anchors.fill: parent; theme: theme; visible: app.stage === "pending" }
    SetupWizard { objectName: "setupWizard"; anchors.fill: parent; theme: theme; visible: app.stage === "setup" }
}
