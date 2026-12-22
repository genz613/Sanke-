import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

// Recipient list of one campaign: browse, preview additions, or replace the list after confirmation.
Item {
    id: page
    required property var theme
    property bool showingDomains: true
    readonly property bool previewing: recipients.pending.file !== undefined
    readonly property bool replacing: recipients.pending.replace === true
    readonly property var domainRows: {
        const term = search.text.trim().toLowerCase()
        return recipients.domainSummary.filter(row => row.domain.includes(term))
    }

    function showPage(number) {
        debounce.stop()
        if (showingDomains) return
        recipients.browse(["all", "unique", "duplicate", "invalid", "review"][kind.currentIndex] || "all",
                          domain.currentValue || "", search.text, number)
    }
    function showAddresses(domainName) {
        showingDomains = false
        search.clear()
        kind.currentIndex = domainName ? 1 : 0
        domain.currentIndex = Math.max(0, domain.indexOfValue(domainName))
        showPage(0)
    }
    function showDomains() {
        debounce.stop()
        showingDomains = true
        search.clear()
    }
    Timer { id: debounce; interval: 220; onTriggered: page.showPage(0) }
    Connections {
        target: recipients
        function onResetFilters() {
            debounce.stop()
            page.showingDomains = true
            search.clear()
            kind.currentIndex = 0
            domain.currentIndex = 0
        }
    }
    FileDialog {
        id: picker; objectName: "recipientPicker"
        property bool replacing: false
        title: replacing ? "Choose a replacement recipient file" : "Choose a recipient file to import"
        nameFilters: ["Recipient lists (*.csv *.xlsx)"]
        onAccepted: replacing ? recipients.previewReplacement(selectedFile) : recipients.preview(selectedFile)
    }

    ColumnLayout {
        anchors.fill: parent; spacing: 12

        RowLayout {
            Layout.fillWidth: true; spacing: 10
            Text { text: "Recipients"; color: page.theme.text; font.bold: true; font.family: page.theme.font; font.pixelSize: 30 }
            Text { Layout.fillWidth: true; elide: Text.ElideMiddle; font.family: page.theme.font
                   color: page.theme.muted; text: recipients.busy ? "Reading list…" : (recipients.summary.file ?? "") }
            ComboBox {
                implicitWidth: Math.min(200, Math.max(120, page.width * 0.23)); implicitHeight: 34
                font.family: page.theme.font; font.pixelSize: 13
                enabled: recipients.campaigns.length > 1 && !page.previewing; model: recipients.campaigns
                currentIndex: recipients.campaigns.indexOf(recipients.campaign)
                onActivated: function (i) { recipients.setCampaign(recipients.campaigns[i]) }
            }
            ActionButton { objectName: "importRecipients"; theme: page.theme; text: "Import file…"; implicitWidth: 120
                           implicitHeight: 34; outline: true
                           enabled: !!recipients.summary.file && !page.previewing && app.canStart
                           onClicked: { picker.replacing = false; picker.open() } }
            ActionButton { objectName: "changeRecipientsFile"; theme: page.theme; text: "Change file…"; implicitWidth: 130
                           implicitHeight: 34
                           enabled: !!recipients.campaign && !recipients.busy && !page.previewing && app.canStart
                           onClicked: { picker.replacing = true; picker.open() } }
        }

        RowLayout {
            Layout.fillWidth: true; spacing: 12; visible: !page.previewing
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Unique addresses"
                       value: recipients.summary.valid ?? 0; caption: (recipients.summary.rows ?? 0) + " rows in file" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Available"
                       value: recipients.summary.available ?? 0; caption: "not yet used or held" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Excluded"
                       value: recipients.summary.excluded ?? 0; caption: "sent, held or removed" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Problems"
                       value: (recipients.summary.invalid ?? 0) + (recipients.summary.duplicates ?? 0)
                       caption: "invalid or duplicate rows" }
        }

        RowLayout {
            Layout.fillWidth: true; spacing: 12; visible: page.previewing
            StatCard { theme: page.theme; Layout.fillWidth: true; title: page.replacing ? "New recipient list" : "Will be added"
                       value: recipients.pending.added ?? 0
                       caption: page.replacing ? "valid, unique addresses" : "new, valid, unique" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: page.replacing ? "Invalid rows" : "Already listed"
                       value: page.replacing ? (recipients.pending.invalid ?? 0) : (recipients.pending.already_in_list ?? 0)
                       caption: page.replacing ? "skipped" : "left as they are" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: "Previously excluded"
                       value: recipients.pending.excluded ?? 0; caption: "skipped, history kept" }
            StatCard { theme: page.theme; Layout.fillWidth: true; title: page.replacing ? "Duplicate rows" : "Rejected"
                       value: (page.replacing ? 0 : (recipients.pending.invalid ?? 0)) + (recipients.pending.duplicates ?? 0)
                       caption: page.replacing ? "skipped" : "invalid or repeated in file" }
        }

        Rectangle {
            Layout.fillWidth: true; visible: page.previewing; implicitHeight: confirmRow.implicitHeight + 20
            radius: 10; color: "#EAF4FE"; border.color: page.theme.accent
            RowLayout {
                id: confirmRow; anchors.fill: parent; anchors.margins: 10; spacing: 10
                Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.text; font.family: page.theme.font
                       font.pixelSize: 13
                       text: "Preview of " + (recipients.pending.file ?? "") + ". Nothing has been changed yet. "
                             + (page.replacing
                                ? ((recipients.pending.added ?? 0) > 0
                                   ? "This will replace the current recipient list after a backup."
                                   : "Choose a file with at least one valid, available address.")
                                : "Importing appends new addresses after a backup.") }
                ActionButton { theme: page.theme; text: "Cancel"; outline: true; implicitWidth: 90; implicitHeight: 34
                               onClicked: recipients.cancelImport() }
                ActionButton { objectName: "confirmImport"; theme: page.theme; implicitWidth: 120; implicitHeight: 34
                               text: page.replacing ? "Replace list" : "Add " + (recipients.pending.added ?? 0)
                               enabled: (recipients.pending.added ?? 0) > 0 && app.canStart
                               onClicked: recipients.confirmImport() }
            }
        }

        Rectangle {
            Layout.fillWidth: true; visible: recipients.message.length > 0; implicitHeight: note.implicitHeight + 20
            radius: 10; color: recipients.messageIsError ? "#FDECEC" : "#E8F7EF"
            border.color: recipients.messageIsError ? page.theme.danger : page.theme.ok
            Text { id: note; anchors.fill: parent; anchors.margins: 10; wrapMode: Text.Wrap; text: recipients.message
                   color: page.theme.text; font.family: page.theme.font; font.pixelSize: 13 }
        }

        RowLayout {
            visible: !page.previewing
            enabled: !!recipients.summary.file
            Layout.fillWidth: true
            spacing: 8
            ActionButton {
                objectName: "recipientViewToggle"; theme: page.theme; outline: true
                text: page.showingDomains ? "All addresses" : "Domain summary"
                implicitWidth: 140; implicitHeight: 34
                onClicked: page.showingDomains ? page.showAddresses("") : page.showDomains()
            }
            TextField {
                id: search; objectName: "recipientSearch"; Layout.fillWidth: true
                placeholderText: page.showingDomains ? "Search domains" : "Search addresses"; Accessible.name: placeholderText
                selectByMouse: true; onTextEdited: { if (!page.showingDomains) debounce.restart() }
                onAccepted: page.showPage(0)
            }
            ComboBox {
                id: kind; objectName: "recipientFilter"; implicitWidth: 166
                visible: !page.showingDomains
                Accessible.name: "Address filter"
                model: ["All rows", "Unique addresses", "Duplicates (" + (recipients.summary.duplicates ?? 0) + ")",
                        "Invalid (" + (recipients.summary.invalid ?? 0) + ")", "Needs review"]
                onActivated: page.showPage(0)
            }
            ComboBox {
                id: domain; objectName: "recipientDomain"; implicitWidth: Math.min(280, page.width * 0.35)
                visible: !page.showingDomains
                Accessible.name: "Domain counts by unique address"
                currentIndex: 0
                model: recipients.domains; textRole: "label"; valueRole: "domain"
                onActivated: page.showPage(0)
            }
        }

        AdminTable {
            objectName: "recipientTable"
            Layout.fillWidth: true; Layout.fillHeight: true; theme: page.theme
            scrollWhenNarrow: true; listDetails: true
            clickableRows: page.showingDomains && !page.previewing
            emptyText: page.previewing ? "No problems in this preview."
                                      : recipients.busy ? "Reading list…"
                                      : page.showingDomains ? "No matching domains." : "No matching addresses."
            columns: clickableRows ? [{title: "Email domain", key: "domain", width: 0},
                                      {title: "Unique email IDs", key: "count", width: 140}]
                     : [{title: "Row", key: "row", width: 66}, {title: "Address", key: "email", width: 0},
                      {title: page.previewing ? "Reason skipped" : "Status", key: page.previewing ? "issue" : "category",
                       width: page.previewing ? 300 : 116}].concat(page.previewing ? [] : [
                          {title: "Reason", key: "reason", width: 224}])
            rows: page.previewing ? recipients.pending.problems : clickableRows ? page.domainRows : (recipients.listing.rows ?? [])
            actions: clickableRows ? [{label: "View IDs", op: "viewDomain", width: 100}] : []
            actionsWidth: 100
            onAct: function (op, row) { if (op === "viewDomain") page.showAddresses(row.domain) }
            onRowClicked: function (row) { page.showAddresses(row.domain) }
        }

        Text {
            visible: page.showingDomains && !page.previewing; Layout.fillWidth: true
            color: page.theme.muted; font.family: page.theme.font; wrapMode: Text.Wrap; font.pixelSize: 12
            text: page.domainRows.length + " of " + recipients.domainSummary.length + " domains · "
                  + (recipients.summary.valid ?? 0) + " unique addresses · Select a domain to view its IDs."
        }

        RowLayout {
            visible: !page.previewing && !page.showingDomains
            Layout.fillWidth: true
            Text { Layout.fillWidth: true; color: page.theme.muted; font.family: page.theme.font
                   text: (recipients.listing.matches ?? 0) + " matches · 100 IDs per page"
                   wrapMode: Text.Wrap; font.pixelSize: 12 }
            ActionButton { theme: page.theme; text: "Previous"; implicitWidth: 86; implicitHeight: 32
                           enabled: recipients.listing.page > 0
                           onClicked: page.showPage(recipients.listing.page - 1) }
            SpinBox {
                objectName: "recipientPage"; Accessible.name: "Page number"
                editable: true; from: 1; to: recipients.listing.pages ?? 1
                value: (recipients.listing.page ?? 0) + 1
                onValueModified: page.showPage(value - 1)
            }
            Text { text: "of " + (recipients.listing.pages ?? 1); color: page.theme.text }
            ActionButton { theme: page.theme; text: "Next"; implicitWidth: 68; implicitHeight: 32
                           enabled: recipients.listing.page + 1 < recipients.listing.pages
                           onClicked: page.showPage(recipients.listing.page + 1) }
        }
        Text { visible: !page.previewing; Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
               font.family: page.theme.font; font.pixelSize: 11
               text: "Format checks cover address structure and length. Mailbox existence has not been verified." }
        Text { visible: page.previewing; Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
               font.family: page.theme.font; font.pixelSize: 11
               text: "Preview shows up to 50 problem rows. Counts cover the entire selected file." }
    }
}
