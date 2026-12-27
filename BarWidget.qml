pragma ComponentBehavior: Bound
import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "narmatoff.yadisk"
  ipcTarget: moduleName
  implicitWidth: button.vertical ? button.barSize : button.slotSize
  implicitHeight: button.vertical ? button.slotSize : button.barSize

  readonly property string home: Quickshell.env("HOME")
  readonly property var popupTheme: Commons.Color.popups
  readonly property var typeStyle: Style.font
  readonly property var spacingStyle: Style.spacing
  readonly property var accessErrors: ["keyring_locked", "keyring_unavailable", "keyring_missing",
    "keyring_ambiguous", "config_error", "auth"]
  readonly property var known: ["ready", "ok", "checking", "conflict", "waiting", "paused",
    "offline", "unsafe", "folder_error", "missing", "invalid", "changed", "contended", "busy", "io", "no_merge", "demo_error"].concat(accessErrors)
  readonly property var snapshot: {
    try {
      if (summary.text.length > 1024) return {}
      const item = JSON.parse(summary.text)
      return item && known.includes(item.code) ? item : {}
    } catch (_) { return {} }
  }
  readonly property bool installed: helperVersion.text.trim() === "0.3.1"
  property bool installError: false
  readonly property string code: !installed ? "ready" : snapshot.code || "ready"
  readonly property string networkHint: code === "offline"
    && ["timeout", "dns", "connection", "server", "rate_limit", "tls", "unknown"].includes(snapshot.network_reason)
    ? strings.t("network_" + snapshot.network_reason) : ""
  readonly property bool accessFailed: accessErrors.includes(code)
  readonly property string nextCheck: accessFailed && Number.isSafeInteger(snapshot.retry_at)
    && snapshot.retry_at > 0 && snapshot.retry_at < 4102444800
    ? Qt.locale(Commons.I18n.formatLocale).toString(new Date(snapshot.retry_at * 1000), "HH:mm:ss") : ""
  readonly property bool conflict: snapshot.conflict === true || code === "conflict"
  readonly property bool stopped: snapshot.paused === true || snapshot.missing === true
  readonly property bool warning: conflict || !["checking", "ok", "ready", "paused", "waiting"].includes(code)
  readonly property string when: Number.isSafeInteger(snapshot.last) && snapshot.last > 0 && snapshot.last < 4102444800
    ? Qt.locale(Commons.I18n.formatLocale).toString(new Date(snapshot.last * 1000), "dd.MM · HH:mm") : strings.t("never")
  readonly property var actions: {
    if (!installed) return installer.running ? [] : ["install"]
    if (code === "ready") return ["settings", "setup"]
    const options = conflict ? ["local", "copies", "merge", "backups"]
      : stopped ? ["resume", "local", "backups"] : ["open", "sync", "pause", "backups"]
    if (accessFailed) {
      const automatic = options.indexOf("sync")
      if (automatic >= 0) options.splice(automatic, 1)
      options.unshift("retry")
      if (!options.includes("local")) options.splice(1, 0, "local")
    }
    options.push("settings")
    if (snapshot.demo !== false) options.push("demo_key")
    return options
  }
  property int selected: -1
  onActionsChanged: selected = -1
  property bool editing: false
  onOpenedChanged: {
    selected = -1
    if (!opened && panel.bodyItem && !panel.bodyItem.saving) editing = false
  }

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }
  Commons.WatchedFile { id: helperVersion; path: root.home + "/.local/state/yadisk-omarchy/helper-version" }
  Commons.WatchedFile { id: summary; path: root.home + "/.local/state/yadisk-omarchy/status.json" }
  Process {
    id: installer
    command: ["/usr/bin/python3", "-IB", root.home + "/.config/omarchy/plugins/narmatoff.yadisk/install.py"]
    stdout: StdioCollector {}
    stderr: StdioCollector {}
    onExited: function(exitCode) {
      root.installError = exitCode !== 0
      helperVersion.reread()
      summary.reread()
    }
  }
  Commons.ShellIpc {
    target: "narmatoff.yadisk.settings"
    function open(): void { root.configure() }
  }

  function configure() {
    root.editing = root.installed
    root.open()
    if (!root.installed) return
    panel.ensureContent()
    Qt.callLater(function() { if (panel.bodyItem) panel.bodyItem.begin() })
  }

  function dispatch(key) {
    if (!actions.includes(key)) return
    if (key === "install") {
      root.installError = false
      installer.running = true
      return
    }
    if (key === "settings") { root.configure(); return }
    root.close()
    Quickshell.execDetached([root.home + "/.local/bin/yadisk-omarchy", key])
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.warning ? "\u{F09E0}" : root.stopped ? "\u{F03E5}"
      : root.code === "checking" ? "\u{F04E6}" : root.code === "waiting" ? "\u{F0162}" : "\u{F11F1}"
    active: root.warning || root.code === "waiting" || root.opened
    activeColor: root.warning ? Commons.Color.urgent : Commons.Color.accent
    dimmed: root.stopped || root.code === "ready"
    tooltipText: strings.t("title") + "\n" + strings.t(root.code) + " · " + root.when
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.LeftButton) root.toggle()
      else if (mouseButton === Qt.RightButton) root.dispatch(root.accessFailed ? "retry" : "sync")
    }
  }

  component Label: Text {
    width: parent ? parent.width : 0
    wrapMode: Text.WordWrap
    textFormat: Text.PlainText
    color: root.popupTheme.text
    font.family: root.typeStyle.family
    font.pixelSize: root.typeStyle.body
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    bar: root.bar
    owner: root
    open: root.opened
    popoutSwitching: root.popoutSwitching
    popoutSwitchClosing: root.popoutSwitchClosing
    readonly property var bodyItem: loadedContent
    yielding: bodyItem ? bodyItem.choosing : false
    focusTarget: loadedContent
    contentWidth: fittedContentWidth(Style.space(root.editing ? 448 : 378))
    contentHeight: fittedContentHeight(loadedContentHeight)

    content: Component {
      FocusScope {
        id: content
        implicitHeight: root.editing ? preferences.implicitHeight : column.implicitHeight
        readonly property bool choosing: preferences.yielding
        readonly property bool saving: preferences.busy
        function begin() { preferences.start() }
        Keys.enabled: !root.editing
        Keys.onEscapePressed: root.close()
        Keys.onDownPressed: if (root.actions.length) root.selected = (root.selected + 1) % root.actions.length
        Keys.onUpPressed: root.selected = root.selected <= 0 ? root.actions.length - 1 : root.selected - 1
        Keys.onReturnPressed: root.dispatch(root.actions[root.selected])
        Keys.onEnterPressed: root.dispatch(root.actions[root.selected])

        VaultSettings {
          id: preferences
          width: parent.width
          visible: root.editing
          focus: root.editing
          onDone: {
            root.editing = false
            root.selected = -1
            content.forceActiveFocus()
          }
        }

        Column {
          id: column
          visible: !root.editing
          width: parent.width
          spacing: Style.space(4)

          Column {
            x: root.spacingStyle.controlPaddingX
            width: parent.width - 2 * x
            spacing: Style.space(6)
            Label {
              text: strings.t("title")
              font.pixelSize: root.typeStyle.subtitle
              font.bold: true
            }
            Label {
              text: strings.t(!root.installed ? (installer.running ? "installing" : "helperMissing") : root.code)
              color: root.warning ? Commons.Color.urgent : Commons.Color.accent
              font.bold: true
            }
            Label {
              visible: !!root.networkHint
              text: root.networkHint
            }
            Label {
              visible: !root.installed
              text: strings.t(root.installError ? "installError" : "installHint")
              color: root.installError ? Commons.Color.urgent : root.popupTheme.text
            }
            Label {
              visible: root.installed
              text: strings.t(root.snapshot.demo !== false && root.code !== "ready" ? "demo" : "last") + " · " + root.when
              opacity: 0.8
            }
            Label {
              visible: root.conflict || root.code === "waiting"
              text: strings.t(root.conflict ? "mergeHint" : "waitHint")
            }
            Label {
              visible: root.code === "keyring_locked"
              text: strings.t("unlockHint")
            }
            Label {
              visible: !!root.nextCheck
              text: strings.t("nextCheck").arg(root.nextCheck)
            }
          }
          Rectangle {
            width: parent.width
            height: 1
            color: root.popupTheme.text
            opacity: 0.2
          }
          Repeater {
            model: root.actions
            delegate: PopupMenuRow {
              required property int index
              required property string modelData
              text: strings.t(modelData)
              highlighted: root.selected === index
              onTriggered: root.dispatch(modelData)
            }
          }
        }
      }
    }
  }
}
