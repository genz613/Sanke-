import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Sender-wise report for one campaign and one day or month. Read-only; data from the engine's own database.
Item {
    id: page
    required property var theme

    ColumnLayout {
        anchors.fill: parent; spacing: 12

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Text { text: "Reports"; color: page.theme.text; font.bold: true; font.family: page.theme.font; font.pixelSize: 30 }
            Item { Layout.fillWidth: true }
            ComboBox {
                objectName: "campaignBox"; implicitWidth: 200; implicitHeight: 34; font.family: page.theme.font; font.pixelSize: 13
                enabled: !app.liveAllowed && reports.campaigns.length > 1
                model: app.liveAllowed ? [app.userName] : reports.campaigns
                currentIndex: app.liveAllowed ? 0 : reports.campaigns.indexOf(reports.campaign)
                onActivated: function (i) { reports.setCampaign(reports.campaigns[i]) }
            }
            ActionButton { theme: page.theme; text: "Day"; implicitWidth: 64; implicitHeight: 34
                           outline: reports.periodKind !== "day"; onClicked: reports.setKind("day") }
            ActionButton { theme: page.theme; text: "Month"; implicitWidth: 72; implicitHeight: 34
                           outline: reports.periodKind !== "month"; onClicked: reports.setKind("month") }
            ActionButton { theme: page.theme; text: "<"; implicitWidth: 36; implicitHeight: 34; outline: true
                           onClicked: reports.shift(-1) }
            Text { objectName: "periodLabel"; text: reports.periodLabel; color: page.theme.text; font.bold: true
                   font.family: page.theme.font; font.pixelSize: 14; Layout.preferredWidth: 120
                   horizontalAlignment: Text.AlignHCenter }
            ActionButton { theme: page.theme; text: ">"; implicitWidth: 36; implicitHeight: 34; outline: true
                           onClicked: reports.shift(1) }
        }

        GridLayout {
            Layout.fillWidth: true; columns: 6; columnSpacing: 12
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Recipients confirmed"
                       value: reports.summary.confirmed_recipients; caption: "Outlook accepted" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Messages accepted"
                       value: reports.summary.confirmed_messages; caption: "sent by Outlook" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Not confirmed"
                       value: reports.summary.unconfirmed_recipients; caption: "outcome unknown" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Failures"
                       value: reports.summary.login_failures + reports.summary.session_failures
                       caption: "sign-in or session" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Limit reached"
                       value: reports.summary.limit_reached; caption: "daily limit hit" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Blocked / verify"
                       value: reports.summary.blocked + reports.summary.need_verification
                       caption: "accounts restricted" }
        }

        Rectangle {
            Layout.fillWidth: true; visible: reports.message.length > 0; implicitHeight: note.implicitHeight + 20
            radius: 10; color: "#FFF4E5"; border.color: page.theme.warn
            Text { id: note; anchors.fill: parent; anchors.margins: 10; wrapMode: Text.Wrap; text: reports.message
                   color: page.theme.text; font.family: page.theme.font; font.pixelSize: 13 }
        }

        AdminTable {
            Layout.fillWidth: true; Layout.fillHeight: true; theme: page.theme
            emptyText: "No sender accounts in this campaign."
            columns: [{title: "Sender", key: "email", width: 0}, {title: "State", key: "state_label", width: 170},
                      {title: "Confirmed", key: "confirmed_recipients", width: 90},
                      {title: "Not confirmed", key: "unconfirmed_recipients", width: 110},
                      {title: "Failures", key: "failures", width: 70}, {title: "Limit", key: "limit_reached", width: 60},
                      {title: "Blocked", key: "blocked", width: 70}, {title: "Verify", key: "need_verification", width: 60}]
            rows: reports.rows
        }

        Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted; font.family: page.theme.font
               font.pixelSize: 11
               text: "Counts come from the engine's own records. \"Confirmed\" means Outlook confirmed the send, not that "
                     + "the message was delivered. Test-mode runs are simulated and never appear here." }
    }
}
