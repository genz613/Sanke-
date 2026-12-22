import QtQuick
import QtQuick.Controls.Basic

AbstractButton {
    id: root
    required property var theme
    property bool current: false

    implicitHeight: 42
    hoverEnabled: true

    contentItem: Text {
        text: root.text
        font.family: root.theme.font
        font.pixelSize: 14
        font.bold: root.current
        color: root.theme.invertText
        verticalAlignment: Text.AlignVCenter
        leftPadding: 14
    }
    background: Rectangle {
        radius: 10
        color: root.current ? Qt.rgba(1, 1, 1, 0.22) : root.hovered ? Qt.rgba(1, 1, 1, 0.10) : "transparent"
    }
}
