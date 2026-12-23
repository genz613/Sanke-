import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// User Dashboard ("Automation"), laid out like the user's wireframe:
//   graph (week / month / year)            | Play  Pause  Stop, Print Report, Edit Report
//   Total Senders | Total Recipients | Blocked / Problems / Limit Reached
//   List of Used Senders                   | List of Blocked / Problem / Limit Reached
// Every figure is computed on this computer from the workspace files and the engine's own databases;
// nothing here calls the server. Test-mode (simulated) runs never write those databases.
Item {
    id: page
    required property var theme
    readonly property var cards: reports.dashboard.cards ?? ({})
    readonly property var chart: reports.chart
    readonly property var buckets: chart.buckets ?? []
    readonly property var totals: chart.totals ?? ({})
    property bool showConfirmed: true
    property bool showUnconfirmed: true
    property bool showFailed: true
    property var usedRows: []
    property var problemRows: []
    property string problemCategory: "all"

    function n(v) { return v === undefined || v === null ? 0 : v }
    function shown(b) { return (showConfirmed ? b.confirmed : 0) + (showUnconfirmed ? b.unconfirmed : 0)
                               + (showFailed ? b.failed : 0) }
    readonly property int peak: Math.max(1, ...buckets.map(b => shown(b)))
    function reloadLists() {
        usedRows = reports.usedSenders(usedSearch.text)
        problemRows = reports.problemRows(problemCategory, problemSearch.text)
    }
    function showProblems(category) { problemCategory = category; reloadLists() }

    // Local figures: refreshed while the page is visible and after every engine state change.
    Timer { interval: 30000; repeat: true; triggeredOnStart: true; running: page.visible && app.stage === "dashboard"
            onTriggered: reports.refreshDashboard() }
    Connections { target: app; function onStateChanged() { reports.refreshDashboard() } }
    Connections { target: reports; function onDashboardChanged() { page.reloadLists() } }

    component Panel: Rectangle {
        property string heading: ""
        default property alias content: body.data
        radius: page.theme.radius; color: page.theme.panel; border.color: page.theme.panelBorder
        ColumnLayout {
            id: body; anchors.fill: parent; anchors.margins: 14; spacing: 8
            Text { text: heading; visible: heading.length > 0; color: page.theme.accentDark; font.bold: true
                   font.family: page.theme.font; font.pixelSize: 15; Layout.fillWidth: true; elide: Text.ElideRight }
        }
    }
    component Small: Text { color: page.theme.muted; font.family: page.theme.font; font.pixelSize: 12 }
    component Chip: ActionButton { fontSize: 12; implicitHeight: 28; implicitWidth: Math.max(56, contentItem.implicitWidth + 22) }
    component RoundButton: Button {
        id: rb
        property color tone: page.theme.accent
        property string glyph: ""
        implicitWidth: 52; implicitHeight: 52; hoverEnabled: true
        opacity: enabled ? 1.0 : 0.35
        contentItem: Text { text: rb.glyph; color: rb.tone; font.family: "Segoe UI Symbol"; font.pixelSize: 20
                            horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter }
        background: Rectangle { radius: width / 2; border.width: 2; border.color: rb.tone
                                color: rb.down ? Qt.rgba(rb.tone.r, rb.tone.g, rb.tone.b, 0.22)
                                       : rb.hovered ? Qt.rgba(rb.tone.r, rb.tone.g, rb.tone.b, 0.10) : page.theme.panel }
        ToolTip.visible: hovered && ToolTip.text.length > 0; ToolTip.delay: 400
    }

    ScrollView {
        id: scroller
        anchors.fill: parent
        contentWidth: availableWidth
        clip: true

        ColumnLayout {
            width: scroller.availableWidth
            // Below about 640 px the page scrolls instead of squeezing the lists away.
            height: Math.max(scroller.availableHeight, 640)
            spacing: 14

            RowLayout {
                Layout.fillWidth: true
                Text { objectName: "dashboardTitle"; text: "Automation"; color: page.theme.text; font.bold: true
                       font.family: page.theme.font; font.pixelSize: 30; Layout.fillWidth: true }
                Rectangle {
                    radius: 14; height: 28; width: modeLabel.implicitWidth + 24
                    color: app.mode === "live" ? page.theme.danger : page.theme.accent
                    Text { id: modeLabel; anchors.centerIn: parent; color: page.theme.invertText; font.bold: true
                           font.family: page.theme.font; font.pixelSize: 12
                           text: app.mode === "live" ? "LIVE MODE" : "TEST MODE (nothing is sent)" }
                }
            }

            Rectangle {
                Layout.fillWidth: true
                visible: app.message.length > 0
                implicitHeight: msg.implicitHeight + 20
                radius: 10; color: "#FFF4E5"; border.color: page.theme.warn
                Text { id: msg; anchors.fill: parent; anchors.margins: 10; wrapMode: Text.Wrap
                       text: app.message; color: page.theme.text; font.family: page.theme.font; font.pixelSize: 13 }
            }

            // ------------------------------------------------ graph | controls
            RowLayout {
                Layout.fillWidth: true; Layout.preferredHeight: 270; Layout.minimumHeight: 240; spacing: 14

                Panel {
                    id: chartBox; objectName: "chartPanel"
                    Layout.fillWidth: true; Layout.fillHeight: true
                    RowLayout {
                        Layout.fillWidth: true; spacing: 6
                        Text { text: "Recipients processed"; color: page.theme.accentDark; font.bold: true
                               font.family: page.theme.font; font.pixelSize: 15 }
                        Small { objectName: "chartLabel"; text: "· " + (page.chart.label ?? "")
                                + (page.chart.campaign ? " · " + page.chart.campaign : ""); Layout.fillWidth: true
                                elide: Text.ElideRight }
                        Chip { objectName: "period_week"; theme: page.theme; text: "Week"
                               outline: page.chart.kind !== "week"; onClicked: reports.setChartKind("week") }
                        Chip { objectName: "period_month"; theme: page.theme; text: "Month"
                               outline: page.chart.kind !== "month"; onClicked: reports.setChartKind("month") }
                        Chip { objectName: "period_year"; theme: page.theme; text: "Year"
                               outline: page.chart.kind !== "year"; onClicked: reports.setChartKind("year") }
                        Chip { theme: page.theme; text: "‹"; outline: true; implicitWidth: 32; onClicked: reports.shiftChart(-1) }
                        Chip { theme: page.theme; text: "›"; outline: true; implicitWidth: 32; onClicked: reports.shiftChart(1) }
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 14
                        Repeater {
                            model: [["Confirmed", page.theme.accent, "confirmed", page.showConfirmed],
                                    ["Not confirmed", page.theme.warn, "unconfirmed", page.showUnconfirmed],
                                    ["Failed (not sent)", page.theme.danger, "failed", page.showFailed]]
                            RowLayout {
                                required property var modelData
                                visible: modelData[3]; spacing: 5
                                Rectangle { width: 10; height: 10; radius: 2; color: modelData[1] }
                                Small { text: modelData[0] + " " + page.n(page.totals[modelData[2]]) }
                            }
                        }
                        Item { Layout.fillWidth: true }
                        Small { objectName: "chartTotal"; text: "Total " + page.n(page.totals.processed); font.bold: true
                                color: page.theme.text }
                    }
                    Item {
                        id: plot; objectName: "chartPlot"
                        Layout.fillWidth: true; Layout.fillHeight: true
                        readonly property real gap: page.buckets.length > 14 ? 2 : 8
                        readonly property real barW: Math.max(3, (width - gap * (page.buckets.length - 1))
                                                              / Math.max(1, page.buckets.length))
                        Small { anchors.right: parent.right; anchors.top: parent.top; text: "max " + page.peak
                                visible: page.peak > 1; font.pixelSize: 10 }
                        Row {
                            anchors.fill: parent; anchors.bottomMargin: 18; anchors.topMargin: 14; spacing: plot.gap
                            Repeater {
                                model: page.buckets
                                Item {
                                    id: bar
                                    required property var modelData
                                    required property int index
                                    readonly property int total: page.shown(modelData)
                                    width: plot.barW; height: parent.height
                                    Column {
                                        anchors.bottom: parent.bottom; width: parent.width
                                        Rectangle { width: parent.width; color: page.theme.danger
                                                    height: page.showFailed ? bar.height * bar.modelData.failed / page.peak : 0 }
                                        Rectangle { width: parent.width; color: page.theme.warn
                                                    height: page.showUnconfirmed ? bar.height * bar.modelData.unconfirmed / page.peak : 0 }
                                        Rectangle { width: parent.width; color: page.theme.accent
                                                    height: page.showConfirmed ? bar.height * bar.modelData.confirmed / page.peak : 0 }
                                    }
                                    Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 1
                                                color: page.theme.panelBorder; visible: bar.total === 0 }
                                    Text { anchors.horizontalCenter: parent.horizontalCenter; anchors.bottom: parent.bottom
                                           anchors.bottomMargin: bar.height * bar.total / page.peak + 2
                                           visible: bar.total > 0 && page.buckets.length <= 14; text: bar.total
                                           color: page.theme.text; font.family: page.theme.font; font.pixelSize: 10 }
                                    Text { anchors.horizontalCenter: parent.horizontalCenter; anchors.top: parent.bottom
                                           anchors.topMargin: 3; text: bar.modelData.label
                                           visible: page.buckets.length <= 14 || bar.index === 0 || (bar.index + 1) % 5 === 0
                                           color: page.theme.muted; font.family: page.theme.font; font.pixelSize: 10 }
                                    MouseArea { id: hover; anchors.fill: parent; hoverEnabled: true }
                                    ToolTip.visible: hover.containsMouse
                                    ToolTip.text: bar.modelData.key + ": " + bar.modelData.confirmed + " confirmed, "
                                                  + bar.modelData.unconfirmed + " not confirmed, " + bar.modelData.failed + " failed"
                                }
                            }
                        }
                        Small { anchors.centerIn: parent; visible: page.n(page.totals.processed) === 0
                                text: page.chart.label ? "No recorded run in this period." : "Sign in to see your figures." }
                    }
                }

                ColumnLayout {
                    // fixed width: children fill it, but it must not take the graph's width
                    Layout.fillWidth: false; Layout.preferredWidth: 200; Layout.maximumWidth: 200
                    Layout.fillHeight: true; spacing: 10
                    RowLayout {
                        Layout.alignment: Qt.AlignHCenter; spacing: 10
                        RoundButton { objectName: "playButton"; glyph: "▶"; tone: page.theme.ok
                                      enabled: !app.checkRunning && (app.canStart || app.canResume)
                                      ToolTip.text: app.canResume ? "Resume" : app.mode === "live" ? "Start live mailing" : "Start test"
                                      onClicked: app.canResume ? app.resume() : app.start() }
                        RoundButton { objectName: "pauseButton"; glyph: "❚❚"; tone: page.theme.warn; enabled: app.canPause
                                      ToolTip.text: "Pause at the next safe point"; onClicked: app.pause() }
                        RoundButton { objectName: "stopButton"; glyph: "■"; tone: page.theme.danger; enabled: app.canStop
                                      ToolTip.text: "Stop at the next safe point"; onClicked: app.stop() }
                    }
                    Text { objectName: "engineState"; Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
                           wrapMode: Text.Wrap; color: page.theme.text; font.family: page.theme.font; font.pixelSize: 13
                           text: app.stateLabel + (app.state === "paused" ? " · " + app.pausedWorkers + " held safely" : "") }
                    ActionButton { objectName: "printReport"; theme: page.theme; text: "Print Report"; Layout.fillWidth: true
                                   onClicked: printPopup.open() }
                    ActionButton { objectName: "editReport"; theme: page.theme; text: "Edit Report"; outline: true
                                   Layout.fillWidth: true; onClicked: editPopup.open() }
                    ActionButton { theme: page.theme; Layout.fillWidth: true; outline: true; tone: page.theme.accentDark
                                   text: app.mode === "live" ? "Switch to Test" : "Switch to Live"
                                   enabled: app.canStart; visible: app.liveAllowed || app.mode === "live"
                                   onClicked: app.setMode(app.mode === "live" ? "test" : "live") }
                    Item { Layout.fillHeight: true }
                }
            }

            // ------------------------------------------------ three cards
            RowLayout {
                Layout.fillWidth: true; spacing: 14
                StatCard { objectName: "cardSenders"; implicitHeight: 104; Layout.fillWidth: true; Layout.preferredWidth: 1; theme: page.theme
                           title: "Total Senders Count"; value: page.n(page.cards.sender_ids); caption: "valid IDs in the sender lists" }
                StatCard { objectName: "cardRecipients"; implicitHeight: 104; Layout.fillWidth: true; Layout.preferredWidth: 1; theme: page.theme
                           title: "Total Recipients Count"; value: page.n(page.cards.recipients)
                           caption: "valid addresses in the recipient lists" }
                StatCard {
                    objectName: "cardProblems"; implicitHeight: 104; Layout.fillWidth: true; Layout.preferredWidth: 1; theme: page.theme
                    title: "Blocked / Problems / Limit Reached"
                    value: page.n(page.cards.blocked) + page.n(page.cards.other_problems) + page.n(page.cards.limit_reached)
                    caption: ""
                    RowLayout {
                        anchors.left: parent.left; anchors.right: parent.right; anchors.bottom: parent.bottom
                        anchors.margins: 12; spacing: 6; z: 2
                        Repeater {
                            model: [["Blocked", "blocked"], ["Problems", "other_problems"], ["Limit", "limit_reached"]]
                            Rectangle {
                                id: seg
                                required property var modelData
                                objectName: "seg_" + modelData[1]
                                Layout.fillWidth: true; height: 22; radius: 11
                                color: page.problemCategory === modelData[1] ? Qt.rgba(1, 1, 1, 0.38) : Qt.rgba(1, 1, 1, 0.18)
                                Text { anchors.centerIn: parent; color: page.theme.invertText; font.family: page.theme.font
                                       font.pixelSize: 11; font.bold: true
                                       text: seg.modelData[0] + " " + page.n(page.cards[seg.modelData[1]]) }
                                MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor
                                            onClicked: page.showProblems(page.problemCategory === seg.modelData[1]
                                                                         ? "all" : seg.modelData[1]) }
                            }
                        }
                    }
                }
            }

            // ------------------------------------------------ two lists
            RowLayout {
                Layout.fillWidth: true; Layout.fillHeight: true; Layout.minimumHeight: 240; spacing: 14

                Panel {
                    objectName: "usedPanel"; heading: "List of Used Senders (" + page.usedRows.length + ")"
                    Layout.fillWidth: true; Layout.fillHeight: true; Layout.preferredWidth: 1
                    TextField { id: usedSearch; objectName: "usedSearch"; Layout.fillWidth: true; implicitHeight: 32
                                placeholderText: "Search sender e-mail ID"; selectByMouse: true
                                font.family: page.theme.font; font.pixelSize: 12; onTextChanged: page.reloadLists() }
                    Rectangle {
                        Layout.fillWidth: true; implicitHeight: 26; radius: 6; color: page.theme.tableHead
                        RowLayout {
                            anchors.fill: parent; anchors.leftMargin: 8; anchors.rightMargin: 8; spacing: 6
                            Text { text: "Sender e-mail ID"; Layout.fillWidth: true; color: "white"; font.bold: true; font.pixelSize: 11; font.family: page.theme.font }
                            Text { text: "Status"; Layout.preferredWidth: 104; color: "white"; font.bold: true; font.pixelSize: 11; font.family: page.theme.font }
                            Text { text: "Last run"; Layout.preferredWidth: 54; color: "white"; font.bold: true; font.pixelSize: 11; font.family: page.theme.font }
                            Text { text: "Last activity"; Layout.preferredWidth: 104; color: "white"; font.bold: true; font.pixelSize: 11; font.family: page.theme.font }
                        }
                    }
                    ListView {
                        objectName: "usedList"; Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                        model: page.usedRows
                        ScrollBar.vertical: ScrollBar { }
                        delegate: Rectangle {
                            id: usedRow
                            required property var modelData
                            required property int index
                            width: ListView.view.width; height: 30; color: index % 2 ? "#F6FAFE" : "white"
                            RowLayout {
                                anchors.fill: parent; anchors.leftMargin: 8; anchors.rightMargin: 8; spacing: 6
                                Text { text: usedRow.modelData.email; Layout.fillWidth: true; elide: Text.ElideRight
                                       color: page.theme.text; font.family: page.theme.font; font.pixelSize: 12 }
                                Text { text: usedRow.modelData.label; Layout.preferredWidth: 104; elide: Text.ElideRight
                                       color: page.theme.text; font.family: page.theme.font; font.pixelSize: 12 }
                                Text { text: usedRow.modelData.last_run_recipients; Layout.preferredWidth: 54
                                       color: page.theme.text; font.family: page.theme.font; font.pixelSize: 12 }
                                Text { text: usedRow.modelData.last_activity; Layout.preferredWidth: 104; elide: Text.ElideRight
                                       color: page.theme.muted; font.family: page.theme.font; font.pixelSize: 11 }
                            }
                        }
                        Small { anchors.centerIn: parent; visible: parent.count === 0
                                text: usedSearch.text.length ? "No used sender matches the search." : "No sender has been used yet." }
                    }
                }

                Panel {
                    objectName: "problemPanel"
                    heading: "List of Blocked / Problem / Limit Reached (" + page.problemRows.length + ")"
                    Layout.fillWidth: true; Layout.fillHeight: true; Layout.preferredWidth: 1
                    RowLayout {
                        Layout.fillWidth: true; spacing: 8
                        TextField { id: problemSearch; objectName: "problemSearch"; Layout.fillWidth: true; implicitHeight: 32
                                    placeholderText: "Search e-mail ID or reason"; selectByMouse: true
                                    font.family: page.theme.font; font.pixelSize: 12; onTextChanged: page.reloadLists() }
                        ComboBox {
                            objectName: "problemCategory"; implicitWidth: 150; implicitHeight: 32
                            font.family: page.theme.font; font.pixelSize: 12
                            textRole: "text"; valueRole: "value"
                            model: [{text: "All problems", value: "all"}, {text: "Blocked", value: "blocked"},
                                    {text: "Limit reached", value: "limit_reached"},
                                    {text: "Verification / sign-in", value: "other_problems"}]
                            currentIndex: Math.max(0, indexOfValue(page.problemCategory))
                            onActivated: page.showProblems(currentValue)
                        }
                    }
                    // Re-authentication before any password is shown or copied (open for 2 minutes).
                    RowLayout {
                        Layout.fillWidth: true; spacing: 8; visible: !credentials.unlocked
                        Small { text: "Password access:" }
                        PasswordField { id: unlockField; objectName: "unlockField"; Layout.fillWidth: true; implicitHeight: 30
                                        placeholderText: "Your account password"; font.pixelSize: 12
                                        onAccepted: if (credentials.unlock(text)) text = "" }
                        Chip { theme: page.theme; text: "Confirm"; enabled: unlockField.text.length > 0
                               onClicked: if (credentials.unlock(unlockField.text)) unlockField.text = "" }
                    }
                    Small { Layout.fillWidth: true; visible: credentials.message.length > 0; text: credentials.message
                            wrapMode: Text.Wrap }
                    ListView {
                        id: problemList; objectName: "problemList"
                        Layout.fillWidth: true; Layout.fillHeight: true; clip: true; spacing: 4
                        model: page.problemRows
                        ScrollBar.vertical: ScrollBar { }
                        delegate: Rectangle {
                            id: rowItem
                            required property var modelData
                            property string secret: ""
                            width: ListView.view.width; height: 62; radius: 8; color: "#F6FAFE"; border.color: page.theme.panelBorder
                            Connections { target: credentials; function onChanged() { if (!credentials.unlocked) rowItem.secret = "" } }
                            RowLayout {
                                anchors.fill: parent; anchors.margins: 6; spacing: 8
                                ColumnLayout {
                                    Layout.fillWidth: true; Layout.preferredWidth: 1; spacing: 1
                                    Text { text: rowItem.modelData.email; color: page.theme.text; font.bold: true; elide: Text.ElideRight
                                           Layout.fillWidth: true; font.family: page.theme.font; font.pixelSize: 12 }
                                    Text { text: rowItem.modelData.label; elide: Text.ElideRight; Layout.fillWidth: true
                                           color: rowItem.modelData.status === "limit_reached" ? "#B26A00" : page.theme.danger
                                           font.family: page.theme.font; font.pixelSize: 11; font.bold: true }
                                    Small { text: (rowItem.modelData.failure_reason || "no reason recorded") + " · " + rowItem.modelData.campaign
                                            elide: Text.ElideRight; Layout.fillWidth: true; font.pixelSize: 11 }
                                }
                                ColumnLayout {
                                    spacing: 3; Layout.fillWidth: false; Layout.preferredWidth: 92; Layout.maximumWidth: 92
                                    Text { text: rowItem.secret.length ? rowItem.secret : "••••••••"; color: page.theme.text
                                           font.family: "Consolas"; font.pixelSize: 12; Layout.fillWidth: true; elide: Text.ElideRight }
                                    Chip { objectName: "showPassword"; theme: page.theme; outline: true; implicitHeight: 24
                                           Layout.fillWidth: true; enabled: credentials.unlocked
                                           text: rowItem.secret.length ? "Hide" : "Show"
                                           onClicked: rowItem.secret = rowItem.secret.length ? ""
                                                      : credentials.reveal(rowItem.modelData.campaign, rowItem.modelData.email) }
                                }
                                ColumnLayout {
                                    spacing: 3; Layout.fillWidth: false; Layout.preferredWidth: 112; Layout.maximumWidth: 112
                                    Chip { objectName: "copyEmail"; theme: page.theme; text: "Copy Email"; implicitHeight: 24
                                           Layout.fillWidth: true; onClicked: credentials.copyText(rowItem.modelData.email) }
                                    Chip { objectName: "copyPassword"; theme: page.theme; text: "Copy Password"; outline: true
                                           implicitHeight: 24; Layout.fillWidth: true; enabled: credentials.unlocked
                                           onClicked: credentials.copyPassword(rowItem.modelData.campaign, rowItem.modelData.email) }
                                }
                            }
                        }
                        Small { anchors.centerIn: parent; visible: parent.count === 0
                                text: problemSearch.text.length ? "No sender matches the search." : "No problem senders." }
                    }
                }
            }
        }
    }

    // ------------------------------------------------ Print Report: sender sheet image
    Popup {
        id: printPopup; objectName: "printPopup"
        property string note: ""
        anchors.centerIn: Overlay.overlay; modal: true; padding: 20; width: 480
        onOpened: { note = ""; reportPassword.text = "" }
        onClosed: reportPassword.text = ""
        background: Rectangle { radius: 14; color: page.theme.panel; border.color: page.theme.panelBorder }
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            Text { text: "Print Report"; font.bold: true; font.pixelSize: 18; font.family: page.theme.font; color: page.theme.text }
            Small { Layout.fillWidth: true; wrapMode: Text.Wrap
                   text: "Save a screenshot of the sender list with the passwords hidden. Each export replaces Sender Report.png in the workspace’s Report folder." }
            RowLayout {
                Layout.fillWidth: true; spacing: 8; visible: !credentials.unlocked
                PasswordField { id: reportPassword; objectName: "reportPassword"; Layout.fillWidth: true
                                placeholderText: "Your account password"
                                onAccepted: if (credentials.unlock(text)) text = "" }
                ActionButton { theme: page.theme; text: "Confirm"; enabled: reportPassword.text.length > 0
                               onClicked: if (credentials.unlock(reportPassword.text)) reportPassword.text = "" }
            }
            Small { Layout.fillWidth: true; wrapMode: Text.Wrap
                    visible: !credentials.unlocked && credentials.message.length > 0; text: credentials.message }
            RowLayout {
                Layout.fillWidth: true; spacing: 8
                ActionButton { objectName: "printSenderReport"; theme: page.theme; text: "Print"
                               enabled: credentials.unlocked; onClicked: printPopup.note = reports.saveSenderReport(true) }
                ActionButton { objectName: "saveSenderReport"; theme: page.theme; text: "Save Image"; outline: true
                               enabled: credentials.unlocked; onClicked: printPopup.note = reports.saveSenderReport(false) }
                Item { Layout.fillWidth: true }
                ActionButton { theme: page.theme; text: "Close"; outline: true; implicitWidth: 80; onClicked: printPopup.close() }
            }
            Small { Layout.fillWidth: true; wrapMode: Text.Wrap; visible: printPopup.note.length > 0; text: printPopup.note
                    color: page.theme.text }
        }
    }

    // ------------------------------------------------ Edit Report: what the graph shows (never the data)
    Popup {
        id: editPopup; objectName: "editPopup"
        anchors.centerIn: Overlay.overlay; modal: true; padding: 20; width: 500
        background: Rectangle { radius: 14; color: page.theme.panel; border.color: page.theme.panelBorder }
        ColumnLayout {
            anchors.fill: parent; spacing: 10
            Text { text: "Edit Report"; font.bold: true; font.pixelSize: 18; font.family: page.theme.font; color: page.theme.text }
            Small { text: "Period" }
            RowLayout {
                spacing: 6
                Repeater {
                    model: [["Week", "week"], ["Month", "month"], ["Year", "year"]]
                    Chip { required property var modelData; theme: page.theme; text: modelData[0]
                           outline: page.chart.kind !== modelData[1]; onClicked: reports.setChartKind(modelData[1]) }
                }
            }
            Small { text: "Date range" }
            RowLayout {
                Layout.fillWidth: true; spacing: 6
                Chip { theme: page.theme; text: "‹ Previous"; outline: true; onClicked: reports.shiftChart(-1) }
                Text { text: page.chart.label ?? ""; Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
                       font.bold: true; font.family: page.theme.font; font.pixelSize: 13; color: page.theme.text }
                Chip { theme: page.theme; text: "Next ›"; outline: true; onClicked: reports.shiftChart(1) }
                Chip { theme: page.theme; text: "Current"; onClicked: reports.chartToday() }
            }
            Small { text: "Campaign" }
            ComboBox {
                objectName: "chartCampaign"; Layout.fillWidth: true; implicitHeight: 34; font.family: page.theme.font
                enabled: !app.liveAllowed
                model: app.liveAllowed ? [app.userName] : ["All campaigns"].concat(reports.chartCampaigns)
                currentIndex: !app.liveAllowed && page.chart.campaign ? reports.chartCampaigns.indexOf(page.chart.campaign) + 1 : 0
                onActivated: function (i) { reports.setChartCampaign(i === 0 ? "" : reports.chartCampaigns[i - 1]) }
            }
            Small { text: "Show" }
            RowLayout {
                spacing: 12
                CheckBox { objectName: "showConfirmedBox"; text: "Confirmed"; checked: page.showConfirmed
                           onToggled: page.showConfirmed = checked }
                CheckBox { text: "Not confirmed"; checked: page.showUnconfirmed; onToggled: page.showUnconfirmed = checked }
                CheckBox { text: "Failed"; checked: page.showFailed; onToggled: page.showFailed = checked }
            }
            Small { Layout.fillWidth: true; wrapMode: Text.Wrap
                    text: "These settings change only what the graph shows. Recorded automation results cannot be edited. "
                          + "\"Confirmed\" means Outlook confirmed the send, not inbox delivery; test-mode runs are never counted." }
            ActionButton { theme: page.theme; text: "Done"; Layout.alignment: Qt.AlignRight; onClicked: editPopup.close() }
        }
    }
}
