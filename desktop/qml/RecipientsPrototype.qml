import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

// Isolated prototype: generated example.test data or a file the user picks (only read), not connected to the engine.
ApplicationWindow {
    id: win
    width: 1280; height: 800; minimumWidth: 1040; minimumHeight: 640
    visible: true; title: "Recipients (prototype, synthetic data)"
    color: theme.bg
    Theme { id: theme }
    readonly property var appTheme: theme
    readonly property var t: browser.totals

    // Keyboard focus outline for this page (the shared button and card components stay unchanged).
    component FocusRing: Rectangle {
        anchors.fill: parent; anchors.margins: -3; radius: 12; color: "transparent"
        border.width: 2; border.color: "#17324D"; visible: parent.activeFocus   // Theme.text
    }

    Shortcut { sequences: [StandardKey.Open]; enabled: !browser.busy; onActivated: importDialog.open() }
    Shortcut { sequence: "Ctrl+E"; enabled: !browser.busy && (win.t.total ?? 0) > 0; onActivated: exportDialog.open() }
    Shortcut { sequences: [StandardKey.Find]; onActivated: search.forceActiveFocus() }
    Shortcut { sequence: "PgDown"; enabled: browser.page + 1 < browser.pages; onActivated: browser.goToPage(browser.page + 1) }
    Shortcut { sequence: "PgUp"; enabled: browser.page > 0; onActivated: browser.goToPage(browser.page - 1) }
    Shortcut { sequence: "Ctrl+PgDown"; onActivated: browser.goToPage(browser.pages - 1) }
    Shortcut { sequence: "Ctrl+PgUp"; onActivated: browser.goToPage(0) }

    FileDialog { id: importDialog; objectName: "importDialog"; title: "Import recipients"
                 nameFilters: ["Recipient lists (*.csv *.txt *.xlsx)"]; onAccepted: browser.importFile(selectedFile) }
    FolderDialog { id: exportDialog; objectName: "exportDialog"; title: "Export to folder"
                   onAccepted: browser.exportTo(selectedFolder) }
    FileDialog { id: suppressionDialog; objectName: "suppressionDialog"; title: "Add addresses to the suppression list"
                 nameFilters: ["Address lists (*.csv *.txt *.xlsx)"]; onAccepted: browser.addSuppressionFile(selectedFile) }

    ColumnLayout {
        anchors.fill: parent; anchors.margins: 20; spacing: 12

        RowLayout {
            Layout.fillWidth: true
            Text { text: "Recipients"; color: theme.text; font.bold: true; font.family: theme.font; font.pixelSize: 30 }
            Text { objectName: "sourceLabel"; Layout.fillWidth: true; elide: Text.ElideMiddle
                   text: "prototype · " + browser.source.file + (browser.source.encoding && browser.source.encoding !== "—"
                         ? " · " + browser.source.encoding : "") + " · the source file is never changed"
                   color: theme.muted; font.family: theme.font; font.pixelSize: 13; Layout.leftMargin: 12; Layout.alignment: Qt.AlignBottom }
            BusyIndicator { running: browser.busy; implicitWidth: 28; implicitHeight: 28 }
            ActionButton { objectName: "importButton"; theme: win.appTheme; text: "Import…"; implicitWidth: 100; implicitHeight: 34
                           enabled: !browser.busy; onClicked: importDialog.open()
                           Accessible.name: "Import recipients (Ctrl+O)"; FocusRing {} }
            ActionButton { objectName: "suppressionButton"; theme: win.appTheme; text: "Suppression list…"; outline: true
                           implicitWidth: 150; implicitHeight: 34; enabled: !browser.busy; onClicked: suppressionDialog.open()
                           Accessible.name: "Add a file to the suppression list"; FocusRing {} }
            ActionButton { objectName: "exportButton"; theme: win.appTheme; text: "Export…"; implicitWidth: 100; implicitHeight: 34
                           enabled: !browser.busy && (win.t.total ?? 0) > 0; onClicked: exportDialog.open()
                           Accessible.name: "Export to a folder (Ctrl+E)"; FocusRing {} }
        }

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Repeater {
                model: [{k: "total", f: "all", title: "Total records", cap: "every row in the file"},
                        {k: "eligible", f: "eligible", title: "Eligible", cap: "in the eligible export"},
                        {k: "invalid", f: "invalid", title: "Invalid", cap: "malformed or too long"},
                        {k: "duplicate", f: "duplicate", title: "Duplicates", cap: "repeats of an earlier row"},
                        {k: "review", f: "review", title: "Needs review", cap: "role address or domain typo"},
                        {k: "suppressed", f: "suppressed", title: "Suppressed", cap: "on the suppression list"},
                        {k: "excluded", f: "excluded", title: "Already handled", cap: "sent, held or removed"}]
                StatCard {
                    required property var modelData
                    objectName: "card_" + modelData.f
                    Layout.fillWidth: true; theme: win.appTheme; clickable: true
                    title: modelData.title; value: (win.t[modelData.k] ?? 0).toLocaleString(Qt.locale(), "f", 0); caption: modelData.cap
                    border.width: browser.filter === modelData.f ? 3 : 0; border.color: "white"
                    onClicked: browser.setFilter(modelData.f)
                    activeFocusOnTab: true
                    Keys.onReturnPressed: browser.setFilter(modelData.f)
                    Keys.onEnterPressed: browser.setFilter(modelData.f)
                    Keys.onSpacePressed: browser.setFilter(modelData.f)
                    Accessible.role: Accessible.Button
                    Accessible.name: modelData.title + ": " + value + ". Show these rows."
                    FocusRing {}
                }
            }
        }
        Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: theme.muted; font.family: theme.font; font.pixelSize: 11
               text: "Each row counts once: Total = Eligible + Invalid + Duplicates + Needs review + Suppressed + Already handled. "
                     + "Flagged addresses are never corrected. The suppression list has "
                     + (win.t.suppression_list ?? 0).toLocaleString(Qt.locale(), "f", 0) + " address(es) and is stored only on this PC."
                     + "  Keys: Tab moves, Enter or Space selects, Ctrl+O import, Ctrl+E export, Ctrl+F search, Esc clears search, "
                     + "PgUp/PgDn change page, Ctrl+PgUp/PgDn first/last page." }
        Rectangle {
            Layout.fillWidth: true; visible: browser.message.length > 0; implicitHeight: msg.implicitHeight + 16
            radius: 8; color: "#E8F7EF"; border.color: theme.ok
            Text { id: msg; objectName: "messageText"; anchors.fill: parent; anchors.margins: 8; wrapMode: Text.Wrap
                   text: browser.message; color: theme.text; font.family: theme.font; font.pixelSize: 13 }
        }

        RowLayout {
            Layout.fillWidth: true; Layout.fillHeight: true; spacing: 12

            Rectangle {
                Layout.preferredWidth: 260; Layout.fillHeight: true
                radius: theme.radius; color: theme.panel; border.color: theme.panelBorder
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 12; spacing: 6
                    Text { text: "Domains (" + browser.domains.length + ")"; color: theme.text; font.bold: true
                           font.family: theme.font; font.pixelSize: 15 }
                    Text { text: "unique usable addresses · click to filter"; color: theme.muted; font.family: theme.font; font.pixelSize: 11 }
                    ListView {
                        id: domainList; objectName: "domainList"
                        Layout.fillWidth: true; Layout.fillHeight: true; clip: true; spacing: 4
                        model: browser.domains
                        activeFocusOnTab: true; keyNavigationEnabled: true; highlightFollowsCurrentItem: true
                        Keys.onReturnPressed: if (currentItem) browser.setDomain(currentItem.modelData.domain)
                        Keys.onSpacePressed: if (currentItem) browser.setDomain(currentItem.modelData.domain)
                        Accessible.name: "Domains. Up and Down move, Enter filters by the domain."
                        delegate: Rectangle {
                            id: drow
                            required property var modelData
                            required property int index
                            width: domainList.width; height: 34; radius: 8
                            border.width: domainList.activeFocus && ListView.isCurrentItem ? 2 : 0; border.color: theme.text
                            readonly property bool on: browser.domain === modelData.domain
                            color: on ? theme.accent : (ma.containsMouse ? "#EAF4FE" : "transparent")
                            RowLayout {
                                anchors.fill: parent; anchors.leftMargin: 10; anchors.rightMargin: 10
                                Text { Layout.fillWidth: true; elide: Text.ElideRight; text: drow.modelData.domain
                                       color: drow.on ? "white" : theme.text; font.family: theme.font; font.pixelSize: 13 }
                                Text { text: drow.modelData.count.toLocaleString(Qt.locale(), "f", 0); font.bold: true
                                       color: drow.on ? "white" : theme.accentDark; font.family: theme.font; font.pixelSize: 13 }
                            }
                            MouseArea { id: ma; anchors.fill: parent; hoverEnabled: true; cursorShape: Qt.PointingHandCursor
                                        onClicked: { domainList.currentIndex = drow.index; browser.setDomain(drow.modelData.domain) } }
                        }
                    }
                }
            }

            Rectangle {
                Layout.fillWidth: true; Layout.fillHeight: true
                radius: theme.radius; color: theme.panel; border.color: theme.panelBorder
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 14; spacing: 10
                    RowLayout {
                        Layout.fillWidth: true; spacing: 8
                        Text { text: browser.matches.toLocaleString(Qt.locale(), "f", 0) + " matching rows"
                                     + (browser.domain ? " · " + browser.domain : "")
                               color: theme.text; font.bold: true; font.family: theme.font; font.pixelSize: 15 }
                        Item { Layout.fillWidth: true }
                        ComboBox {
                            objectName: "filterBox"; implicitWidth: 190; implicitHeight: 34; font.family: theme.font
                            textRole: "label"; valueRole: "key"
                            model: [{key: "all", label: "All rows"}, {key: "eligible", label: "Eligible"},
                                    {key: "invalid", label: "Invalid (all)"}, {key: "malformed", label: "Malformed"},
                                    {key: "too_long", label: "Too long"}, {key: "duplicate", label: "Duplicates"},
                                    {key: "review", label: "Needs review (all)"}, {key: "role", label: "Role addresses"},
                                    {key: "typo", label: "Possible typos"}, {key: "suppressed", label: "Suppressed"},
                                    {key: "excluded", label: "Already handled"}]
                            currentIndex: indexOfValue(browser.filter)
                            onActivated: browser.setFilter(currentValue)
                            Accessible.name: "Show rows"
                        }
                        TextField {
                            id: search; objectName: "searchField"; implicitWidth: 260; implicitHeight: 34; font.family: theme.font
                            placeholderText: "Search address"
                            onTextChanged: searchDelay.restart()
                            Keys.onEscapePressed: text = ""
                            Accessible.name: "Search address (Ctrl+F)"
                        }
                        Timer { id: searchDelay; interval: 250; onTriggered: browser.setSearch(search.text) }
                    }
                    AdminTable {
                        objectName: "recipientTable"; scrollWhenNarrow: true
                        Layout.fillWidth: true; Layout.fillHeight: true; theme: win.appTheme
                        emptyText: browser.busy ? "Loading…" : "No rows match."
                        columns: [{title: "Row", key: "row", width: 70}, {title: "Address", key: "email", width: 0},
                                  {title: "Category", key: "category", width: 110}, {title: "Why", key: "reason", width: 270}]
                        rows: browser.rows
                        actionsWidth: 110
                        actions: [{label: "Suppress", op: "suppress", outline: true, width: 100,
                                   show: ["eligible", "typo", "role", "excluded"]},
                                  {label: "Unsuppress", op: "unsuppress", outline: true, width: 100, show: ["suppressed"]}]
                        onAct: function (op, row) { op === "suppress" ? browser.suppress(row.email) : browser.unsuppress(row.email) }
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 8
                        Item { Layout.fillWidth: true }
                        ActionButton { objectName: "prevPage"; theme: win.appTheme; text: "‹ Previous"; outline: true
                                       implicitWidth: 110; implicitHeight: 32; enabled: browser.page > 0
                                       onClicked: browser.goToPage(browser.page - 1)
                                       Accessible.name: "Previous page (PgUp)"; FocusRing {} }
                        Text { text: "Page " + (browser.page + 1).toLocaleString(Qt.locale(), "f", 0) + " of "
                                     + browser.pages.toLocaleString(Qt.locale(), "f", 0); color: theme.text
                               font.family: theme.font; font.pixelSize: 13 }
                        ActionButton { objectName: "nextPage"; theme: win.appTheme; text: "Next ›"; outline: true
                                       implicitWidth: 110; implicitHeight: 32; enabled: browser.page + 1 < browser.pages
                                       onClicked: browser.goToPage(browser.page + 1)
                                       Accessible.name: "Next page (PgDn)"; FocusRing {} }
                    }
                }
            }
        }
    }
}
