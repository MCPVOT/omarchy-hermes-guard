import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Hermes guard — start a guarded Hermes update from the bar, with a DeepSeek overseer.
//
// Three sources, all local files:
//   ~/.hermes/backups/guard-run.json        the guard's own run state (stages, blockers, exit code)
//   ~/.local/state/omarchy-guard/overseer.json   what the DeepSeek overseer last said
//   ~/.local/state/omarchy-guard/tuning.json     the operator's fine-tune for the next run
//
// The widget runs the guard binary (`hermes-update-guard update --detached`) and the bridge
// script (`scripts/overseer.py`), which is the only thing that talks to a model. The model
// never names a command: it answers with an action id from a fixed set, and the widget maps
// that id to a command it already knows.
BarWidget {
  id: root
  moduleName: "mcpvot.guard"

  readonly property string homeDir: Quickshell.env("HOME")
  property string stateFile: root.expand(setting("stateFile", "~/.hermes/backups/guard-run.json"))
  property string overseerFile: root.expand(setting("overseerFile", "~/.local/state/omarchy-guard/overseer.json"))
  property string harnessFile: root.expand(setting("harnessFile", "~/.local/state/omarchy-guard/harness.json"))
  property string tuningFile: root.expand(setting("tuningFile", "~/.local/state/omarchy-guard/tuning.json"))
  property string guardBin: String(setting("guardBinary", "hermes-update-guard"))
  readonly property string pluginDir: String(Qt.resolvedUrl(".")).replace(/^file:\/\//, "")
  readonly property string bridge: root.pluginDir + "scripts/overseer.py"
  readonly property string harnessBridge: root.pluginDir + "scripts/harness.py"

  readonly property color cyan: "#22c7d8"
  readonly property color green: "#7fb34a"
  readonly property color amber: "#c9a548"
  readonly property color red: "#d9533f"
  readonly property color dim: "#566b7b"
  readonly property color ink: root.bar ? root.bar.foreground : "#a8bac8"
  readonly property color faint: Qt.darker(ink, 1.7)

  property bool opened: false
  property var runDoc: ({})
  property var overseer: ({})
  property var harness: ({})
  property var tuning: ({ keep: 0, no_secrets: false, close_desktop: true })
  property bool overseerBusy: false
  property bool harnessBusy: false
  property bool actionBusy: false
  property bool tuningBusy: false
  property bool starting: false
  property double startingSec: 0
  property bool guardAlive: false
  property bool guardPidVerified: false
  property var statusDoc: ({})
  property bool statusBusy: false
  property double statusAt: 0
  property string seenRunId: ""
  property string verifyLine: ""
  property string logTail: ""
  property string pendingTrigger: ""
  property double nowSec: Date.now() / 1000
  property double lastChangeSec: 0
  property bool startedOnce: false
  readonly property int guardPid: {
    var doc = root.runDoc || {}
    var pid = Number(doc.guard_pid)
    return (isFinite(pid) && pid > 1) ? pid : 0
  }

  readonly property var stageNames: ["preflight", "export", "backup", "update", "verify"]

  // Snapshot from `hermes-update-guard status --json` (schema_version 1). Older
  // guard binaries fall back to the file-derived state without breaking the panel.
  // A reading is shown only while it is fresh. The status poll stops when the card
  // closes, and an hours-old 77 C used to be reported (and gated on) as current.
  readonly property bool statusFresh: root.statusAt > 0 && (root.nowSec - root.statusAt) < 15
  readonly property real tctlC: {
    if (!root.statusFresh) return -1
    var t = root.statusDoc && root.statusDoc.thermal ? root.statusDoc.thermal.tctl_c : null
    return (typeof t === "number" && isFinite(t)) ? t : -1
  }
  readonly property string thermalText: root.tctlC >= 0 ? ("Tctl " + root.tctlC.toFixed(1) + "\u00B0C") : ""
  readonly property color thermalColor: root.tctlC >= 70 ? root.red : root.tctlC >= 55 ? root.amber : root.green

  function expand(path) {
    return String(path).replace(/^~/, root.homeDir)
  }

  // ------------------------------------------------------------------ derived state

  // idle | running | pass | fail — the guard writes "waiting" until it reaches a stage.
  readonly property string phase: {
    var doc = root.runDoc || {}
    if (!doc || !doc.stages || doc.stages.length === 0) return "idle"
    if (doc.finished_at) {
      var reverified = doc.reverify && doc.reverify.passed === true
      var failedStage = doc.stages.some(function(s) {
        return s.state === "failed" && !(reverified && s.name === "verify")
      })
      return ((doc.exit_code === 0 || reverified) && root.blockerList.length === 0 && !failedStage) ? "pass" : "fail"
    }
    if (doc.stages.some(function(s) { return s.state === "active" })) return "running"
    if (doc.stages.some(function(s) { return s.state === "failed" })) return "fail"
    return "running"
  }

  // A passed standalone re-verify supersedes a verify-only blocker in older records.
  readonly property var blockerList: {
    var doc = root.runDoc || {}
    var list = (doc && doc.blockers) || []
    var rv = doc && doc.reverify && doc.reverify.passed === true
    if (!rv) return list
    return list.filter(function(b) { return String(b).indexOf("verify:") !== 0 })
  }

  // A run is interrupted only when the guard PID is dead; guard writes state at stage
  // transitions, so a healthy update or verify can sit unchanged for several minutes.
  readonly property bool stalled: root.phase === "running" && !root.starting
    && (root.guardPid > 0 ? !root.guardAlive
      : (root.lastChangeSec > 0 && (root.nowSec - root.lastChangeSec) > 600))

  readonly property int activeIndex: {
    var stages = root.stageList
    for (var i = 0; i < stages.length; i++) if (stages[i].state === "active") return i
    return -1
  }

  readonly property var stageList: {
    var doc = root.runDoc || {}
    var written = (doc.stages && doc.stages.length) ? doc.stages : []
    var out = []
    for (var i = 0; i < root.stageNames.length; i++) {
      var name = root.stageNames[i]
      var found = null
      for (var j = 0; j < written.length; j++) if (written[j].name === name) found = written[j]
      out.push({ name: name, state: found && found.state ? String(found.state) : "waiting" })
    }
    return out
  }

  readonly property string stateName: root.stalled ? "stalled" : root.phase

  readonly property color phaseColor: root.stalled ? root.amber
    : root.phase === "pass" ? root.green
    : root.phase === "fail" ? root.red
    : root.phase === "running" ? root.cyan
    : root.dim

  readonly property string phaseText: root.stalled ? "interrupted"
    : root.phase === "pass" ? "verified"
    : root.phase === "fail" ? "stopped"
    : root.phase === "running" ? (root.activeIndex >= 0 ? root.stageList[root.activeIndex].name + "…" : "running…")
    : "idle"

  readonly property string suffix: root.stalled ? "?"
    : root.phase === "fail" ? "!"
    : root.phase === "running" ? "\u25B8"
    : ""

  readonly property string glyph: "HG" + root.suffix

  readonly property string overseerVerdict: {
    var o = root.overseer || {}
    return String(o.verdict || "")
  }

  // When the measured verdict last changed: the run finishing, or a later re-verify.
  readonly property real measuredSec: {
    var doc = root.runDoc || {}
    var a = Date.parse(doc.finished_at || "") / 1000
    var b = Date.parse((doc.reverify || {}).at || "") / 1000
    return Math.max(isNaN(a) ? 0 : a, isNaN(b) ? 0 : b)
  }
  // A model reading older than the measurement is history. Shown as current, it put a red
  // "stop: verify still failing" and its buttons under a green "verified" for eleven hours.
  function superseded(reading) {
    var at = Number((reading || {}).at)
    return at > 0 && root.measuredSec > at + 5
  }
  readonly property bool overseerOld: root.superseded(root.overseer)
  readonly property bool harnessOld: root.superseded(root.harness)

  readonly property color overseerColor: root.overseerOld ? root.dim
    : root.overseerVerdict === "clear" ? root.green
    : root.overseerVerdict === "stop" ? root.red
    : root.overseerVerdict === "watch" ? root.amber
    : root.dim

  readonly property var notes: (!root.overseerOld && root.overseer && root.overseer.notes) ? root.overseer.notes : []
  readonly property var choices: (root.overseer && root.overseer.choices) ? root.overseer.choices : []

  // A reading is about the state at the moment it was taken. Show its age, and never offer its
  // buttons while a run is live: they were written for a state that has already moved.
  readonly property bool choicesStale: root.phase === "running" || root.overseerOld
  readonly property string overseerAge: root.ageOf(root.overseer && root.overseer.at, root.nowSec)

  readonly property string harnessStatus: String((root.harness || {}).status || "")
  readonly property color harnessColor: root.harnessOld ? root.dim
    : root.harnessStatus === "clear" || root.harnessStatus === "fixed" || root.harnessStatus === "verified" || root.harnessStatus === "ok" ? root.green
    : root.harnessStatus === "blocked" || root.harnessStatus === "failed" || root.harnessStatus === "error" ? root.red
    : root.harnessStatus === "watching" ? root.amber
    : root.dim
  readonly property string harnessAge: root.ageOf(root.harness && root.harness.at, root.nowSec)
  readonly property var harnessNotes: (!root.harnessOld && root.harness && root.harness.notes) ? root.harness.notes : []
  readonly property var harnessActions: (!root.harnessOld && root.harness && root.harness.actions) ? root.harness.actions : []

  // The `now` argument is deliberately a binding dependency: QML does not re-evaluate
  // a binding just because the clock moved. Callers pass root.nowSec, which the 1 s
  // timer updates while the card is open or a run is live.
  function ageOf(raw, now) {
    var sec = Number(raw)
    if (!raw || isNaN(sec) || sec <= 0) return ""
    var current = Number(now)
    if (!isFinite(current) || current <= 0) current = Date.now() / 1000
    var s = Math.max(0, Math.round(current - sec))
    if (s < 60) return "just now"
    if (s < 5400) return Math.round(s / 60) + " min ago"
    return Math.round(s / 3600) + " h ago"
  }

  // The verdict the run itself reached, kept by guard 0.9.0+ after a later re-verify.
  readonly property bool firstVerdictFailed: {
    var fv = (root.runDoc || {}).first_verdict
    return !!fv && fv.exit_code !== 0
  }

  readonly property string logLabel: {
    var doc = root.runDoc || {}
    return (doc.reverify && doc.reverify.passed === true) ? "LOG TAIL · pre-reverify" : "LOG TAIL"
  }

  readonly property string reverifyText: {
    var doc = root.runDoc || {}
    var rv = doc.reverify
    if (!rv || rv.passed !== true) return ""
    var t = Date.parse(rv.at)
    if (isNaN(t)) return "re-verified"
    return "re-verified " + root.ageOf(Math.floor(t / 1000), root.nowSec)
  }

  readonly property string logPath: {
    var doc = root.runDoc || {}
    return doc.log_path ? String(doc.log_path) : (root.homeDir + "/.hermes/backups/guard-update.log")
  }

  // ------------------------------------------------------------------ file watchers

  FileView {
    id: runFile
    path: root.stateFile
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onTextChanged: root.applyRun(text())
  }

  FileView {
    id: overseerWatcher
    path: root.overseerFile
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onTextChanged: root.applyOverseer(text())
  }

  FileView {
    id: harnessWatcher
    path: root.harnessFile
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onTextChanged: root.applyHarness(text())
  }

  FileView {
    id: tuningWatcher
    path: root.tuningFile
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onTextChanged: root.applyTuning(text())
  }

  function applyRun(raw) {
    if (!raw || String(raw).trim() === "") {
      root.runDoc = ({})
      return
    }
    var parsed
    try { parsed = JSON.parse(raw) } catch (e) { return }
    if (!parsed || typeof parsed !== "object") return
    var before = root.phase
    var previousRunId = root.seenRunId
    root.runDoc = parsed
    root.lastChangeSec = Date.now() / 1000
    var rid = String(parsed.run_id || "")
    if (rid !== "" && rid !== root.seenRunId) root.seenRunId = rid
    var after = root.phase
    if (parsed.finished_at) {
      root.guardAlive = false
      root.guardPidVerified = false
    } else if (root.guardPid > 0) {
      // A fresh/live record starts optimistic; the verified liveness probe below clears it.
      root.guardAlive = true
    }
    // A command-line verify failure from an older run is history once the run is
    // verified again (or a new run starts): do not keep rendering it under the card.
    if (after === "pass" || after === "running") root.verifyLine = ""
    // OpenCode is operator-triggered only. The DeepSeek overseer is read-only and may run
    // automatically, but never before the new run state actually exists.
    var startedNewRun = false
    if (root.starting && after === "running" && rid !== "" && rid !== previousRunId) {
      root.starting = false
      root.openDashboard()
      root.readStatus()
      root.kickOverseer("start")
      startedNewRun = true
    }
    if (!startedNewRun && before !== "idle" && before !== after) {
      if (after === "running") {
        root.openDashboard()
        root.kickOverseer("start")
      } else if (after === "pass" || after === "fail") {
        root.readLog()
        root.readStatus()
        root.kickOverseer("finished")
      }
    }
  }

  function applyOverseer(raw) {
    if (!raw || String(raw).trim() === "") { root.overseer = ({}); return }
    try { root.overseer = JSON.parse(raw) } catch (e) { root.overseer = ({}) }
  }

  function applyHarness(raw) {
    if (!raw || String(raw).trim() === "") { root.harness = ({}); return }
    try { root.harness = JSON.parse(raw) } catch (e) { root.harness = ({}) }
  }

  function applyStatus(raw) {
    if (!raw || String(raw).trim() === "") return
    var parsed
    try { parsed = JSON.parse(raw) } catch (e) { return }
    if (!parsed || typeof parsed !== "object") return
    root.statusDoc = parsed
    root.statusAt = Date.now() / 1000
    var run = parsed.run || {}
    if (run && run.guard_pid) {
      if (run.finished_at) {
        root.guardAlive = false
        root.guardPidVerified = false
      } else {
        if (typeof run.guard_pid_alive === "boolean") root.guardAlive = run.guard_pid_alive
        if (typeof run.guard_pid_verified === "boolean") root.guardPidVerified = run.guard_pid_verified
      }
    } else {
      root.guardPidVerified = false
    }
  }

  function applyTuning(raw) {
    var defaults = { keep: 0, no_secrets: false, close_desktop: true }
    if (!raw || String(raw).trim() === "") { root.tuning = defaults; return }
    try {
      var parsed = JSON.parse(raw)
      root.tuning = {
        keep: Number(parsed.keep) || 0,
        no_secrets: parsed.no_secrets === true,
        close_desktop: parsed.close_desktop !== false
      }
    } catch (e) { root.tuning = defaults }
  }

  // A clock, but only while something is moving: an idle widget starts no timers.
  Timer {
    interval: 1000
    repeat: true
    running: root.opened || root.phase === "running" || root.overseerBusy || root.starting || root.actionBusy
    onTriggered: {
      root.nowSec = Date.now() / 1000
      if (root.starting && root.nowSec - root.startingSec > 20) root.starting = false
    }
  }

  // Fallback re-read while a run is live: a writer that replaces the file by rename can
  // leave the watch on the old inode.
  Timer {
    interval: 2500
    repeat: true
    running: root.phase === "running" || root.overseerBusy
    onTriggered: {
      runFile.reload()
      overseerWatcher.reload()
    }
  }

  Process {
    id: livenessProcess
    running: false
    command: []
    onExited: function(code) { root.guardAlive = (code === 0) }
  }

  Timer {
    interval: 4000
    repeat: true
    running: root.phase === "running" && root.guardPid > 0
    onTriggered: {
      if (livenessProcess.running) return
      // Verify the PID is actually a guard process, not a recycled PID. On Linux
      // /proc/<pid>/cmdline is the proof; fall back to kill -0 where /proc is absent.
      livenessProcess.command = ["sh", "-c", "p=\"$1\"; if [ -r \"/proc/$p/cmdline\" ]; then tr '\\0' ' ' < \"/proc/$p/cmdline\" | grep -q \"hermes-update-guard\"; else kill -0 \"$p\" 2>/dev/null; fi", "sh", String(root.guardPid)]
      livenessProcess.running = true
    }
  }

  // Refresh the guard's single machine-readable snapshot while the panel is open
  // (or a run is live): PID liveness, backup target, baseline age and Tctl.
  Timer {
    interval: 5000
    repeat: true
    running: root.opened || root.phase === "running"
    onTriggered: root.readStatus()
  }

  // ------------------------------------------------------------------ processes

  Process {
    id: startProcess
    running: false
    command: []
    onExited: function(code) {
      root.readStatus()
      if (code !== 0) {
        root.starting = false
        root.readLog()
      }
    }
    // A refused start (another run holds the lock) explains itself on stderr only.
    stderr: StdioCollector {
      id: startErr
      waitForEnd: true
      onStreamFinished: {
        var err = String(startErr.text || "").trim()
        if (err !== "") root.verifyLine = err.split("\n").pop().slice(0, 240)
      }
    }
  }

  Process {
    id: overseerProcess
    running: false
    command: []
    onRunningChanged: root.overseerBusy = running
    onExited: function(code) {
      root.overseerBusy = false
      overseerWatcher.reload()
      root.readStatus()
    }
  }

  Process {
    id: jobProcess
    running: false
    command: []
    onExited: function(code) {
      runFile.reload()
      harnessWatcher.reload()
    }
  }

  Process {
    id: statusProcess
    running: false
    command: []
    onRunningChanged: root.statusBusy = running
    onExited: function(code) { root.statusBusy = false }
    stdout: StdioCollector {
      id: statusOut
      waitForEnd: true
      onStreamFinished: {
        var out = String(statusOut.text || "").trim()
        if (out !== "") root.applyStatus(out)
      }
    }
  }

  Process {
    id: harnessProcess
    running: false
    command: []
    onRunningChanged: root.harnessBusy = running
    onExited: function(code) {
      root.harnessBusy = false
      harnessWatcher.reload()
      runFile.reload()
      root.readStatus()
    }
  }

  Process {
    id: actionProcess
    running: false
    command: []
    onRunningChanged: root.actionBusy = running
    onExited: function(code) {
      root.actionBusy = false
      runFile.reload()
      overseerWatcher.reload()
      root.readStatus()
      root.readLog()
      if (root.pendingTrigger !== "") {
        var trigger = root.pendingTrigger
        root.pendingTrigger = ""
        root.kickOverseer(trigger)
      }
    }
    stdout: StdioCollector {
      id: actionOut
      waitForEnd: true
      onStreamFinished: {
        var out = String(actionOut.text || "").trim()
        if (out !== "") root.verifyLine = out.split("\n").slice(-3).join(" · ").slice(0, 240)
      }
    }
  }

  Process {
    id: tuneProcess
    running: false
    command: []
    onRunningChanged: root.tuningBusy = running
    onExited: function(code) { tuningWatcher.reload() }
  }

  Process {
    id: dashboardProcess
    command: []
  }

  Process {
    id: logProcess
    running: false
    command: []
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.logTail = String(text || "").trim()
    }
  }

  // ------------------------------------------------------------------ actions

  function readLog() {
    if (logProcess.running) return
    // Trim each line so a long log line wraps into the tail instead of pushing the card taller.
    // Guard <=0.9.1 could leave log_path pointing at a missing file after moving the
    // live log into guard-history/ (fixed in 0.9.2): fall back to the newest history log.
    logProcess.command = [
      "sh", "-c",
      "p=\"$1\"; if [ ! -f \"$p\" ]; then p=$(ls -t \"$2\"/*.log 2>/dev/null | head -1); fi; [ -f \"$p\" ] && tail -n 4 \"$p\" | cut -c1-46",
      "sh", root.logPath, root.homeDir + "/.hermes/backups/guard-history"
    ]
    logProcess.running = true
  }

  function readStatus() {
    if (statusProcess.running) return
    statusProcess.command = [root.guardBin, "status", "--json"]
    statusProcess.running = true
  }

  function kickOverseer(trigger) {
    if (overseerProcess.running) return
    overseerProcess.command = ["python3", root.bridge, "review", "--trigger", trigger]
    overseerProcess.running = true
  }

  function kickHarness(trigger) {
    if (harnessProcess.running) return
    harnessProcess.command = ["python3", root.harnessBridge, "run", "--trigger", trigger]
    harnessProcess.running = true
  }

  function openDashboard() {
    if (dashboardProcess.running) return
    dashboardProcess.command = [root.guardBin, "dashboard"]
    dashboardProcess.running = true
  }

  // The guard owns temperature and CPU: it waits for the host to cool, then runs in its
  // own capped scope. Gating here too meant deciding from a reading the card took earlier.
  // Returns what happened, so the hotkey cannot report "started" for a refused start.
  function startUpdate() {
    if (root.starting || startProcess.running) return "starting"
    if (root.phase === "running" && !root.stalled) return "running"
    if (root.actionBusy) return "busy"
    var cmd = [root.guardBin, "update", "--detached"]
    var tune = root.tuning || {}
    if (tune.close_desktop !== false) cmd.push("--close-desktop")
    if (tune.no_secrets === true) cmd.push("--no-secrets")
    if (Number(tune.keep) > 0) cmd.push("--keep", String(tune.keep))
    root.starting = true
    root.startingSec = Date.now() / 1000
    startProcess.command = cmd
    startProcess.running = true
    root.startedOnce = true
    root.verifyLine = ""
    root.openDashboard()
    return "started"
  }

  // The model answers with an action id; the command is ours.
  function applyChoice(choice) {
    if (!choice || root.actionBusy) return
    var action = String(choice.action || "")
    if (action === "retry") {
      root.startUpdate()
      return
    }
    if (action === "stop") {
      root.overseer = Object.assign({}, root.overseer, { choices: [] })
      return
    }
    if (action === "open_log") {
      actionProcess.command = ["xdg-open", root.logPath]
      actionProcess.running = true
      return
    }
    if (action === "harness") {
      root.kickHarness("manual")
      return
    }
    if (action === "quarantine") {
      root.pendingTrigger = "quarantine"
      actionProcess.command = [root.guardBin, "quarantine", "--receipts", "--apply"]
      actionProcess.running = true
      return
    }
    if (action === "verify") {
      root.pendingTrigger = "verify"
      actionProcess.command = [root.guardBin, "verify"]
      actionProcess.running = true
      return
    }
  }

  function cycleKeep() {
    var steps = [0, 1, 2, 3, 5, 10]
    var cur = Number((root.tuning || {}).keep) || 0
    var next = steps[(steps.indexOf(cur) + 1) % steps.length]
    root.setTuning("keep=" + next)
  }

  function toggle(key) {
    var cur = (root.tuning || {})[key] === true
    root.setTuning(key + "=" + (cur ? "false" : "true"))
  }

  function setTuning(pair) {
    if (tuneProcess.running) return
    var parts = pair.split("=")
    // optimistic: the file watch confirms it a moment later
    var next = Object.assign({}, root.tuning)
    if (parts[0] === "keep") next.keep = Number(parts[1]) || 0
    else if (parts[0] === "no_secrets" || parts[0] === "close_desktop") next[parts[0]] = parts[1] === "true"
    root.tuning = next
    tuneProcess.command = ["python3", root.bridge, "tune", pair]
    tuneProcess.running = true
  }

  function stageColor(state) {
    if (state === "done") return root.green
    if (state === "active") return root.cyan
    if (state === "failed") return root.red
    return root.dim
  }

  // ------------------------------------------------------------------ bar

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.glyph
    foreground: root.phaseColor
    tooltipText: "hermes guard · " + root.phaseText
      + (root.overseerVerdict !== "" ? " · overseer: " + root.overseerVerdict : "")
    horizontalMargin: 7.5
    onPressed: function(buttonCode) { root.togglePanel() }
  }

  // `omarchy-shell mcpvot.guard toggle` opens the same card a click does — a hotkey can reach
  // it, and it is how the card is driven in a screenshot.
  ShellIpc {
    target: "mcpvot.guard"
    function toggle(): string { root.togglePanel(); return root.opened ? "open" : "closed" }
    function open(): string { root.togglePanel(true); return "open" }
    function close(): string { root.opened = false; return "closed" }
    function review(): string { root.kickOverseer("manual"); return "asked" }
    function harness(): string { root.kickHarness("manual"); return "asked" }
    function job(jobName: string): string {
      var j = String(jobName || "")
      var known = ["guard", "health", "logs", "kernel", "backup", "fleet", "omarchy", "ci", "security", "ask", "tune"]
      if (known.indexOf(j) < 0) return "unknown-job"
      if (jobProcess.running) return "busy"
      jobProcess.command = ["python3", root.harnessBridge, "run", "--job", j]
      jobProcess.running = true
      return "started:" + j
    }
    // A hotkey can start the same guarded update the START button does.
    function launch(): string { return root.startUpdate() }
    function dashboard(): string { root.openDashboard(); return "opened" }
    function state(): string {
      root.nowSec = Date.now() / 1000
      return JSON.stringify({
        phase: root.phase,
        opened: root.opened,
        overseerSuperseded: root.overseerOld,
        harnessSuperseded: root.harnessOld,
        starting: root.starting,
        stalled: root.stalled,
        guardPid: root.guardPid,
        guardPidAlive: root.guardAlive,
        guardPidVerified: root.guardPidVerified,
        runId: (root.runDoc || {}).run_id || null,
        tctlC: root.tctlC >= 0 ? root.tctlC : null,
        thermalText: root.thermalText,
        statusAt: root.statusAt,
        statusBusy: root.statusBusy,
        verifyLine: root.verifyLine,
        overseerBusy: root.overseerBusy,
        actionRunning: actionProcess.running,
        overseerRunning: overseerProcess.running,
        harnessBusy: root.harnessBusy,
        harnessRunning: harnessProcess.running,
        harnessStatus: root.harnessStatus,
        harnessAge: root.harnessAge,
        reverify: (root.runDoc || {}).reverify || null,
        reverifyText: root.reverifyText,
        exit_code: (root.runDoc || {}).exit_code,
        firstVerdictFailed: root.firstVerdictFailed,
        updater: (root.statusDoc || {}).updater || null
      })
    }
  }

  function togglePanel(force) {
    var next = force === true ? true : !root.opened
    root.opened = next
    if (next) {
      root.nowSec = Date.now() / 1000
      runFile.reload()
      overseerWatcher.reload()
      harnessWatcher.reload()
      tuningWatcher.reload()
      root.readStatus()
      if (root.phase === "pass") root.verifyLine = ""
      root.readLog()
    }
  }

  // ------------------------------------------------------------------ the control room

  PopupCard {
    id: card
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    contentWidth: card.fittedContentWidth(Style.space(372))
    contentHeight: card.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: card.contentWidth - Style.spacing.popupPadding * 2
      spacing: Style.space(8)

      // --- header ---------------------------------------------------------
      Item {
        width: parent.width
        height: headerRow.implicitHeight

        Row {
          id: headerRow
          spacing: Style.space(8)

          Text {
            id: titleText
            textFormat: Text.PlainText
            text: "HERMES GUARD"
            color: root.ink
            font.family: Style.font.family
            font.pixelSize: Style.font.subtitle
            font.letterSpacing: 1.4
            font.weight: Font.DemiBold
          }
          Text {
            textFormat: Text.PlainText
            text: root.phaseText
            color: root.phaseColor
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.letterSpacing: 0.6
          }
        }
        Row {
          anchors.right: parent.right
          y: 2
          spacing: Style.space(6)
          Text {
            textFormat: Text.PlainText
            visible: root.thermalText !== ""
            text: root.thermalText
            color: root.thermalColor
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }
          Text {
            textFormat: Text.PlainText
            text: (root.runDoc && root.runDoc.version) ? ("v" + root.runDoc.version) : ""
            color: root.faint
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }
        }
      }

      // --- stage rail -----------------------------------------------------
      Row {
        width: parent.width
        spacing: Style.space(4)

        Repeater {
          model: root.stageList
          Column {
            width: (column.width - Style.space(4) * 4) / 5
            spacing: Style.space(4)

            Rectangle {
              width: parent.width
              height: 3
              radius: 1.5
              color: root.stageColor(modelData.state)
              opacity: 1

              SequentialAnimation on opacity {
                running: modelData.state === "active" && !root.stalled
                loops: Animation.Infinite
                NumberAnimation { to: 0.35; duration: Style.duration(520); easing.type: Easing.InOutQuad }
                NumberAnimation { to: 1; duration: Style.duration(520); easing.type: Easing.InOutQuad }
              }
            }
            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: modelData.name
              color: modelData.state === "waiting" ? root.faint : root.stageColor(modelData.state)
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
              elide: Text.ElideRight
            }
          }
        }
      }

      // --- reverify note ----------------------------------------------------
      Text {
        width: parent.width
        visible: root.reverifyText !== ""
        textFormat: Text.PlainText
        text: "\u2713 " + root.reverifyText + (root.firstVerdictFailed ? " after the original verify failure" : "")
        color: root.green
        font.family: Style.font.family
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.Wrap
      }

      // --- START ------------------------------------------------------------
      Row {
        width: parent.width
        spacing: Style.space(6)

        Button {
          id: startButton
          width: parent.width - askButton.width - dashButton.width - harnessButton.width - Style.space(18)
          horizontalPadding: 12
          verticalPadding: 8
          bordered: true
          text: root.starting ? "STARTING \u2026"
            : (root.phase === "running" && !root.stalled) ? "RUNNING \u2026"
            : root.stalled ? "INTERRUPTED \u2014 START AGAIN"
            : "\u25B6  START GUARDED UPDATE"
          foreground: ((root.phase === "running" && !root.stalled) || root.starting) ? root.faint : root.cyan
          accent: root.cyan
          tooltipText: "hermes-update-guard update --detached"
            + (((root.tuning || {}).close_desktop !== false) ? " --close-desktop" : "")
            + ((root.tuning || {}).no_secrets === true ? " --no-secrets" : "")
            + (Number((root.tuning || {}).keep) > 0 ? " --keep " + root.tuning.keep : "")
          onClicked: root.startUpdate()
        }

        Button {
          id: askButton
          horizontalPadding: 10
          verticalPadding: 8
          bordered: true
          text: root.overseerBusy ? "\u2026" : "ASK"
          foreground: root.overseerBusy ? root.amber : root.ink
          accent: root.cyan
          tooltipText: "Ask the DeepSeek overseer to read the state now"
          onClicked: root.kickOverseer("manual")
        }

        Button {
          id: dashButton
          horizontalPadding: 10
          verticalPadding: 8
          bordered: true
          text: "DASH"
          foreground: root.ink
          accent: root.cyan
          tooltipText: "Open the Hermes Update Guard dashboard window (hermes-update-guard dashboard)"
          onClicked: root.openDashboard()
        }

        Button {
          id: harnessButton
          horizontalPadding: 10
          verticalPadding: 8
          bordered: true
          text: root.harnessBusy ? "\u2026" : "OPENCODE"
          foreground: root.harnessBusy ? root.amber : root.ink
          accent: root.cyan
          tooltipText: "Ask OpenCode to supervise this run manually (no auto-retry or bless)"
          onClicked: root.kickHarness("manual")
        }
      }

      Text {
        width: parent.width
        visible: root.verifyLine !== "" || root.blockerList.length > 0
          || (root.runDoc && (root.runDoc.warnings || []).length > 0) || root.stalled
        textFormat: Text.PlainText
        text: root.stalled
          ? "Stage \u201C" + (root.activeIndex >= 0 ? root.stageList[root.activeIndex].name : "?") + "\u201D has not changed and the guard pid is not alive. Read the log, then START finishes the work it still owes."
          : root.verifyLine !== "" ? root.verifyLine
          : (root.blockerList.length > 0 ? "\u2716 " + root.blockerList[0]
             : "\u26A0 " + ((root.runDoc.warnings || [])[0] || ""))
        color: root.stalled || root.blockerList.length > 0 ? root.red : root.amber
        font.family: Style.font.family
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      // --- overseer ---------------------------------------------------------
      Rectangle {
        width: parent.width
        height: 1
        color: Commons.Color.popups.border
        opacity: 0.5
      }

      Row {
        width: parent.width
        spacing: Style.space(6)

        Text {
          textFormat: Text.PlainText
          text: "OVERSEER \u00B7 DEEPSEEK"
          color: root.faint
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          font.letterSpacing: 1.0
          font.weight: Font.DemiBold
        }
        Text {
          textFormat: Text.PlainText
          text: root.overseerBusy ? "reading\u2026"
            : root.overseerVerdict === "" ? "no reading yet"
            : (root.overseerOld ? "superseded" : root.overseerVerdict) + (root.overseerAge !== "" ? " \u00B7 " + root.overseerAge : "")
          color: root.overseerBusy ? root.cyan : root.overseerColor
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          font.weight: Font.DemiBold
        }
      }

      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: root.overseerBusy
          ? "The DeepSeek overseer is reading the guard's measured state."
          : root.overseerOld ? "The guard has verified again since this reading. Press ASK for a new one."
          : (root.overseer && root.overseer.headline) ? String(root.overseer.headline)
          : "Press ASK to have the overseer read this state."
        color: (root.overseerBusy || root.overseerOld) ? root.faint : root.ink
        font.family: Style.font.family
        font.pixelSize: Style.font.body
        wrapMode: Text.WordWrap
      }

      Column {
        width: parent.width
        spacing: Style.space(2)
        visible: root.notes.length > 0 && !root.overseerBusy

        Repeater {
          model: root.notes
          Text {
            width: column.width
            textFormat: Text.PlainText
            text: "\u00B7 " + modelData
            color: root.faint
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
          }
        }
      }

      // trouble-choose: the model names an action id, the widget owns the command
      Column {
        width: parent.width
        spacing: Style.space(4)
        visible: root.choices.length > 0 && !root.overseerBusy && !root.choicesStale

        Repeater {
          model: root.choices
          Button {
            width: parent.width
            horizontalPadding: 10
            verticalPadding: 6
            bordered: true
            text: String(modelData.label || modelData.action)
            foreground: modelData.action === "retry" ? root.green
              : modelData.action === "stop" ? root.faint
              : root.cyan
            accent: root.cyan
            tooltipText: String(modelData.why || "")
            onClicked: root.applyChoice(modelData)
          }
        }
      }

      // --- OpenCode -----------------------------------------------------------
      Rectangle {
        width: parent.width
        height: 1
        color: Commons.Color.popups.border
        opacity: 0.5
        visible: root.harnessBusy || root.harnessStatus !== ""
      }

      Row {
        width: parent.width
        spacing: Style.space(6)
        visible: root.harnessBusy || root.harnessStatus !== ""

        Text {
          textFormat: Text.PlainText
          text: "OPENCODE OVERSEER"
          color: root.faint
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          font.letterSpacing: 1.0
          font.weight: Font.DemiBold
        }
        Text {
          textFormat: Text.PlainText
          text: root.harnessBusy ? "supervising\u2026"
            : (root.harnessOld ? "superseded" : root.harnessStatus) + (root.harnessAge !== "" ? " \u00B7 " + root.harnessAge : "")
          color: root.harnessBusy ? root.cyan : root.harnessColor
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          font.weight: Font.DemiBold
        }
      }

      Text {
        width: parent.width
        visible: root.harnessBusy || root.harnessStatus !== ""
        textFormat: Text.PlainText
        text: root.harnessBusy
          ? "OpenCode is supervising and can run safe repairs."
          : root.harnessOld ? "The guard has verified again since this reading. Press OPENCODE for a new one."
          : (root.harness && root.harness.headline) ? String(root.harness.headline) : "no OpenCode reading yet"
        color: (root.harnessBusy || root.harnessOld) ? root.faint : root.ink
        font.family: Style.font.family
        font.pixelSize: Style.font.body
        wrapMode: Text.WordWrap
      }

      Column {
        width: parent.width
        spacing: Style.space(2)
        visible: (root.harnessNotes.length > 0 || root.harnessActions.length > 0) && !root.harnessBusy

        Repeater {
          model: root.harnessActions.slice(0, 4).concat(root.harnessNotes)
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: "\u00B7 " + modelData
            color: root.faint
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
          }
        }
      }

      // --- fine-tune ----------------------------------------------------------
      Rectangle {
        width: parent.width
        height: 1
        color: Commons.Color.popups.border
        opacity: 0.5
      }

      Row {
        width: parent.width
        spacing: Style.space(6)

        Text {
          textFormat: Text.PlainText
          text: "TUNE"
          color: root.faint
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          font.letterSpacing: 1.0
          font.weight: Font.DemiBold
          anchors.verticalCenter: parent.verticalCenter
        }

        Button {
          horizontalPadding: 8
          verticalPadding: 4
          bordered: true
          fontSize: Style.font.bodySmall
          text: "keep " + (Number((root.tuning || {}).keep) > 0 ? String(root.tuning.keep) : "all")
          foreground: Number((root.tuning || {}).keep) > 0 ? root.cyan : root.faint
          accent: root.cyan
          tooltipText: "How many old restore points to keep (--keep N; all = keep everything)"
          onClicked: root.cycleKeep()
        }

        Button {
          horizontalPadding: 8
          verticalPadding: 4
          bordered: true
          fontSize: Style.font.bodySmall
          text: ((root.tuning || {}).no_secrets === true ? "\u2717" : "\u2713") + " full backup"
          foreground: (root.tuning || {}).no_secrets === true ? root.amber : root.green
          accent: root.cyan
          tooltipText: "Include .env and auth.json in the restore point (--no-secrets turns this off)"
          onClicked: root.toggle("no_secrets")
        }

        Button {
          horizontalPadding: 8
          verticalPadding: 4
          bordered: true
          fontSize: Style.font.bodySmall
          text: ((root.tuning || {}).close_desktop === false ? "\u2717" : "\u2713") + " close desktop"
          foreground: (root.tuning || {}).close_desktop === false ? root.amber : root.cyan
          accent: root.cyan
          tooltipText: "Close the Hermes desktop app before the update (--close-desktop)"
          onClicked: root.toggle("close_desktop")
        }
      }

      // --- log tail -----------------------------------------------------------
      Text {
        width: parent.width
        visible: root.logTail !== ""
        textFormat: Text.PlainText
        text: root.logLabel
        color: root.faint
        font.family: Style.font.family
        font.pixelSize: Style.font.bodySmall
        font.letterSpacing: 1.0
        font.weight: Font.DemiBold
      }

      Text {
        width: parent.width
        visible: root.logTail !== ""
        textFormat: Text.PlainText
        text: root.logTail
        color: root.faint
        font.family: Style.font.family
        font.pixelSize: Math.max(9, Style.font.bodySmall - 1)
        wrapMode: Text.WrapAnywhere
        maximumLineCount: 5
        elide: Text.ElideRight
      }
    }
  }
}
