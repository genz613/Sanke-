import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

// Isolated prototype: generated example.test senders, no passwords, not connected to the engine.
ApplicationWindow {
    id: win
    width: 1280; height: 800; minimumWidth: 1040; minimumHeight: 640
    visible: true; title: "Sender Report (prototype, synthetic data)"
    color: theme.bg
    Theme { id: theme }
    readonly property var appTheme: theme
    readonly property var s: report.summary

    FileDialog {
        id: saver; objectName: "exportDialog"; title: "Export sender report"
        fileMode: FileDialog.SaveFile; defaultSuffix: "csv"; nameFilters: ["Excel-compatible CSV (*.csv)"]
        onAccepted: report.export(selectedFile)
    }

    ColumnLayout {
        anchors.fill: parent; anchors.margins: 20; spacing: 12

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Text { text: "Sender Report"; color: theme.text; font.bold: true; font.family: theme.font; font.pixelSize: 30 }
            Text { text: "prototype · generated example.test senders"; color: theme.muted
                   font.family: theme.font; font.pixelSize: 13; Layout.leftMargin: 8; Layout.alignment: Qt.AlignBottom }
            Item { Layout.fillWidth: true }
            ComboBox { objectName: "campaignBox"; implicitWidth: 170; implicitHeight: 34; font.family: theme.font
                       model: report.campaigns; currentIndex: report.campaigns.indexOf(report.campaign)
                       onActivated: function (i) { report.setCampaign(report.campaigns[i]) } }
            ActionButton { objectName: "exportButton"; theme: win.appTheme; text: "Export…"; implicitWidth: 100; implicitHeight: 34
                           onClicked: saver.open() }
        }

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Repeater {
                model: [{k: "total", f: "all", title: "Total senders", cap: "in this campaign"},
                        {k: "completed", f: "completed", title: "Completed", cap: "latest value is a number"},
                        {k: "blocked", f: "blocked", title: "Blocked", cap: "latest value BLOCKED"},
                        {k: "verification", f: "verification", title: "Verification needed", cap: "latest NEED_VERIFICATION"},
                        {k: "limit_reached", f: "limit_reached", title: "Limit reached", cap: "latest LIMIT_REACHED"},
                        {k: "failed", f: "failed", title: "Failed", cap: "latest value FAILED"},
                        {k: "unavailable", f: "unavailable", title: "Unavailable", cap: "nothing recorded in range"}]
                StatCard {
                    required property var modelData
                    objectName: "card_" + modelData.f
                    Layout.fillWidth: true; theme: win.appTheme; clickable: true
                    title: modelData.title; value: win.s[modelData.k] ?? 0; caption: modelData.cap
                    border.width: report.status === modelData.f ? 3 : 0; border.color: "white"
                    onClicked: report.setStatus(report.status === modelData.f ? "all" : modelData.f)
                }
            }
        }
        Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: theme.muted; font.family: theme.font; font.pixelSize: 11
               text: "Each date shows the value exactly as recorded; \"—\" means nothing was recorded that day. A number is shown as recorded "
                     + "and is not counted as successful sends. Status cards use each sender's latest recorded value in the selected dates." }

        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true
            radius: theme.radius; color: theme.panel; border.color: theme.panelBorder
            ColumnLayout {
                anchors.fill: parent; anchors.margins: 14; spacing: 10
                RowLayout {
                    Layout.fillWidth: true; spacing: 8
                    Text { text: report.rows.length + " senders · " + report.dates.length + " dates"; color: theme.text
                           font.bold: true; font.family: theme.font; font.pixelSize: 15 }
                    Item { Layout.fillWidth: true }
                    Text { text: "From"; color: theme.muted; font.family: theme.font }
                    ComboBox { id: fromBox; objectName: "fromBox"; implicitWidth: 130; implicitHeight: 34; font.family: theme.font
                               model: report.allDates; currentIndex: report.dateFrom ? report.allDates.indexOf(report.dateFrom) : 0
                               onActivated: report.setRange(currentText, toBox.currentText) }
                    Text { text: "to"; color: theme.muted; font.family: theme.font }
                    ComboBox { id: toBox; objectName: "toBox"; implicitWidth: 130; implicitHeight: 34; font.family: theme.font
                               model: report.allDates
                               currentIndex: report.dateTo ? report.allDates.indexOf(report.dateTo) : report.allDates.length - 1
                               onActivated: report.setRange(fromBox.currentText, currentText) }
                    ComboBox { objectName: "sortBox"; implicitWidth: 150; implicitHeight: 34; font.family: theme.font
                               textRole: "label"; valueRole: "key"
                               model: [{key: "email", label: "Sort: e-mail"}, {key: "status", label: "Sort: status"}]
                               onActivated: report.setSort(currentValue) }
                    TextField { id: search; objectName: "searchField"; implicitWidth: 220; implicitHeight: 34
                                font.family: theme.font; placeholderText: "Search sender e-mail"
                                onTextChanged: report.setSearch(text) }
                }
                Rectangle {
                    Layout.fillWidth: true; visible: report.message.length > 0; implicitHeight: msg.implicitHeight + 16
                    radius: 8; color: "#E8F7EF"; border.color: theme.ok
                    Text { id: msg; anchors.fill: parent; anchors.margins: 8; wrapMode: Text.Wrap; text: report.message
                           color: theme.text; font.family: theme.font; font.pixelSize: 13 }
                }
                AdminTable {
                    objectName: "reportTable"; scrollWhenNarrow: true; flexMinWidth: 220
                    Layout.fillWidth: true; Layout.fillHeight: true; theme: win.appTheme
                    emptyText: "No senders match."
                    columns: report.columns
                    rows: report.rows
                }
            }
        }
    }
}
