import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Generic table: columns [{title,key,width,numbered?}], rows [{...}], actions [{label,op,tone,show:[status...]}]
Rectangle {
    id: t
    required property var theme
    property var columns: []
    property var rows: []
    property var actions: []
    property string emptyText: "Nothing here."
    property bool listDetails: false
    property bool clickableRows: false
    property int actionsWidth: 250
    // Opt-in (Admin.exe): flexible columns keep flexMinWidth and a too-narrow table scrolls sideways.
    property bool scrollWhenNarrow: false
    property int flexMinWidth: 170
    // Narrower than this, the table scrolls sideways instead of letting header and cells overlap.
    readonly property int minContentWidth: {
        var w = 32 + (actions.length ? actionsWidth + 8 : 0)
        for (var i = 0; i < columns.length; i++) w += (columns[i].width > 0 ? columns[i].width : flexMinWidth) + 8
        return w
    }
    signal act(string op, var row)
    signal rowClicked(var row)

    radius: theme.radius; color: theme.panel; border.color: theme.panelBorder; clip: true

    Flickable {
        id: hscroll
        anchors.fill: parent
        contentWidth: t.scrollWhenNarrow ? Math.max(width, t.minContentWidth) : width; contentHeight: height
        flickableDirection: Flickable.HorizontalFlick; boundsBehavior: Flickable.StopAtBounds; clip: true
        ScrollBar.horizontal: ScrollBar { policy: hscroll.contentWidth > hscroll.width ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff }
    ColumnLayout {
        width: hscroll.contentWidth; height: hscroll.height; spacing: 0
        Rectangle {
            Layout.fillWidth: true; height: 38; color: t.theme.tableHead
            RowLayout {
                anchors.fill: parent; anchors.leftMargin: 16; anchors.rightMargin: 16; spacing: 8
                Repeater {
                    model: t.columns
                    Text { required property var modelData
                           Layout.preferredWidth: modelData.width > 0 ? modelData.width : 0
                           Layout.fillWidth: modelData.width === 0
                           Layout.minimumWidth: modelData.width > 0 ? modelData.width : (t.scrollWhenNarrow ? t.flexMinWidth : 0)
                           elide: Text.ElideRight
                           text: modelData.title; color: t.theme.invertText; font.bold: true; font.family: t.theme.font }
                }
                Item { Layout.preferredWidth: t.actions.length ? t.actionsWidth : 0 }
            }
        }
        ListView {
            id: list
            Layout.fillWidth: true; Layout.fillHeight: true; clip: true
            model: t.rows
            delegate: Rectangle {
                id: rowItem
                required property var modelData
                required property int index
                width: list.width; height: 48
                color: t.clickableRows && rowHover.hovered ? "#EAF4FE" : index % 2 ? "#F6FAFE" : t.theme.panel
                HoverHandler { id: rowHover; enabled: t.clickableRows; cursorShape: Qt.PointingHandCursor }
                TapHandler { enabled: t.clickableRows; onTapped: t.rowClicked(rowItem.modelData) }
                RowLayout {
                    anchors.fill: parent; anchors.leftMargin: 16; anchors.rightMargin: 16; spacing: 8
                    Repeater {
                        model: t.columns
                        Text { required property var modelData
                               Layout.preferredWidth: modelData.width > 0 ? modelData.width : 0
                               Layout.fillWidth: modelData.width === 0
                               Layout.minimumWidth: modelData.width > 0 ? modelData.width : (t.scrollWhenNarrow ? t.flexMinWidth : 0)
                               textFormat: t.listDetails ? Text.PlainText : Text.AutoText
                               ToolTip.visible: t.listDetails && truncated && hover.hovered
                               ToolTip.text: text.replace(/&/g, "&amp;").replace(/</g, "&lt;")
                               HoverHandler { id: hover }
                               text: {
                                   const value = rowItem.modelData[modelData.key]
                                   if (value === null || value === undefined) return ""
                                   return modelData.numbered ? (rowItem.index + 1) + ". " + value : String(value)
                               }
                               elide: Text.ElideRight; color: t.theme.text; font.family: t.theme.font; font.pixelSize: 13 }
                    }
                    Row {
                        Layout.preferredWidth: t.actions.length ? t.actionsWidth : 0
                        layoutDirection: Qt.RightToLeft; spacing: 6
                        Repeater {
                            model: t.actions
                            ActionButton {
                                required property var modelData
                                theme: t.theme; implicitHeight: 32; implicitWidth: modelData.width ? modelData.width : 78
                                visible: !modelData.show || modelData.show.indexOf(rowItem.modelData.status) >= 0
                                text: modelData.label; tone: modelData.tone ? modelData.tone : t.theme.accent
                                outline: modelData.outline === true
                                onClicked: t.act(modelData.op, rowItem.modelData)
                            }
                        }
                    }
                }
            }
            Text { anchors.centerIn: parent; visible: list.count === 0; color: t.theme.muted
                   font.family: t.theme.font; text: t.emptyText }
        }
    }
    }
}
