import QtQuick
import QtQuick.Layouts

Rectangle {
    id: root
    required property var theme
    property string title: ""
    property string value: ""
    property string caption: ""
    property bool clickable: false              // opens a list; shows a hand cursor and a hint
    signal clicked()

    implicitHeight: 92
    radius: theme.radius
    gradient: Gradient {
        GradientStop { position: 0.0; color: root.theme.cardTop }
        GradientStop { position: 1.0; color: root.theme.cardBottom }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 14
        spacing: 2
        Text { text: root.title; color: root.theme.invertText; opacity: 0.9
               font.family: root.theme.font; font.pixelSize: 12 }
        Text { text: root.value; color: root.theme.invertText; font.bold: true
               font.family: root.theme.font; font.pixelSize: 26 }
        Text { text: root.caption; color: root.theme.invertText; opacity: 0.8; elide: Text.ElideRight
               Layout.fillWidth: true; font.family: root.theme.font; font.pixelSize: 11 }
    }
    MouseArea {
        anchors.fill: parent; enabled: root.clickable; hoverEnabled: true
        cursorShape: root.clickable ? Qt.PointingHandCursor : Qt.ArrowCursor
        onClicked: root.clicked()
    }
}
