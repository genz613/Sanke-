import QtQuick
import QtQuick.Controls.Basic

Button {
    id: root
    required property var theme
    property color tone: theme.accent
    property bool outline: false
    property int fontSize: 14

    implicitHeight: 40
    implicitWidth: Math.max(96, label.implicitWidth + 36)
    hoverEnabled: true
    opacity: enabled ? 1.0 : 0.45

    contentItem: Text {
        id: label
        text: root.text
        font.family: root.theme.font
        font.pixelSize: root.fontSize
        font.bold: true
        color: root.outline ? root.tone : root.theme.invertText
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
    }
    background: Rectangle {
        radius: 10
        color: root.outline ? (root.hovered ? Qt.rgba(root.tone.r, root.tone.g, root.tone.b, 0.10) : "transparent")
                            : (root.down ? Qt.darker(root.tone, 1.2) : root.hovered ? Qt.lighter(root.tone, 1.08) : root.tone)
        border.width: root.outline ? 1.5 : 0
        border.color: root.tone
    }
}
