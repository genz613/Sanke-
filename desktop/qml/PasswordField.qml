import QtQuick
import QtQuick.Controls

// A password TextField with an eye button that shows / hides what was typed.
TextField {
    id: field
    property bool revealed: false
    property bool revealAllowed: true
    signal revealRequested()
    echoMode: revealed ? TextInput.Normal : TextInput.Password
    selectByMouse: true
    rightPadding: eye.width + 8

    AbstractButton {
        id: eye
        objectName: "passwordEye"
        anchors.right: parent.right; anchors.rightMargin: 4; anchors.verticalCenter: parent.verticalCenter
        width: 32; height: 28
        focusPolicy: Qt.NoFocus                      // clicking it keeps the caret in the field
        enabled: field.enabled
        hoverEnabled: true
        Accessible.name: field.revealed ? "Hide password" : "Show password"
        ToolTip.visible: hovered; ToolTip.delay: 500
        ToolTip.text: "Show or hide password"   // a shown ToolTip does not re-read its text
        onClicked: {
            if (field.revealAllowed) field.revealed = !field.revealed
            else field.revealRequested()
        }
        contentItem: Text {
            text: field.revealed ? "\uED1A" : "\uE7B3"    // Segoe MDL2 Assets: Hide / RedEye
            font.family: "Segoe MDL2 Assets"; font.pixelSize: 16
            color: eye.hovered ? "#1E6FC0" : "#5B6B7F"
            horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle { radius: 6; color: eye.hovered ? "#EEF5FC" : "transparent" }
    }
}
