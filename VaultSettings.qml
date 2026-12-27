pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Dialogs as Dialogs
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

FocusScope {
  id: form
  signal done()
  implicitHeight: body.implicitHeight
  readonly property bool yielding: picker.visible || (busy && request.op === "add")
  readonly property bool busy: job.running
  readonly property string home: Quickshell.env("HOME")
  readonly property var fontStyle: Style.font
  readonly property var popupTheme: Commons.Color.popups
  property var request: ({})
  property string page: "form"
  property string problem: ""
  property var accounts: []
  property string account: ""
  property string remote: ""
  property string folder: ""
  property string initialFolder: ""
  property string filename: ""
  property string directory: ""
  property var items: []
  property var review: null
  property bool hasDemo: false
  property bool isDemo: false
  property bool returnDemo: false
  readonly property string name: (accounts.find(a => a.id === account) || {}).name || ""
  readonly property string prefix: directory ? directory + "/" : ""
  readonly property bool complete: name !== "" && remote !== "" && folder !== "" && !(isDemo && folder === initialFolder)
  readonly property var matches: {
    const needle = search.text.trim().toLowerCase()
    return !needle ? items : items.filter(i => i.name.toLowerCase().includes(needle))
  }

  Commons.Translations { id: tr; directory: Qt.resolvedUrl("i18n") }

  function start() {
    if (busy) return
    page = "form"
    review = null
    returnDemo = false
    ask({ op: "settings" })
    forceActiveFocus()
  }

  function ask(payload) {
    if (busy) return
    problem = ""
    request = payload
    job.stdinEnabled = true
    job.running = true
  }

  function sendSelection(op, trial) {
    returnDemo = trial
    ask({ op: op, account: account, remote: remote, folder: folder,
      signature: review ? review.signature : "", trial: trial })
  }

  function selectAccount(key) {
    if (key !== account) {
      remote = ""
      filename = ""
      if (isDemo && folder === initialFolder) folder = ""
      account = key
      directory = ""
    }
    page = "form"
    review = null
    problem = ""
  }

  function browse(path) {
    page = "disk"
    search.text = ""
    directory = path
    items = []
    ask({ op: "browse", account: account, directory: directory })
  }

  function chooseFile(path) {
    if (isDemo && folder === initialFolder && path !== remote) folder = ""
    remote = path
    filename = path.split("/").pop()
    page = "form"
    problem = ""
    review = null
  }

  function goBack() {
    if (busy) return
    problem = ""
    if (review) {
      review = null
      returnDemo = false
    } else if (page === "form") {
      done()
    } else if (page === "add" || page === "rename") {
      page = "accounts"
    } else {
      page = "form"
    }
  }

  function finish(raw, exitCode) {
    try {
      if (exitCode !== 0 || raw.length > 4194304) throw Error()
      const result = JSON.parse(raw)
      if (result.error) {
        problem = /^[a-z_]{1,28}$/.test(result.error) ? result.error : "io"
        review = null
        returnDemo = false
        return
      }
      if (request.op === "settings" || request.op === "add" || request.op === "rename") {
        accounts = result.accounts.filter(a => /^(default|[a-f0-9]{32})$/.test(a.id)
          && typeof a.name === "string" && a.name.length <= 96).slice(0, 100)
        if (request.op === "settings") {
          isDemo = result.demo === true
          hasDemo = result.hasDemo === true
          remote = result.remote
          initialFolder = result.folder
          folder = result.folder
          filename = remote.split("/").pop() || ""
          account = result.account
          directory = remote.split("/").slice(0, -1).join("/")
        }
        selectAccount(result.account)
      } else if (request.op === "browse") {
        items = result.items.filter(i => typeof i.name === "string" && i.name.length <= 510
          && !i.name.includes("/") && typeof i.folder === "boolean").slice(0, 4000)
        listing.positionViewAtBeginning()
      } else if (request.op === "check") {
        if (!["match", "download", "diverged"].includes(result.result)
          || !/^[a-f0-9]{64}$/.test(result.signature)) throw Error()
        review = result
      } else if (request.op === "apply") {
        if (!["ok", "conflict"].includes(result.code)) throw Error()
        done()
      }
    } catch (_) {
      problem = "io"
      review = null
    }
  }

  Process {
    id: job
    command: [form.home + "/.local/bin/yadisk-omarchy", "settings-api"]
    stdout: StdioCollector { id: output }
    stderr: StdioCollector {}
    onStarted: {
      write(JSON.stringify(form.request) + "\n")
      stdinEnabled = false
    }
    onExited: function(exitCode) { form.finish(output.text, exitCode) }
  }

  Dialogs.FolderDialog {
    id: picker
    parentWindow: form.Window.window
    title: tr.t("chooseFolder")
    onAccepted: {
      const url = selectedFolder.toString()
      if (!url.startsWith("file:///")) {
        form.problem = "folder_error"
        return
      }
      form.folder = decodeURIComponent(url.slice(7))
      form.review = null
      form.problem = ""
    }
  }

  component Note: Text {
    width: parent ? parent.width : 0
    textFormat: Text.PlainText
    wrapMode: Text.Wrap
    maximumLineCount: 4
    elide: Text.ElideRight
    color: form.popupTheme.text
    font.family: form.fontStyle.family
    font.pixelSize: form.fontStyle.body
  }
  component Action: Button {
    width: parent ? parent.width : 0
    focusable: true
    bordered: true
    enabled: !form.busy
    opacity: enabled ? 1 : 0.55
  }

  Keys.onEscapePressed: form.goBack()

  Column {
    id: body
    width: parent.width
    spacing: Style.space(10)
    Row {
      width: parent.width
      spacing: Style.space(12)
      Action {
        id: back
        text: "‹  " + tr.t("back")
        width: implicitWidth
        onClicked: form.goBack()
      }
      Note {
        width: parent.width - back.width - parent.spacing
        anchors.verticalCenter: back.verticalCenter
        font.bold: true
        font.pixelSize: form.fontStyle.subtitle
        text: tr.t(form.page === "disk" ? "selectFile" : form.page === "accounts" ? "account" : "settings")
      }
    }
    Column {
      width: parent.width
      spacing: Style.space(7)
      visible: form.page === "form" && !form.returnDemo
      Note { text: tr.t("account"); opacity: 0.76 }
      Action {
        leftAlign: true
        text: (form.name || tr.t("addAccount")) + "   ›"
        enabled: !form.busy && !form.review
        onClicked: { form.problem = ""; form.page = "accounts" }
      }
      Note { text: tr.t("diskFile"); opacity: 0.76 }
      Action {
        leftAlign: true
        enabled: !form.busy && !!form.name && !form.review
        text: (form.filename || tr.t("selectFile")) + "   ›"
        onClicked: form.browse(form.remote.split("/").slice(0, -1).join("/"))
      }
      Note { visible: !!form.remote; text: "/" + form.remote }
      Note { text: tr.t("localFolder"); opacity: 0.76 }
      Action {
        text: tr.t("chooseFolder") + "…"
        leftAlign: true
        enabled: !form.busy && !form.review
        onClicked: {
          const base = form.folder && !form.isDemo ? form.folder : form.home
          picker.currentFolder = "file://" + base.split("/").map(encodeURIComponent).join("/")
          picker.open()
        }
      }
      Note { text: form.folder; visible: !!form.folder }
    }

    Column {
      width: parent.width
      visible: form.page === "accounts"
      spacing: Style.space(8)
      ListView {
        width: parent.width
        height: Math.min(contentHeight, Style.space(175))
        clip: true
        model: form.accounts
        spacing: Style.space(4)
        delegate: Action {
          required property var modelData
          width: ListView.view.width
          leftAlign: true
          text: modelData.name
          selected: form.account === modelData.id
          onClicked: form.selectAccount(modelData.id)
        }
      }
      Action {
        visible: !!form.name
        text: tr.t("rename")
        onClicked: { form.page = "rename"; aliasEntry.text = form.name; aliasEntry.forceActiveFocus() }
      }
      Action {
        text: "+  " + tr.t("addAccount")
        onClicked: { form.page = "add"; aliasEntry.clear(); aliasEntry.forceActiveFocus() }
      }
    }
    Column {
      width: parent.width
      visible: form.page === "rename" || form.page === "add"
      spacing: Style.space(10)
      Note { text: tr.t("alias") }
      TextField {
        id: aliasEntry
        width: parent.width
        maximumLength: 48
        enabled: !form.busy
        placeholderText: tr.t("exampleAlias")
        onAccepted: if (authButton.enabled) authButton.clicked()
      }
      Note { visible: form.page === "add"; text: tr.t("loginHint") }
      Action {
        id: authButton
        text: tr.t(form.page === "add" ? "authorize" : "saveName")
        enabled: !form.busy && !!aliasEntry.text.trim()
        onClicked: form.ask({op: form.page, account: form.account, label: aliasEntry.text.trim()})
      }
    }

    Column {
      visible: form.page === "disk"
      width: parent.width
      spacing: Style.space(8)
      Note { text: "/" + form.directory; maximumLineCount: 2 }
      Row {
        width: parent.width
        spacing: Style.space(8)
        Action {
          id: up
          width: implicitWidth
          text: form.directory ? "↑  " + tr.t("up") : "↻"
          onClicked: form.browse(form.directory.split("/").slice(0, -1).join("/"))
        }
        TextField {
          id: search
          width: parent.width - up.width - parent.spacing
          placeholderText: tr.t("find")
          maximumLength: 3000
          onAccepted: if (exact.visible && exact.enabled) exact.clicked()
        }
      }
      Action {
        id: exact
        visible: /\.kdbx$/i.test(search.text.trim())
        text: tr.t("usePath")
        onClicked: {
          const input = search.text.trim()
          form.chooseFile(input.includes("/") ? input.replace(/^\/+/, "") : form.prefix + input)
        }
      }
      ListView {
        id: listing
        width: parent.width
        height: Math.min(contentHeight, Style.space(265))
        clip: true
        model: form.matches
        spacing: Style.space(3)
        boundsBehavior: Flickable.StopAtBounds
        delegate: Action {
          required property var modelData
          width: ListView.view.width
          text: (modelData.folder ? "▸  " : "◆  ") + modelData.name
          leftAlign: true
          bordered: false
          onClicked: {
            const path = form.prefix + modelData.name
            if (modelData.folder) form.browse(path)
            else form.chooseFile(path)
          }
        }
      }
      Note { visible: !form.busy && !form.problem && form.matches.length === 0; text: tr.t("empty") }
    }

    Note {
      visible: form.busy
      color: Commons.Color.accent
      text: tr.t(form.request.op === "add" ? "inBrowser" : form.request.op === "browse"
        ? "reading" : form.request.op === "apply" ? "applying" : "checking")
    }
    Note { visible: !!form.problem; color: Commons.Color.urgent; text: tr.t(form.problem) }
    Note { visible: form.problem === "keyring_locked"; text: tr.t("unlockHint") }
    Column {
      visible: form.page === "form" && !form.busy
      width: parent.width
      spacing: Style.space(9)
      Note { visible: form.returnDemo; text: tr.t("returnDemo"); font.bold: true }
      Note {
        text: form.review ? tr.t(form.review.result) : tr.t("readOnly")
        color: form.review && form.review.result === "diverged" ? Commons.Color.urgent : form.popupTheme.text
      }
      Note {
        visible: !!form.review && !form.returnDemo
        text: tr.t("localFile") + "\n" + form.folder + "/" + (form.review ? form.review.filename : "")
      }
      Action {
        active: true
        text: tr.t(!form.review ? "check" : form.review.result === "diverged" ? "saveBoth" : "enable")
        enabled: !form.busy && (form.complete || !!form.review)
        onClicked: form.sendSelection(form.review ? "apply" : "check", form.returnDemo)
      }
      Action {
        visible: form.hasDemo && !form.isDemo && !form.review
        text: tr.t("returnDemo")
        onClicked: form.sendSelection("check", true)
      }
    }
  }
}
