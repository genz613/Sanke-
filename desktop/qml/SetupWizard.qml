import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Dialogs

// Step-by-step workspace setup. First run: every input. Later runs: only what is missing.
Rectangle {
    id: page
    required property var theme
    color: theme.bg
    property int current: 0
    readonly property var steps: app.setupSteps
    readonly property int count: steps.length + 2                      // location + inputs + review
    readonly property bool onLocation: current === 0
    readonly property bool onReview: current === count - 1
    readonly property var step: (!onLocation && !onReview && current - 1 < steps.length) ? steps[current - 1] : null
    readonly property bool allPresent: {
        for (var i = 0; i < steps.length; i++) if (steps[i].required && !steps[i].present) return false
        return true
    }
    function title(i) {
        if (i === 0) return "Workspace"
        if (i === count - 1) return "Review"
        return steps[i - 1].label
    }
    function done(i) {
        if (i === 0) return current > 0
        if (i === count - 1) return false
        return steps[i - 1].present
    }
    onCountChanged: if (current > count - 1) current = count - 1
    property string campaign: app.setupCampaign
    onCampaignChanged: current = 0

    FileDialog {
        id: picker
        property string kind: ""
        fileMode: FileDialog.OpenFiles
        onAccepted: app.importFiles(kind, selectedFiles)
    }

    RowLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 16

        Rectangle {                                                   // step list
            Layout.preferredWidth: 250
            Layout.fillHeight: true
            radius: 18
            gradient: Gradient {
                GradientStop { position: 0.0; color: page.theme.sidebarTop }
                GradientStop { position: 1.0; color: page.theme.sidebarBottom }
            }
            ColumnLayout {
                anchors.fill: parent; anchors.margins: 16; spacing: 8
                Text { text: app.setupMode === "first" ? "Workspace setup" : "Missing files"
                       color: page.theme.invertText; font.bold: true; font.family: page.theme.font
                       font.pixelSize: 18; Layout.bottomMargin: 12 }
                Repeater {
                    model: page.count
                    delegate: Rectangle {
                        required property int index
                        Layout.fillWidth: true; height: 38; radius: 10
                        color: index === page.current ? Qt.rgba(1, 1, 1, 0.22) : "transparent"
                        RowLayout {
                            anchors.fill: parent; anchors.leftMargin: 10; spacing: 10
                            Rectangle {
                                width: 22; height: 22; radius: 11
                                color: page.done(index) ? page.theme.ok : Qt.rgba(1, 1, 1, 0.25)
                                Text { anchors.centerIn: parent; color: page.theme.invertText; font.bold: true
                                       font.family: page.theme.font; font.pixelSize: 11; text: page.done(index) ? "✓" : (index + 1) }
                            }
                            Text { Layout.fillWidth: true; elide: Text.ElideRight; color: page.theme.invertText
                                   font.family: page.theme.font; font.pixelSize: 13; text: page.title(index) }
                        }
                    }
                }
                Item { Layout.fillHeight: true }
                Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.invertText; opacity: 0.85
                       font.family: page.theme.font; font.pixelSize: 11
                       text: "Files are copied into your workspace. Existing files are never replaced, and " +
                             "their contents are not opened by setup." }
                NavButton { theme: page.theme; text: "Sign out"; current: false; Layout.fillWidth: true
                            onClicked: app.signOut() }
            }
        }

        Rectangle {                                                   // step content
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: 18; color: page.theme.panel; border.color: page.theme.panelBorder

            ColumnLayout {
                anchors.fill: parent; anchors.margins: 28; spacing: 14

                Text { text: "Step " + (page.current + 1) + " of " + page.count; color: page.theme.muted
                       font.family: page.theme.font; font.pixelSize: 12 }
                Text { text: page.title(page.current); color: page.theme.text; font.bold: true
                       font.family: page.theme.font; font.pixelSize: 26 }

                // ---- location
                ColumnLayout {
                    visible: page.onLocation; Layout.fillWidth: true; spacing: 10
                    Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.text
                           font.family: page.theme.font; font.pixelSize: 13
                           text: app.setupMode === "first"
                                 ? "Your workspace folder was prepared. Your lists and subjects go here. Mail documents go in Body."
                                 : "Your workspace was found, but some required files are missing. Only those are requested." }
                    Rectangle {
                        Layout.fillWidth: true; implicitHeight: 54; radius: 10; color: page.theme.bg
                        Text { anchors.fill: parent; anchors.margins: 14; verticalAlignment: Text.AlignVCenter
                               elide: Text.ElideMiddle; color: page.theme.accentDark; font.bold: true
                               font.family: page.theme.font; font.pixelSize: 14; text: app.workspaceRoot }
                    }
                    Text { text: "Campaign"; color: page.theme.muted; font.family: page.theme.font; font.pixelSize: 12 }
                    Text { text: app.setupCampaign; color: page.theme.text; font.family: page.theme.font
                           font.pixelSize: 14; textFormat: Text.PlainText }
                }

                // ---- one input
                ColumnLayout {
                    visible: page.step !== null; Layout.fillWidth: true; spacing: 10
                    Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.text
                           font.family: page.theme.font; font.pixelSize: 13
                           text: page.step ? ("Accepted: " + page.step.types + ". " +
                                 (page.step.required ? "Required." : "Optional: you can skip this step.")) : "" }
                    Rectangle {
                        Layout.fillWidth: true; implicitHeight: 64; radius: 10
                        color: page.step && page.step.present ? Qt.rgba(0.18, 0.71, 0.49, 0.12) : page.theme.bg
                        border.color: page.step && page.step.present ? page.theme.ok : page.theme.panelBorder
                        RowLayout {
                            anchors.fill: parent; anchors.margins: 14; spacing: 12
                            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; font.family: page.theme.font
                                   font.pixelSize: 13; color: page.step && page.step.present ? page.theme.ok : page.theme.muted
                                   text: !page.step ? "" : page.step.imported.length > 0
                                         ? "Imported: " + page.step.imported
                                         : (page.step.present ? "Already in your workspace." : "Nothing imported yet.") }
                            ActionButton { theme: page.theme; text: "Choose files…"
                                           onClicked: { picker.kind = page.step.kind
                                                        picker.nameFilters = page.step.filters
                                                        picker.open() } }
                        }
                    }
                }

                // ---- review
                ColumnLayout {
                    visible: page.onReview; Layout.fillWidth: true; spacing: 8
                    Repeater {
                        model: page.steps
                        delegate: RowLayout {
                            required property var modelData
                            spacing: 10
                            Text { font.pixelSize: 14; font.bold: true
                                   color: modelData.present ? page.theme.ok : (modelData.required ? page.theme.danger : page.theme.muted)
                                   text: modelData.present ? "✓" : (modelData.required ? "✗" : "–") }
                            Text { font.family: page.theme.font; font.pixelSize: 13; color: page.theme.text
                                   text: modelData.label + (modelData.present ? "" : (modelData.required ? " — missing" : " — skipped")) }
                        }
                    }
                    Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: page.theme.muted
                           font.family: page.theme.font; font.pixelSize: 12; Layout.topMargin: 6
                           text: "Finishing checks every required file again, saves this workspace for your account " +
                                 "and opens the dashboard. Next time you sign in, setup is skipped unless a file goes missing." }
                }

                Text { Layout.fillWidth: true; wrapMode: Text.Wrap
                       visible: app.setupMessage.length > 0 && (!page.onReview || app.setupMessageError)
                       text: app.setupMessage; font.family: page.theme.font; font.pixelSize: 12
                       color: app.setupMessageError ? page.theme.danger : page.theme.ok }

                Item { Layout.fillHeight: true }

                RowLayout {
                    Layout.fillWidth: true; spacing: 10
                    ActionButton { theme: page.theme; text: "Back"; outline: true; tone: page.theme.accentDark
                                   enabled: page.current > 0; onClicked: page.current-- }
                    Item { Layout.fillWidth: true }
                    ActionButton { theme: page.theme; text: "Check again"; outline: true; tone: page.theme.accentDark
                                   visible: app.setupCampaign.length === 0; onClicked: app.recheckWorkspace() }
                    ActionButton {
                        theme: page.theme
                        visible: !page.onReview && app.setupCampaign.length > 0
                        text: page.step && !page.step.required && !page.step.present ? "Skip" : "Next"
                        enabled: !page.step || page.step.present || !page.step.required
                        onClicked: page.current++
                    }
                    ActionButton { theme: page.theme; visible: page.onReview; tone: page.theme.ok
                                   text: "Finish and open dashboard"; enabled: page.allPresent
                                   onClicked: app.finishSetup() }
                }
            }
        }
    }
}
