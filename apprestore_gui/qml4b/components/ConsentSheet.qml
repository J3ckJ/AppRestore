import QtQuick
import QtQuick.Controls
import "../theme"

// Consent applies only to the listed IDs, for this account and this run.
Sheet {
    id: root
    objectName: "consentSheet"
    readonly property var c: ui.consent
    title: root.c.title || ""
    panelWidth: 760
    cancelText: root.c.cancel || "Отмена"
    onCancel: ui.consentCancel()

    Column {
        id: col
        width: parent.width
        spacing: 16

        Flickable {
            id: description
            width: parent.width
            height: Math.min(details.height, Math.max(96, root.height - 2 * Theme.sheetInsetY
                             - Theme.sheetHead - 56 - buttons.height - col.spacing))
            contentWidth: width
            contentHeight: details.height
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar {}
            Column {
                id: details
                width: description.width - 20
                spacing: 12
                T {
                    objectName: "consentLead"
                    token: "lead"
                    width: parent.width
                    wrapMode: Text.Wrap
                    textFormat: Text.PlainText
                    text: root.c.lead || ""
                }
                T {
                    token: "sheetSub"
                    width: parent.width
                    wrapMode: Text.Wrap
                    textFormat: Text.PlainText
                    visible: !root.c.infoOnly
                    text: root.c.account ? "Apple ID  " + root.c.account + (root.c.country ? " · " + root.c.country : "") : "Не удалось подтвердить аккаунт."
                }
                T {
                    objectName: "consentAbout"
                    token: "sheetSub"
                    width: parent.width
                    wrapMode: Text.Wrap
                    text: root.c.about || ""
                }
                T {
                    objectName: "consentLimit"
                    visible: !root.c.infoOnly
                    token: "sheetSub"
                    width: parent.width
                    wrapMode: Text.Wrap
                    text: root.c.limit || ""
                }
                T {
                    objectName: "consentFine"
                    visible: !root.c.infoOnly
                    token: "sheetSub"
                    color: Theme.ink2
                    width: parent.width
                    wrapMode: Text.Wrap
                    textFormat: Text.PlainText
                    text: [root.c.fine, root.c.paid].filter(Boolean).join("\n")
                }
                T {
                    objectName: "consentNames"
                    token: "sheetSub"
                    width: parent.width
                    wrapMode: Text.Wrap
                    textFormat: Text.PlainText
                    text: root.c.names || ""
                }
            }
        }
        Row {
            id: buttons
            visible: !root.c.infoOnly
            spacing: 12
            Cta {
                objectName: "consentOwned"
                text: root.c.owned || ""
                compact: true
                focus: enabled
                enabledLook: !!root.c.ownedEnabled
                onClicked: ui.consentOwnedOnly()
            }
            Cta {
                objectName: "consentGo"
                text: root.c.go || ""
                compact: true
                secondary: true
                enabledLook: !!root.c.canAcquire
                onClicked: ui.consentContinue()
            }
        }
    }
}
