import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model

// Calendar popup — single-column, pill-driven. This file is the container:
// it owns state (synced state.json, view mode, selected day, settings
// persistence) and the gws plumbing, and delegates rendering to the Clock*
// components. Order: hero → year/life rails → view area (Month/Week/Upcoming/
// Tasks) → pills → events card → actions → forms → settings → footer.
Panel {
  id: root
  moduleName: "parm.clock"
  ipcTarget: "parm.clock"
  manageIpc: false

  property var anchorItem: null
  property var hostWidget: null
  readonly property var barIdentity: hostWidget || root

  property date today: new Date()
  readonly property string todayKey: Model.keyForDate(today)

  property int viewYear: today.getFullYear()
  property int viewMonth: today.getMonth()
  readonly property date viewDate: new Date(viewYear, viewMonth, 1)
  readonly property bool viewingCurrentMonth: viewYear === today.getFullYear() && viewMonth === today.getMonth()

  // state is bound to stateFile below (bounded reader).
  readonly property string statePath: Quickshell.env("HOME") + "/.local/state/parm.clock/state.json"
  readonly property var eventIdx: Model.eventIndex(state.events)

  property string selectedKey: todayKey

  readonly property bool showCompletedTasks: setting("showCompletedTasks", false)
  readonly property var filteredTasks: {
    if (root.showCompletedTasks) return state.tasks || []
    var out = []
    var list = state.tasks || []
    for (var i = 0; i < list.length; i++) if (list[i].status !== "completed") out.push(list[i])
    return out
  }

  readonly property bool showTaskBadge: setting("showTaskBadge", true)
  readonly property string badgeMode: setting("badgeCount", "dueToday")
  readonly property int syncIntervalMin: Model.parseSyncInterval(setting("syncIntervalMin", Model.DEFAULT_SYNC_INTERVAL_MIN), Model.DEFAULT_SYNC_INTERVAL_MIN)
  property bool settingsVisible: false
  // Non-null while the detail view has replaced the calendar area. Held by id
  // rather than by reference so a sync that rewrites state.json re-resolves to
  // the fresh copy instead of pinning a stale event object.
  property string detailEventId: ""
  readonly property var detailEvent: {
    if (root.detailEventId === "") return null
    var list = root.state.events || []
    for (var i = 0; i < list.length; i++) if (list[i].id === root.detailEventId) return list[i]
    return null
  }
  readonly property bool detailVisible: !!root.detailEvent
  readonly property var hiddenCalendars: {
    var v = setting("hiddenCalendars", [])
    return Array.isArray(v) ? v : []
  }
  readonly property string viewMode: {
    var v = String(setting("panelView", "month"))
    return v === "week" || v === "upcoming" || v === "tasks" ? v : "month"
  }

  readonly property real yearDone: Model.yearProgress(today.getFullYear(), today.getMonth(), today.getDate())
  readonly property int yearDonePercent: Model.yearProgressPercent(today.getFullYear(), today.getMonth(), today.getDate())

  readonly property int birthYear: Model.parseBirthYear(setting("birthYear", 0), today.getFullYear())
  readonly property int age: Model.ageFromBirthYear(birthYear, today.getFullYear())
  readonly property int lifeExpectancy: Model.parseLifeExpectancy(setting("lifeExpectancy", 0))
  readonly property real lifeDone: Model.lifeProgress(age, lifeExpectancy)
  readonly property int lifeDonePercent: Model.lifeProgressPercent(age, lifeExpectancy)
  property bool editingLife: false

  readonly property int weekStart: Model.normalizedWeekStart(setting("weekStartDay", null), Qt.locale().firstDayOfWeek)
  readonly property var labelLocale: Qt.locale("en_US")
  readonly property string nextWeekStartLabel: labelLocale.dayName(Model.toggledWeekStart(weekStart), Locale.LongFormat)
  readonly property var weekdays: Model.weekdayOrder(weekStart)
  readonly property var weeks: Model.monthGrid(viewYear, viewMonth, weekStart, todayKey)
  readonly property var weekKeys: Model.weekKeysFor(root.selectedKey || root.todayKey, root.weekStart)

  readonly property color contentForeground: bar ? bar.foreground : Commons.Color.foreground
  readonly property string contentFontFamily: bar ? bar.fontFamily : Style.font.family

  // ---- navigation / selection

  function selectDay(key) { root.selectedKey = key }
  function goToToday() {
    root.viewYear = today.getFullYear()
    root.viewMonth = today.getMonth()
    root.selectedKey = todayKey
  }
  function moveMonth(delta) {
    var next = Model.stepMonth(viewYear, viewMonth, delta)
    root.viewYear = next.year
    root.viewMonth = next.month
  }
  function moveYear(delta) { moveMonth(delta * 12) }
  function moveWeek(delta) {
    var cur = root.weekKeys[3] || root.selectedKey || root.todayKey
    var key = Model.stepWeek(cur, delta)
    root.selectedKey = key
    var d = Model.keyToDate(key)
    if (d) { root.viewYear = d.getFullYear(); root.viewMonth = d.getMonth() }
  }

  // ---- panel chrome

  function open() {
    refresh()
    root.controller.show()
    Qt.callLater(function() { if (root.opened) setCenterHoverRevealSuppressed(true) })
  }
  function close() {
    setCenterHoverRevealSuppressed(false)
    if (root.editingLife) root.cancelEditingLife()
    root.controller.hide()
  }
  function toggle() { if (root.opened) root.close(); else root.open() }
  function switchPanel(direction) {
    if (root.bar && typeof root.bar.switchPanelFrom === "function") return root.bar.switchPanelFrom(root.barIdentity, direction)
    return false
  }
  function setCenterHoverRevealSuppressed(value) {
    if (root.bar && typeof root.bar.setCenterHoverRevealSuppressed === "function") root.bar.setCenterHoverRevealSuppressed(value)
    else if (root.bar && "centerHoverRevealSuppressed" in root.bar) root.bar.centerHoverRevealSuppressed = value
  }
  function refresh() { root.today = new Date(); root.goToToday() }

  // ---- settings persistence

  function persistSettings(values) {
    var entry = { id: root.moduleName }
    for (var existing in root.settings) if (existing !== "id") entry[existing] = root.settings[existing]
    for (var key in values) entry[key] = values[key]
    root.settings = entry
    if (root.hostWidget && "settings" in root.hostWidget) root.hostWidget.settings = entry
    if (root.bar && root.bar.shell && typeof root.bar.shell.updateEntryInline === "function")
      root.bar.shell.updateEntryInline(root.moduleName, entry)
    if ("syncIntervalMin" in values && root.bar) {
      var mins = Model.parseSyncInterval(values.syncIntervalMin, root.syncIntervalMin)
      root.bar.run("python3 " + shellQuote(applyIntervalPath) + " " + mins + " >/dev/null 2>&1 &")
    }
  }
  function setWeekStart(day) {
    var next = Model.normalizedWeekStart(day, root.weekStart)
    if (next === root.weekStart) return
    persistSettings({ weekStartDay: Model.weekStartSettingName(next) })
  }
  function toggleWeekStart() { setWeekStart(Model.toggledWeekStart(root.weekStart)) }
  function setViewMode(mode) {
    if (mode === root.viewMode) return
    persistSettings({ panelView: mode })
  }
  function toggleSettings() { root.settingsVisible = !root.settingsVisible }
  function showEventDetail(ev) { if (ev && ev.id) { root.detailEventId = ev.id; root.settingsVisible = false } }
  function closeEventDetail() { root.detailEventId = "" }
  function editEventFromDetail(ev) {
    if (!ev) return
    root.closeEventDetail()
    root.editingNewTask = false
    root.editingNewEvent = true
    Qt.callLater(function() { eventForm.openForEdit(ev) })
  }
  function toggleShowCompleted() { persistSettings({ showCompletedTasks: !root.showCompletedTasks }) }

  // ---- life rails editing

  function startEditingLife() {
    root.editingLife = true
    Qt.callLater(function() {
      bornField.text = root.birthYear > 0 ? String(root.birthYear) : ""
      expectancyField.text = String(root.lifeExpectancy)
      bornField.selectAll(); bornField.forceActiveFocus()
    })
  }
  function cancelEditingLife() {
    root.editingLife = false
    Qt.callLater(function() { if (keyCatcher) keyCatcher.forceActiveFocus() })
  }
  function handleLifeKey(event, other) {
    if (event.key === Qt.Key_Escape) { root.cancelEditingLife(); event.accepted = true }
    else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) { root.commitLife(); event.accepted = true }
    else if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) { other.selectAll(); other.forceActiveFocus(); event.accepted = true }
  }
  function clearLife() { if (root.birthYear <= 0) return; persistSettings({ birthYear: 0 }) }
  function commitLife() {
    var born = Model.parseBirthYear(bornField.text, today.getFullYear())
    var span = Model.parseLifeExpectancy(expectancyField.text)
    if (born !== root.birthYear || span !== root.lifeExpectancy) persistSettings({ birthYear: born, lifeExpectancy: span })
    cancelEditingLife()
  }

  // ---- sync + gws plumbing

  readonly property string syncLabel: Model.syncStatusLabel(root.state.syncStatus, new Date())
  readonly property bool syncStale: Model.isStale(root.state.syncStatus, new Date(), 30)
  // A stamped auth/error status turns the ↻ button red with the fix in its
  // tooltip, so a dead token is visible without reading the footer.
  readonly property bool syncFailed: {
    var st = root.state.syncStatus && root.state.syncStatus.state
    return st === "auth" || st === "error"
  }
  readonly property string syncButtonTip: root.syncFailed
    ? "Last sync failed — re-auth: gws auth login --services calendar,tasks"
    : "Sync now"
  function runSync() {
    if (root.bar) root.bar.run("python3 " + shellQuote(syncPath) + " && omarchy-shell -q parm.clock refresh")
  }
  // Qt.resolvedUrl() percent-encodes spaces and non-ASCII in the path; decode
  // before handing it to python3, or a plugin dir under e.g. /home/my name/
  // never resolves.
  function pluginPath(relative) {
    var u = Qt.resolvedUrl(relative).toString()
    return u.startsWith("file://") ? decodeURIComponent(u.slice(7)) : u
  }
  function shellQuote(s) { return "'" + String(s).replace(/'/g, "'\\''") + "'" }
  readonly property string syncPath: pluginPath("sync/sync.py")
  readonly property string mutatePath: pluginPath("sync/mutate.py")
  readonly property string applyIntervalPath: pluginPath("sync/apply_interval.py")
  readonly property string primaryCalendarId: {
    var list = root.state.calendars
    var fallback = ""
    for (var i = 0; i < list.length; i++) { var c = list[i]; if (c.primary === true) return c.id; if (fallback === "" && c.id.indexOf("@") !== -1 && c.id.indexOf("#") === -1) fallback = c.id }
    if (fallback !== "") return fallback
    return list.length > 0 ? list[0].id : "primary"
  }
  property string primaryTasklistId: root.state.tasklists.length > 0 ? root.state.tasklists[0].id : "@default"
  property string mutateOutput: ""
  property bool editingNewEvent: false
  property bool editingNewTask: false

  function toggleNewEvent() {
    root.editingNewEvent = !root.editingNewEvent
    if (root.editingNewEvent) {
      root.editingNewTask = false
      Qt.callLater(function() { eventForm.open(root.selectedKey, Model.nextHalfHourHHMM(new Date())) })
    }
  }
  function toggleNewTask() {
    root.editingNewTask = !root.editingNewTask
    if (root.editingNewTask) {
      root.editingNewEvent = false
      Qt.callLater(function() { taskForm.open() })
    }
  }
  function runMutate(args) {
    if (mutateProc.running) { console.warn("parm.clock runMutate blocked", args.length ? args[0] : "unknown", "argument count:", args.length); return }
    mutateOutput = ""
    var cmd = ["python3", root.mutatePath].concat(args)
    mutateProc.command = cmd
    mutateProc.running = true
  }
  function newEventQuick(text) { if (!text) return; runMutate(["event-quickadd", "--calendar", root.primaryCalendarId, "--text", text]) }
  function newEventForm(title, date, start, end, endDate, location, meet) {
    var args = ["event-add", "--calendar", root.primaryCalendarId, "--title", title, "--date", date]
    if (start) args = args.concat(["--start", start])
    if (end) args = args.concat(["--end", end])
    if (endDate) args = args.concat(["--end-date", endDate])
    if (location) args = args.concat(["--location", location])
    if (meet) args.push("--meet")
    runMutate(args)
  }
  function newTask(title, due) { var args = ["task-add", "--list", root.primaryTasklistId, "--title", title]; if (due) args = args.concat(["--due", due]); runMutate(args) }
  function completeTask(task) { if (!task || !task.id) return; runMutate(["task-complete", "--list", task.listId || root.primaryTasklistId, "--task", task.id]) }
  function uncompleteTask(task) { if (!task || !task.id) return; runMutate(["task-complete", "--list", task.listId || root.primaryTasklistId, "--task", task.id, "--undo"]) }
  function updateEvent(ev, title, date, start, end, endDate, location) {
    if (!ev || !ev.id) return
    var argv = ["event-update", "--calendar", ev.calendarId || root.primaryCalendarId, "--event", ev.id]
    if (title !== undefined) argv.push("--title", title)
    if (location !== undefined) argv.push("--location", location)
    // start/end are only meaningful alongside a date; the backend enforces it too.
    if (date) {
      argv.push("--date", date)
      if (start) argv.push("--start", start)
      if (end) argv.push("--end", end)
      if (endDate) argv.push("--end-date", endDate)
    }
    runMutate(argv)
  }
  function deleteEvent(ev) {
    if (!ev || !ev.id) return
    root.closeEventDetail()
    runMutate(["event-delete", "--calendar", ev.calendarId || root.primaryCalendarId, "--event", ev.id])
  }

  function deleteTask(task) { if (!task || !task.id) return; runMutate(["task-delete", "--list", task.listId || root.primaryTasklistId, "--task", task.id]) }

  function dotColor(ev) {
    var c = Model.calendarColor(root.state.calendars, ev.calendarId)
    return c !== "" ? c : Style.selectedStateColor(root.contentForeground, Commons.Color.accent)
  }
  // Event links are organizer-controlled data (a shared calendar's
  // conferenceData can carry arbitrary entry-point URIs), so only known-safe
  // schemes are opened — never via a shell, always through Qt's opener.
  readonly property var allowedUrlSchemes: ["https:"]
  // Every outbound URL goes through here, whatever built it, so the scheme
  // allowlist cannot be bypassed by adding a new call site later.
  function openUrlSafely(url) {
    if (!url || url === "") return
    var m = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(url)
    var scheme = m ? m[1].toLowerCase() : ""
    // allowedUrlSchemes stores schemes in "name:" form, but the regex capture
    // group excludes the colon, so compare in the list's own form.
    if (root.allowedUrlSchemes.indexOf(scheme + ":") === -1) {
      console.warn("parm.clock refused to open URL with untrusted scheme:", scheme || "(no scheme)")
      return
    }
    var hostMatch = /^https:\/\/([^/]+)(?:\/|$)/i.exec(url)
    var host = hostMatch ? hostMatch[1].toLowerCase() : ""
    if (host !== "google.com" && !host.endsWith(".google.com")) {
      console.warn("parm.clock refused to open non-Google URL")
      return
    }
    Qt.openUrlExternally(url)
  }
  function openEventLink(ev) { if (ev) root.openUrlSafely(ev.htmlLink || ev.meetUrl || "") }
  // First-party constant for the README sync section — never built from
  // calendar/task data, so it bypasses the organizer-data URL allowlist
  // (openUrlSafely) by design rather than by exception.
  function openRepoSyncHelp() { Qt.openUrlExternally("https://github.com/iamparmjeet/omarchy-google-calendar-clock#troubleshooting") }
  function openLocationInMaps(location) {
    var q = String(location || "").trim()
    if (q === "") return
    root.openUrlSafely("https://www.google.com/maps/search/?api=1&query=" + encodeURIComponent(q))
  }

  SystemClock {
    id: clock
    precision: SystemClock.Minutes
    onDateChanged: {
      if (Model.keyForDate(clock.date) === String(root.todayKey)) return
      var followToday = root.viewingCurrentMonth
      root.today = clock.date
      if (followToday) root.goToToday()
    }
  }
  // ClockStateFile keeps FileView from reading the file wholesale — it is
  // only a change signal; the read happens in a child process capped by a
  // single head -c, so no file swap can enlarge it.
  ClockStateFile {
    id: stateFile
    path: root.statePath
  }
  property var state: stateFile.state
  Process {
    id: mutateProc
    command: []
    stdout: StdioCollector { id: mutateOut; waitForEnd: true }
    stderr: StdioCollector { id: mutateErr; waitForEnd: true; onStreamFinished: root.mutateOutput = String(text || "").trim() }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        if (root.mutateOutput === "") root.mutateOutput = String(mutateErr.text || "").trim() || String(mutateOut.text || "").trim() || "mutate exited " + exitCode
        console.warn("parm.clock mutate failed:", root.mutateOutput)
      } else root.mutateOutput = ""
      if (stateFile) stateFile.reload()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem
    owner: root.barIdentity
    bar: root.bar
    open: root.opened
    centerOnBar: true
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(620))
    contentHeight: panel.fittedContentHeight(contentColumn.implicitHeight)

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      blocked: root.editingLife
      onMoveRequested: function(dx, dy) { if (dx !== 0) root.moveMonth(dx); if (dy !== 0) root.moveYear(dy) }
      onActivateRequested: root.goToToday()
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onTextKey: function(t) {
        if (t === "[") root.moveMonth(-1)
        else if (t === "]") root.moveMonth(1)
        else if (t === "{") root.moveYear(-1)
        else if (t === "}") root.moveYear(1)
        else if (t === "t" || t === "T") root.goToToday()
        else if (t === "w" || t === "W") root.toggleWeekStart()
        else if (t === "m" || t === "M") root.setViewMode("month")
        else if (t === "e" || t === "E") root.setViewMode("week")
        else if (t === "u" || t === "U") root.setViewMode("upcoming")
        else if (t === "a" || t === "A") root.toggleNewEvent()
      }

      Flickable {
        id: calendarScroll
        anchors.fill: parent
        contentWidth: contentColumn.width
        contentHeight: contentColumn.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        interactive: contentHeight > height || contentWidth > width

        Column {
          id: contentColumn
          width: Math.max(calendarScroll.width, Style.space(560))
          spacing: Style.space(8)

          // ---- Hero: today, centered. Click returns when browsing other months.
          Item {
            width: parent.width
            height: heroRow.height
            Row {
              id: heroRow
              anchors.horizontalCenter: parent.horizontalCenter
              spacing: Style.space(22)
              Text {
                anchors.baseline: heroDate.baseline
                text: "󰃭"
                color: heroMouse.containsMouse ? Style.hoverStateColor(root.contentForeground, Commons.Color.accent) : root.contentForeground
                font.family: root.contentFontFamily
                font.pixelSize: 48
              }
              Text {
                id: heroDate
                anchors.verticalCenter: parent.verticalCenter
                text: Qt.formatDate(root.today, "MMMM d")
                color: heroMouse.containsMouse ? Style.hoverStateColor(root.contentForeground, Commons.Color.accent) : root.contentForeground
                font.family: root.contentFontFamily
                font.pixelSize: 52
                font.bold: true
              }
            }
            MouseArea {
              id: heroMouse
              x: heroRow.x; y: heroRow.y; width: heroRow.width; height: heroRow.height
              enabled: !root.viewingCurrentMonth
              hoverEnabled: enabled
              cursorShape: Qt.PointingHandCursor
              onClicked: root.goToToday()
              PanelToolTip { visible: heroMouse.containsMouse; text: "Back to today"; fontFamily: root.contentFontFamily }
            }
          }

          // ---- Year progress (double-click to edit life figures)
          Item {
            width: parent.width
            height: yearBlock.y + yearBlock.height
            Item {
              id: yearBlock
              y: Style.space(6)
              anchors.horizontalCenter: parent.horizontalCenter
              width: Math.max(Style.space(480), contentColumn.width - Style.space(80))
              height: Math.max(yearLabel.implicitHeight, Style.space(10))
              TapHandler { enabled: !root.editingLife; onDoubleTapped: root.startEditingLife() }
              Row {
                visible: root.editingLife
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(10)
                Text { anchors.verticalCenter: parent.verticalCenter; text: "BORN"; color: Qt.darker(root.contentForeground, 1.5); font.family: root.contentFontFamily; font.pixelSize: Style.font.bodySmall; font.letterSpacing: 1 }
                TextField { id: bornField; width: Style.space(70); anchors.verticalCenter: parent.verticalCenter; placeholderText: "year"; foreground: root.contentForeground; font.family: root.contentFontFamily; inputMethodHints: Qt.ImhDigitsOnly; Keys.onPressed: function(event) { root.handleLifeKey(event, expectancyField) } }
                Text { anchors.verticalCenter: parent.verticalCenter; leftPadding: Style.space(6); text: "LIVE TO"; color: Qt.darker(root.contentForeground, 1.5); font.family: root.contentFontFamily; font.pixelSize: Style.font.bodySmall; font.letterSpacing: 1 }
                TextField { id: expectancyField; width: Style.space(60); anchors.verticalCenter: parent.verticalCenter; placeholderText: "90"; foreground: root.contentForeground; font.family: root.contentFontFamily; inputMethodHints: Qt.ImhDigitsOnly; Keys.onPressed: function(event) { root.handleLifeKey(event, bornField) } }
              }
              Text { id: yearLabel; visible: !root.editingLife; anchors.left: parent.left; anchors.verticalCenter: parent.verticalCenter; text: root.today.getFullYear(); color: Qt.darker(root.contentForeground, 1.5); font.family: root.contentFontFamily; font.pixelSize: Style.font.bodySmall; font.letterSpacing: 1 }
              Text { id: yearPercent; visible: !root.editingLife; anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter; text: root.yearDonePercent + "%"; color: root.contentForeground; font.family: root.contentFontFamily; font.pixelSize: Style.font.bodySmall }
              Rectangle {
                id: yearTrack; visible: !root.editingLife; anchors.left: yearLabel.right; anchors.right: yearPercent.left; anchors.leftMargin: Style.space(12); anchors.rightMargin: Style.space(12); anchors.verticalCenter: parent.verticalCenter; height: Style.space(6); radius: Style.cornerRadius > 0 ? height / 2 : 0; color: Qt.rgba(root.contentForeground.r, root.contentForeground.g, root.contentForeground.b, 0.12)
                Rectangle { width: Math.round(parent.width * root.yearDone); height: parent.height; radius: parent.radius; color: Style.selectedStateColor(root.contentForeground, Commons.Color.accent); Behavior on width { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } } }
              }
            }
          }

          // ---- Memento mori
          Item {
            visible: root.birthYear > 0
            width: parent.width
            height: visible ? lifeBlock.height : 0
            Item {
              id: lifeBlock
              anchors.horizontalCenter: parent.horizontalCenter
              width: Math.max(Style.space(480), contentColumn.width - Style.space(80))
              height: Math.max(lifeLabel.implicitHeight, Style.space(10))
              Text { id: lifeLabel; anchors.left: parent.left; anchors.verticalCenter: parent.verticalCenter; text: "LIFE"; color: Qt.darker(root.contentForeground, 1.5); font.family: root.contentFontFamily; font.pixelSize: Style.font.bodySmall; font.letterSpacing: 1 }
              Text { id: lifePercent; anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter; text: root.lifeDonePercent + "%"; color: root.contentForeground; font.family: root.contentFontFamily; font.pixelSize: Style.font.bodySmall }
              Rectangle { anchors.left: lifeLabel.right; anchors.right: lifePercent.left; anchors.leftMargin: Style.space(12); anchors.rightMargin: Style.space(12); anchors.verticalCenter: parent.verticalCenter; height: Style.space(6); radius: Style.cornerRadius > 0 ? height / 2 : 0; color: Qt.rgba(root.contentForeground.r, root.contentForeground.g, root.contentForeground.b, 0.12)
                Rectangle { width: Math.round(parent.width * root.lifeDone); height: parent.height; radius: parent.radius; color: Style.selectedStateColor(root.contentForeground, Commons.Color.accent); Behavior on width { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } } }
              }
              TapHandler { onDoubleTapped: root.clearLife() }
              MouseArea { id: lifeMouse; anchors.fill: parent; hoverEnabled: true; acceptedButtons: Qt.NoButton; PanelToolTip { visible: lifeMouse.containsMouse; text: "Memento Mori"; fontFamily: root.contentFontFamily } }
            }
          }

          // ---- Detail view: replaces the calendar area, pills and agenda card
          //      while an event is open. Column skips invisible children, so
          //      the blocks below collapse rather than leaving a gap.
          Loader {
            width: parent.width
            active: root.detailVisible
            visible: active
            sourceComponent: ClockEventDetail {
              width: parent.width
              ev: root.detailEvent
              calendars: root.state.calendars || []
              foreground: root.contentForeground
              fontFamily: root.contentFontFamily
              dotColor: root.dotColor
              onBack: root.closeEventDetail()
              onEditRequested: root.editEventFromDetail(ev)
              onDeleteRequested: root.deleteEvent(ev)
              onOpenExternally: root.openEventLink(ev)
              onOpenUrl: root.openUrlSafely(url)
              onOpenLocation: root.openLocationInMaps(location)
            }
          }

          // ---- Calendar area: only the active view is instantiated; switching
          //      pills destroys the old view and creates the new one.
          Item {
            visible: !root.detailVisible
            width: parent.width
            height: viewLoader.item ? Math.max(viewLoader.item.minHeight, viewLoader.item.implicitHeight) : 0
            Loader {
              id: viewLoader
              width: parent.width
              sourceComponent: root.viewMode === "month" ? monthComponent
                : root.viewMode === "week" ? weekComponent
                : root.viewMode === "upcoming" ? upcomingComponent
                : tasksComponent

              Component {
                id: monthComponent
                ClockMonthView {
                  width: parent.width
                  weeks: root.weeks
                  weekdays: root.weekdays
                  viewDate: root.viewDate
                  selectedKey: root.selectedKey
                  todayKey: root.todayKey
                  eventIndex: root.eventIdx
                  hiddenCalendars: root.hiddenCalendars
                  tasks: root.filteredTasks
                  foreground: root.contentForeground
                  fontFamily: root.contentFontFamily
                  nextWeekStartLabel: root.nextWeekStartLabel
                  dotColor: root.dotColor
                  onSelectDay: root.selectDay(key)
                  onStepMonth: root.moveMonth(delta)
                  onToggleWeekStartRequested: root.toggleWeekStart()
                }
              }
              Component {
                id: weekComponent
                ClockWeekView {
                  width: parent.width
                  weekKeys: root.weekKeys
                  todayKey: root.todayKey
                  selectedKey: root.selectedKey
                  eventIndex: root.eventIdx
                  hiddenCalendars: root.hiddenCalendars
                  foreground: root.contentForeground
                  fontFamily: root.contentFontFamily
                  dotColor: root.dotColor
                  onSelectDay: root.selectDay(key)
                  onStepWeek: root.moveWeek(delta)
                  onBackToTodayRequested: root.goToToday()
                  onOpenEvent: root.showEventDetail(ev)
                  onOpenEventExternally: root.openEventLink(ev)
                }
              }
              Component {
                id: upcomingComponent
                ClockUpcomingView {
                  width: parent.width
                  eventIndex: root.eventIdx
                  todayKey: root.todayKey
                  hiddenCalendars: root.hiddenCalendars
                  foreground: root.contentForeground
                  fontFamily: root.contentFontFamily
                  dotColor: root.dotColor
                  onOpenEvent: root.openEventLink(ev)
                  onOpenEventDetail: root.showEventDetail(ev)
                }
              }
              Component {
                id: tasksComponent
                ClockTasksView {
                  width: parent.width
                  tasks: root.filteredTasks
                  showCompleted: root.showCompletedTasks
                  foreground: root.contentForeground
                  fontFamily: root.contentFontFamily
                  onShowCompletedToggled: root.toggleShowCompleted()
                  onTaskToggled: (task && task.status === "completed") ? root.uncompleteTask(task) : root.completeTask(task)
                  onTaskDeleted: root.deleteTask(task)
                }
              }
            }
          }

          // ---- Pills: Month / Week / Upcoming / Tasks
          ClockViewPills {
            visible: !root.detailVisible
            width: parent.width
            viewMode: root.viewMode
            foreground: root.contentForeground
            fontFamily: root.contentFontFamily
            onModeChosen: root.setViewMode(mode)
          }

          Item { visible: !root.detailVisible; width: parent.width; height: Style.space(10) } // extra gap pills → events

          // ---- Events card
          ClockEventsCard {
            visible: !root.detailVisible
            width: parent.width
            viewMode: root.viewMode
            selectedKey: root.selectedKey
            todayKey: root.todayKey
            eventIndex: root.eventIdx
            hiddenCalendars: root.hiddenCalendars
            tasks: root.filteredTasks
            foreground: root.contentForeground
            fontFamily: root.contentFontFamily
            dotColor: root.dotColor
            onOpenEvent: root.openEventLink(ev)
            onOpenEventDetail: root.showEventDetail(ev)
          }

          Item { width: parent.width; height: Style.space(40) } // breathing room events → actions

          // ---- Bottom action row: Sync / Add event / Add task / Settings
          Row {
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: Style.space(6)
            Button { iconText: "󰓦"; tooltipText: root.syncButtonTip; foreground: root.syncFailed ? Commons.Color.urgent : root.contentForeground; fontFamily: root.contentFontFamily; onClicked: root.runSync() }
            Button { iconText: "󰐕"; tooltipText: "New event"; foreground: root.contentForeground; fontFamily: root.contentFontFamily; selected: root.editingNewEvent; onClicked: root.toggleNewEvent() }
            Button { iconText: "󰄳"; tooltipText: "New task [ ]"; foreground: root.contentForeground; fontFamily: root.contentFontFamily; selected: root.editingNewTask; onClicked: root.toggleNewTask() }
            Button { iconText: "󰒓"; tooltipText: "Settings"; foreground: root.contentForeground; fontFamily: root.contentFontFamily; selected: root.settingsVisible; onClicked: root.toggleSettings() }
          }

          // ---- New event form
          ClockEventForm {
            id: eventForm
            visible: root.editingNewEvent
            width: parent.width
            foreground: root.contentForeground
            fontFamily: root.contentFontFamily
            errorText: root.mutateOutput
            todayKey: root.todayKey
            weekStart: root.weekStart
            onSubmitted: {
              // One form serves both flows; editingEvent is what tells them apart.
              if (eventForm.editingEvent) root.updateEvent(eventForm.editingEvent, title, date, start, end, endDate, location)
              else root.newEventForm(title, date, start, end, endDate, location, meet)
              root.editingNewEvent = false
              eventForm.editingEvent = null
            }
            onCancelled: { root.editingNewEvent = false; eventForm.editingEvent = null }
          }

          // ---- New task form
          ClockTaskForm {
            id: taskForm
            visible: root.editingNewTask
            width: parent.width
            foreground: root.contentForeground
            fontFamily: root.contentFontFamily
            errorText: root.mutateOutput
            onSubmitted: root.newTask(title, due)
            onCancelled: root.editingNewTask = false
          }

          // ---- Settings
          ClockSettingsSection {
            visible: root.settingsVisible
            width: parent.width
            showTaskBadge: root.showTaskBadge
            badgeMode: root.badgeMode
            showCompletedTasks: root.showCompletedTasks
            syncIntervalMin: root.syncIntervalMin
            calendars: root.state.calendars
            hiddenCalendars: root.hiddenCalendars
            foreground: root.contentForeground
            fontFamily: root.contentFontFamily
            onChanged: root.persistSettings(values)
          }

          // ---- Sync status footer (message can carry gws/Google error text).
          //      While a sync failure is stamped, the footer links to the
          //      README sync section for the full re-login walkthrough. The
          //      Text + MouseArea sit in a plain Item: anchors are forbidden
          //      as direct children of the Column (it would refuse layout).
          Item {
            width: parent.width
            height: syncFooter.implicitHeight
            Text {
              id: syncFooter
              anchors.fill: parent
              horizontalAlignment: Text.AlignHCenter
              wrapMode: Text.Wrap
              text: root.syncStale ? "⚠ " + root.syncLabel : "✓ " + root.syncLabel
              textFormat: Text.PlainText
              color: root.syncStale ? Commons.Color.urgent : Qt.darker(root.contentForeground, 1.8)
              font.family: root.contentFontFamily
              font.pixelSize: Style.font.caption
              font.underline: root.syncFailed
            }
            MouseArea {
              anchors.fill: parent
              enabled: root.syncFailed
              hoverEnabled: enabled
              cursorShape: Qt.PointingHandCursor
              onClicked: root.openRepoSyncHelp()
              PanelToolTip { visible: parent.containsMouse; text: "Open sync help"; fontFamily: root.contentFontFamily }
            }
          }
        }
      }
    }
  }
}
