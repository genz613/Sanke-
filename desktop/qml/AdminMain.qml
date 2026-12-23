import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ApplicationWindow {
    id: win
    width: 1280
    height: 800
    minimumWidth: 1040
    minimumHeight: 640
    visible: true
    title: "Mail Automation Admin"
    color: theme.bg

    Theme { id: theme }
    readonly property var appTheme: theme   // for delegates, where "theme" names their own property
    // 0: dashboard / user list (filtered by section), 1: devices, 2: audit log, 3: one user's details,
    // 4: password change requests
    property int pageIndex: 0
    property var pendingAct: null      // {op, id, text, reason}
    property string passwordStamp: ""  // when the password request being approved was made
    readonly property var sections: ({ all: "All Users", active: "Active Users Today", approved: "Approved Users",
                                       pending: "Not Approved Users", blocked: "Blocked Users", paused: "Paused Users" })

    function ask(op, id, text, reason) { pendingAct = { op: op, id: id, text: text, reason: reason === true }
                                         reasonField.text = ""; confirm.open() }
    function show(section) { app.setFilter(section); app.setSearch(""); search.text = ""; pageIndex = 0 }
    function count(key) { return app.summary[key] ?? 0 }

    RowLayout {
        anchors.fill: parent; anchors.margins: 16; spacing: 16
        visible: app.signedIn

        Rectangle {
            Layout.preferredWidth: 232; Layout.fillHeight: true; radius: 18
            gradient: Gradient {
                GradientStop { position: 0.0; color: theme.sidebarTop }
                GradientStop { position: 1.0; color: theme.sidebarBottom }
            }
            ColumnLayout {
                anchors.fill: parent; anchors.margins: 14; spacing: 4
                Text { text: "Mail Automation Admin"; color: theme.invertText; font.bold: true; font.family: theme.font
                       font.pixelSize: 17; Layout.topMargin: 6; Layout.bottomMargin: 16 }
                NavButton { objectName: "navDashboard"; theme: theme; text: "Dashboard"; Layout.fillWidth: true
                            current: win.pageIndex === 0 && app.filter === "all"; onClicked: win.show("all") }
                NavButton { objectName: "navUsers"; theme: theme; text: "All Users"; Layout.fillWidth: true
                            current: win.pageIndex === 3; onClicked: win.show("all") }
                NavButton { objectName: "navApproved"; theme: theme; text: "Approved Users"; Layout.fillWidth: true
                            current: win.pageIndex === 0 && app.filter === "approved"; onClicked: win.show("approved") }
                NavButton { objectName: "navPending"; theme: theme; text: "Not Approved Users (" + win.count("pending") + ")"
                            Layout.fillWidth: true; current: win.pageIndex === 0 && app.filter === "pending"
                            onClicked: win.show("pending") }
                NavButton { objectName: "navBlocked"; theme: theme; text: "Blocked Users"; Layout.fillWidth: true
                            current: win.pageIndex === 0 && app.filter === "blocked"; onClicked: win.show("blocked") }
                NavButton { objectName: "navPaused"; theme: theme; text: "Paused Users"; Layout.fillWidth: true
                            current: win.pageIndex === 0 && app.filter === "paused"; onClicked: win.show("paused") }
                Rectangle { Layout.fillWidth: true; height: 1; color: theme.invertText; opacity: 0.25
                            Layout.topMargin: 8; Layout.bottomMargin: 8 }
                NavButton { objectName: "navDevices"; theme: theme; text: "Devices (" + app.requests.length + ")"
                            Layout.fillWidth: true; current: win.pageIndex === 1; onClicked: win.pageIndex = 1 }
                NavButton { objectName: "navPasswords"; theme: theme; text: "Password Requests (" + app.passwordRequests.length + ")"
                            Layout.fillWidth: true; current: win.pageIndex === 4; onClicked: win.pageIndex = 4 }
                NavButton { objectName: "navAudit"; theme: theme; text: "Audit Log"; Layout.fillWidth: true
                            current: win.pageIndex === 2; onClicked: win.pageIndex = 2 }
                Item { Layout.fillHeight: true }
                Text { Layout.fillWidth: true; elide: Text.ElideRight; color: theme.invertText; font.bold: true
                       font.family: theme.font; font.pixelSize: 12; text: app.userName }
                Text { objectName: "refreshStatus"; Layout.fillWidth: true; wrapMode: Text.Wrap
                       visible: text.length > 0; text: app.refreshStatus; color: theme.invertText; opacity: 0.85
                       font.family: theme.font; font.pixelSize: 11 }
                NavButton { objectName: "refreshButton"; theme: theme; text: "Refresh"; current: false; Layout.fillWidth: true
                            onClicked: { app.refresh(); if (win.pageIndex === 3 && app.detail.user) app.openUser(app.detail.user.id) } }
                NavButton { theme: theme; text: "Sign out"; current: false; Layout.fillWidth: true; onClicked: app.signOut() }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true; Layout.fillHeight: true; spacing: 12
            RowLayout {
                Layout.fillWidth: true; spacing: 10
                Text { Layout.fillWidth: true; elide: Text.ElideRight; color: theme.text; font.bold: true
                       font.family: theme.font; font.pixelSize: 30
                       text: ["Admin Dashboard", "Device transfer requests", "Audit Log", "User details", "Password change requests"][win.pageIndex] }
                ActionButton { objectName: "pauseAllButton"; theme: theme; text: "Pause All"; tone: theme.warn
                               visible: win.pageIndex === 0; enabled: win.count("approved") > 0 && !app.authBusy
                               onClicked: win.ask("pauseAll", 0, "Pause all " + win.count("approved") + " approved user(s)? "
                                   + "They cannot sign in or start a new run. Automations already running finish normally, "
                                   + "then those users are signed out with \"Account Paused by Administrator\".") }
                ActionButton { objectName: "resumeAllButton"; theme: theme; text: "Resume All"; tone: theme.ok
                               visible: win.pageIndex === 0; enabled: win.count("paused") > 0 && !app.authBusy
                               onClicked: win.ask("resumeAll", 0, "Resume all " + win.count("paused")
                                   + " paused user(s)? Only paused accounts change; blocked and not approved accounts stay as they are.") }
            }
            Rectangle {
                Layout.fillWidth: true; visible: app.message.length > 0; implicitHeight: banner.implicitHeight + 20
                radius: 10; color: "#FFF4E5"; border.color: theme.warn
                TextEdit { id: banner; objectName: "messageBanner"; anchors.fill: parent; anchors.margins: 10; wrapMode: TextEdit.Wrap
                       readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText
                       text: app.message; color: theme.text; font.family: theme.font; font.pixelSize: 13 }
            }
            StackLayout {
                Layout.fillWidth: true; Layout.fillHeight: true; currentIndex: win.pageIndex

                // 0: cards (each opens its section) and the searchable All Users list, pending registrations first.
                ColumnLayout {
                    spacing: 14
                    GridLayout {
                        objectName: "summaryCards"; Layout.fillWidth: true; columns: 5; columnSpacing: 14
                        Repeater {
                            model: [{key: "active_today", section: "active", title: "Total Active Users", caption: "signed in successfully today"},
                                    {key: "approved", section: "approved", title: "Approved Users", caption: "may sign in"},
                                    {key: "pending", section: "pending", title: "Not Approved Users", caption: "registrations waiting"},
                                    {key: "blocked", section: "blocked", title: "Blocked Users", caption: "removed, revoked or rejected"},
                                    {key: "paused", section: "paused", title: "Paused Users", caption: "paused by an administrator"}]
                            StatCard {
                                required property var modelData
                                objectName: "card_" + modelData.section
                                Layout.fillWidth: true; theme: win.appTheme; clickable: true
                                title: modelData.title; value: win.count(modelData.key); caption: modelData.caption
                                border.width: app.filter === modelData.section ? 3 : 0; border.color: "#FFFFFF"
                                onClicked: win.show(app.filter === modelData.section ? "all" : modelData.section)
                            }
                        }
                    }
                    Rectangle {
                        Layout.fillWidth: true; Layout.fillHeight: true
                        radius: theme.radius; color: theme.panel; border.color: theme.panelBorder
                        ColumnLayout {
                            anchors.fill: parent; anchors.margins: 14; spacing: 10
                            RowLayout {
                                Layout.fillWidth: true; spacing: 10
                                Text { text: win.sections[app.filter] + " (" + app.visibleUsers.length + ")"; color: theme.text
                                       font.bold: true; font.family: theme.font; font.pixelSize: 16 }
                                ActionButton { objectName: "showAllButton"; theme: theme; text: "Show all users"; outline: true
                                               implicitHeight: 30; fontSize: 12; visible: app.filter !== "all"
                                               onClicked: win.show("all") }
                                Item { Layout.fillWidth: true }
                                TextField { id: search; objectName: "userSearch"; Layout.preferredWidth: 320; implicitHeight: 34
                                            placeholderText: "Search name, e-mail or status"; selectByMouse: true
                                            onTextChanged: app.setSearch(text) }
                            }
                            AdminTable { scrollWhenNarrow: true;
                                objectName: "usersTable"; Layout.fillWidth: true; Layout.fillHeight: true; theme: theme
                                emptyText: app.search.length ? "No users match \"" + app.search + "\"." : "No users in this section."
                                actionsWidth: 236
                                columns: [{title: "Name", key: "name", width: 130}, {title: "Registered e-mail", key: "email", width: 0},
                                          {title: "Status", key: "status_text", width: 160},
                                          {title: "Last sign-in", key: "last_login", width: 122},
                                          {title: "Last run", key: "last_run", width: 64}]
                                rows: app.visibleUsers
                                actions: [{label: "Open", op: "open", tone: theme.accent, width: 64},
                                          {label: "Approve", op: "approve", tone: theme.ok, show: ["pending"]},
                                          {label: "Reject", op: "reject", tone: theme.danger, show: ["pending"], outline: true},
                                          {label: "Pause", op: "pause", tone: theme.warn, show: ["approved"], outline: true, width: 70},
                                          {label: "Resume", op: "resume", tone: theme.ok, show: ["paused"]},
                                          {label: "Remove", op: "remove", tone: theme.danger, show: ["approved", "paused"], outline: true},
                                          {label: "Reinstate", op: "reinstate", tone: theme.ok, show: ["removed", "rejected"], width: 90}]
                                onAct: function (op, row) {
                                    if (op === "open") { app.openUser(row.id); win.pageIndex = 3 }
                                    else if (op === "approve") app.approveUser(row.id)
                                    else if (op === "resume") app.resumeUser(row.id)
                                    else if (op === "reinstate") app.reinstateUser(row.id)
                                    else if (op === "reject") win.ask("reject", row.id, "Reject the registration from " + row.email + "?", true)
                                    else if (op === "pause") win.ask("pause", row.id, "Pause " + row.email + "? They cannot sign in or start a new run. "
                                                                     + "A run already going finishes normally, then they are signed out.")
                                    else if (op === "remove") win.ask("remove", row.id, "Remove " + row.email + "? This is the emergency stop: "
                                                                      + "their sessions end immediately and a running automation stops at its next safe point.", true)
                                    else win.ask("revoke", row.id, "Release the approved computer for " + row.email + "? The next computer that signs in will be bound instead.")
                                }
                            }
                            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; color: theme.muted; font.family: theme.font; font.pixelSize: 11
                                   text: "Loaded at sign-in, after each change and when you press Refresh; nothing updates on its own. "
                                         + "Last run recipients are what each user's Automation.exe saved at their last sign-in." }
                        }
                    }
                }
                AdminTable { scrollWhenNarrow: true;
                    objectName: "devicesTable"; theme: theme; emptyText: "No computers are waiting for approval."
                    columns: [{title: "User", key: "email", width: 0}, {title: "Requesting computer", key: "device_name", width: 200},
                              {title: "Current computer", key: "current_device", width: 200}]
                    rows: app.requests
                    actions: [{label: "Approve", op: "approve", tone: theme.ok}, {label: "Deny", op: "deny", tone: theme.danger, outline: true}]
                    onAct: function (op, row) {
                        if (op === "approve") win.ask("transfer", row.id, "Move " + row.email + " to " + row.device_name + "? The current computer is signed out.")
                        else app.denyTransfer(row.id)
                    }
                }
                AdminTable { scrollWhenNarrow: true;
                    objectName: "auditTable"; theme: theme; emptyText: "No events yet."
                    columns: [{title: "When (UTC)", key: "at", width: 230}, {title: "Actor", key: "actor", width: 200},
                              {title: "Action", key: "action", width: 140}, {title: "Target", key: "target", width: 220},
                              {title: "Detail", key: "detail", width: 0}]
                    rows: app.audit
                }
                // 3: one user's last synced snapshot (counts and sender IDs; never passwords, lists or content).
                ColumnLayout {
                    id: detailPage
                    readonly property var u: app.detail.user ?? ({})
                    readonly property var snap: app.detail.snapshot ?? null
                    readonly property var t: snap ? snap.totals : ({})
                    spacing: 12
                    RowLayout {
                        Layout.fillWidth: true; spacing: 12
                        ColumnLayout {
                            spacing: 2
                            Text { text: (detailPage.u.name ?? "") + "  ·  " + (detailPage.u.blocked_reason || detailPage.u.status_text || ""); color: theme.text
                                   font.bold: true; font.family: theme.font; font.pixelSize: 18 }
                            Text { color: theme.muted; font.family: theme.font; font.pixelSize: 12
                                   text: (detailPage.u.email ?? "") + "  ·  last sign-in " + (detailPage.u.last_login ?? "")
                                         + "  ·  statistics saved " + (detailPage.u.synced || "never") }
                        }
                        Item { Layout.fillWidth: true }
                        // Rarely needed, so it lives here instead of taking width in every list row.
                        ActionButton { objectName: "detailReleasePc"; theme: theme; text: "Release PC"; outline: true; tone: theme.warn
                                       implicitWidth: 110; implicitHeight: 34; visible: detailPage.u.status === "approved"
                                       onClicked: win.ask("revoke", detailPage.u.id, "Release the approved computer for " + detailPage.u.email
                                                          + "? The next computer that signs in will be bound instead.") }
                        ActionButton { objectName: "detailResetPassword"; theme: theme; text: "Reset password"; outline: true; tone: theme.warn
                                       implicitWidth: 130; implicitHeight: 34; visible: (detailPage.u.id ?? 0) > 0; enabled: !app.authBusy
                                       onClicked: win.ask("resetPassword", detailPage.u.id, "Reset the password for " + detailPage.u.email
                                                          + "? Their sessions end now, which stops a running automation at its next safe point.") }
                        ActionButton { theme: theme; text: "Back to users"; outline: true; implicitWidth: 130; implicitHeight: 34
                                       onClicked: win.pageIndex = 0 }
                    }
                    GridLayout {
                        objectName: "detailCards"; Layout.fillWidth: true; columns: 4; columnSpacing: 12; rowSpacing: 12
                        visible: detailPage.snap !== null
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Total sender IDs"; value: detailPage.t.sender_ids ?? 0 }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Total recipients"; value: detailPage.t.recipients ?? 0 }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Last run recipients"; value: detailPage.t.last_run_recipients ?? 0
                                   caption: (detailPage.t.last_run_confirmed ?? 0) + " confirmed · " + (detailPage.t.last_run_unconfirmed ?? 0)
                                            + " not confirmed · " + (detailPage.t.last_run_failed ?? 0) + " failed" }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Today / this month"
                                   value: (detailPage.t.today_recipients ?? 0) + " / " + (detailPage.t.month_recipients ?? 0)
                                   caption: "recipients processed" }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Blocked senders"; value: detailPage.t.blocked ?? 0 }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Limit reached senders"; value: detailPage.t.limit_reached ?? 0 }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Other sender problems"; value: detailPage.t.other_problems ?? 0 }
                        StatCard { Layout.fillWidth: true; theme: theme; title: "Last run"; value: (detailPage.t.last_run_at ?? "").slice(5) || "—" }
                    }
                    AdminTable { scrollWhenNarrow: true;
                        objectName: "detailSenders"; Layout.fillWidth: true; Layout.fillHeight: true; theme: theme
                        emptyText: detailPage.snap === null ? "No statistics yet. Automation.exe saves them here when this user signs in."
                                                            : "No sender accounts."
                        columns: [{title: "Sender e-mail ID", key: "email", width: 0}, {title: "Status", key: "status", width: 120},
                                  {title: "Last run", key: "last_run_recipients", width: 80}, {title: "Today", key: "today_recipients", width: 70},
                                  {title: "Month", key: "month_recipients", width: 70}, {title: "Failure reason", key: "failure_reason", width: 210},
                                  {title: "Last activity", key: "last_activity", width: 140}]
                        rows: detailPage.snap ? detailPage.snap.senders : []
                    }
                }
                // 4: who asked for a new password. The password itself never leaves the server.
                AdminTable { scrollWhenNarrow: true;
                    objectName: "passwordsTable"; theme: theme; emptyText: "No password changes are waiting for approval."
                    columns: [{title: "Name", key: "name", width: 200}, {title: "User", key: "email", width: 0},
                              {title: "Requested", key: "requested", width: 160}]
                    rows: app.passwordRequests
                    actions: [{label: "Approve", op: "approve", tone: theme.ok}, {label: "Reject", op: "reject", tone: theme.danger, outline: true}]
                    onAct: function (op, row) {
                        win.passwordStamp = row.requested_at
                        if (op === "approve") win.ask("approvePassword", row.id, "Approve the new password for " + row.email
                            + "? Check with them first that they asked for it. Their sessions end now, which stops a running "
                            + "automation at its next safe point.")
                        else app.rejectPassword(row.id, row.requested_at)
                    }
                }
            }
        }
    }

    Dialog {
        id: confirm
        objectName: "confirmDialog"
        modal: true; anchors.centerIn: parent; width: 480
        title: "Confirm"
        // Explicit buttons: with standardButtons, pressing Cancel on Windows still ran the action (seen in the real exe).
        closePolicy: Popup.CloseOnEscape
        footer: RowLayout {
            spacing: 10
            Item { Layout.fillWidth: true }
            ActionButton { objectName: "confirmCancel"; theme: win.appTheme; text: "Cancel"; outline: true
                           Layout.bottomMargin: 14; onClicked: confirm.reject() }
            ActionButton { objectName: "confirmOk"; theme: win.appTheme; text: "Confirm"
                           tone: win.pendingAct && ["remove", "reject"].indexOf(win.pendingAct.op) >= 0 ? win.appTheme.danger : win.appTheme.accent
                           Layout.rightMargin: 14; Layout.bottomMargin: 14; onClicked: confirm.accept() }
        }
        onAccepted: {
            var p = win.pendingAct
            if (p.op === "reject") app.rejectUserWithReason(p.id, reasonField.text)
            else if (p.op === "pause") app.pauseUser(p.id)
            else if (p.op === "remove") app.removeUserWithReason(p.id, reasonField.text)
            else if (p.op === "revoke") app.revokeDevice(p.id)
            else if (p.op === "resetPassword") app.resetPassword(p.id)
            else if (p.op === "approvePassword") app.approvePassword(p.id, win.passwordStamp)
            else if (p.op === "transfer") app.approveTransfer(p.id)
            else if (p.op === "pauseAll") app.pauseAll()
            else if (p.op === "resumeAll") app.resumeAll()
        }
        ColumnLayout {
            width: parent.width; spacing: 10
            Text { Layout.fillWidth: true; wrapMode: Text.Wrap; text: win.pendingAct ? win.pendingAct.text : "" }
            TextField { id: reasonField; objectName: "reasonField"; Layout.fillWidth: true
                        visible: win.pendingAct !== null && win.pendingAct.reason; maximumLength: 300
                        placeholderText: "Reason (optional, kept in the Blocked list and the audit log)" }
        }
    }

    LoginPage { anchors.fill: parent; theme: theme; visible: !app.signedIn; allowRegister: false
                blurb: "Sign in with an administrator account." }
}
