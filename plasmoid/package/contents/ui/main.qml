/*
 * Dell Battery Balance - Plasma 6 applet
 * Copyright (C) 2026 ChiefGyk3D
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
import QtQuick
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.notification as KNotification

PlasmoidItem {
    id: root

    readonly property string cli: "/usr/local/bin/dell-battery-balance"
    readonly property string controlExe: "/usr/local/libexec/dbb-control"
    readonly property string configureExe: "/usr/local/libexec/dbb-configure"

    // Parsed output of `status --json`; null until the first poll returns.
    property var info: null
    property string lastError: ""
    property bool busy: false

    // True while a privileged action is in flight, so the buttons can be
    // disabled rather than queueing a second pkexec prompt behind the first.
    property bool acting: false
    property bool _preserveActionError: false

    readonly property bool fieldMode: info && info.field_mode === true

    readonly property bool hasPending: !!(info && info.pending && Object.keys(info.pending).length > 0)

    // Pack names must match this before we bother spawning a pkexec prompt
    // for them; the CLI re-validates on the privileged side regardless.
    // Disallow a leading '-' so names can never be parsed as option flags.
    function validPackName(s) {
        return /^[A-Za-z0-9_][A-Za-z0-9_-]{0,15}$/.test(s || "");
    }

    // POSIX single-quote one argument for the shell backing Plasma's
    // executable DataSource. Refuses NUL bytes.
    function shQuote(arg) {
        const s = String(arg);
        if (s.indexOf("\0") !== -1) {
            throw new Error("NUL byte in command argument");
        }
        return "'" + s.replace(/'/g, "'\\''") + "'";
    }

    function joinCmd(argv) {
        return argv.map(shQuote).join(" ");
    }

    // Escape HTML metacharacters before passing status-derived strings into
    // KNotification, which interprets basic HTML markup in notification text.
    function escapeHtml(s) {
        return String(s === null || s === undefined ? "" : s)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    readonly property string statusCmd: joinCmd([cli, "status", "--json"])

    // Pending identity questions already notified during this applet session,
    // keyed by "<slot>:<tenure_id>". Primed silently on the first poll so
    // restarting plasmashell does not replay open questions.
    property bool _pendingPrimed: false
    property var _seenPending: ({})

    // "3 min ago" for an ISO-8601 timestamp; "" when it will not parse.
    function ageText(iso) {
        if (!iso) return "";
        const t = Date.parse(iso);
        if (isNaN(t)) return "";
        const m = Math.round((Date.now() - t) / 60000);
        if (m < 1) return i18n("just now");
        if (m < 60) return i18n("%1 min ago", m);
        const h = Math.round(m / 60);
        if (h < 48) return i18n("%1 h ago", h);
        return i18n("%1 d ago", Math.round(h / 24));
    }

    // A number with a unit, or the shared "no data yet" placeholder.
    function fmtNum(v, dp, unit) {
        if (v === null || v === undefined) return i18n("no data yet");
        return i18n("%1%2", Number(v).toFixed(dp), unit);
    }

    // One Notification object per raised event; autoDelete frees it once
    // shown. The component name matches /usr/share/knotifications6/
    // dell_battery_balance.notifyrc, which install.sh places.
    Component {
        id: notifier
        KNotification.Notification {
            componentName: "dell_battery_balance"
            iconName: "battery-profile-powersave"
            autoDelete: true
        }
    }

    // Map a state event to [notifyrc event id, title]; null when it is not
    // an event-driven notification condition. identityPending is driven by
    // info.pending in raisePendingNotifications() so deferred ePPID reads do
    // not raise spurious popups.
    function notifyEventFor(ev) {
        const d = ev.detail || "";
        if (ev.kind === "profile" && d.indexOf("(revert:") !== -1)
            return ["revertFired", i18n("Profile reverted")];
        if (ev.kind === "firmware")
            return ["firmwareMismatch", i18n("Firmware disagrees with the requested ceiling")];
        if (ev.kind === "warning") {
            if (d.indexOf("removed at ") !== -1)
                return ["packRemovedHigh", i18n("Pack removed at high charge")];
            if (d.indexOf("reports the same identity") !== -1)
                return ["packWarning", i18n("Duplicate pack identity detected")];
            if (d.indexOf("firmware cycle count went down") !== -1)
                return ["packWarning", i18n("Firmware cycle count decreased")];
            if (d.indexOf("against the identity") !== -1)
                return ["packWarning", i18n("Pack identity overridden")];
            return ["packWarning", i18n("Battery pack warning")];
        }
        if (ev.kind === "revert-warning")
            return ["revertWarning", i18n("Profile reverts soon")];
        if (ev.kind === "overnight" && d.indexOf("top-off started") === 0)
            return ["topoffStarted", i18n("Top-off started")];
        return null;
    }

    // Fire identityPending only when info.pending actually contains a new
    // unanswered question (never on deferred ePPID occupancy-change events).
    function raisePendingNotifications() {
        const pend = (info && info.pending && typeof info.pending === "object") ? info.pending : {};
        const currentKeys = {};
        for (const slot of Object.keys(pend)) {
            const q = pend[slot];
            if (!q) continue;
            const idPart = (q.tenure_id !== undefined && q.tenure_id !== null)
                ? q.tenure_id : (q.opened_ts || "");
            const key = slot + ":" + idPart;
            currentKeys[key] = true;
            if (_pendingPrimed && !_seenPending[key] && plasmoid.configuration.notify) {
                const prev = q.previous_pack ? i18n(" (was %1)", q.previous_pack) : "";
                const detail = i18n("%1%2: %3 (guess: %4)", slot, prev, q.reason || "change", q.guess || "unsure");
                const n = notifier.createObject(root, {
                    eventId: "identityPending",
                    title: escapeHtml(i18n("Which pack is this?")),
                    text: escapeHtml(detail)
                });
                n.sendEvent();
            }
        }
        _seenPending = currentKeys;
        _pendingPrimed = true;
    }

    // Root has no session bus, so the applet raises notifications from the
    // events it sees in status. Once per event id: the high-water mark
    // lives in KConfig, so a restart does not re-notify. -1 means this
    // applet instance has never run; adopt the backlog silently.
    function raiseNotifications() {
        if (!info || !info.events) return;
        const evs = info.events.filter(e => typeof e.id === "number");
        if (evs.length === 0) return;
        // Ids restart only if the state file was replaced by hand (reset
        // --all keeps the sequence). Treat a visible high id below the
        // watermark as a fresh state and adopt it silently, like first run.
        const visibleHigh = Math.max(...evs.map(e => e.id));
        let seen = plasmoid.configuration.lastNotifiedEventId;
        if (seen >= 0 && visibleHigh < seen) seen = -1;
        let high = seen;
        for (const ev of evs) {
            if (ev.id <= seen) continue;
            if (ev.id > high) high = ev.id;
            if (seen < 0 || !plasmoid.configuration.notify) continue;
            const m = notifyEventFor(ev);
            if (!m) continue;
            const n = notifier.createObject(root, {
                eventId: m[0],
                title: escapeHtml(m[1]),
                text: escapeHtml(ev.detail)
            });
            n.sendEvent();
        }
        if (high !== seen) plasmoid.configuration.lastNotifiedEventId = high;
    }

    Plasmoid.icon: fieldMode ? "battery-profile-performance"
                             : "battery-profile-powersave"

    toolTipMainText: i18n("Dell Battery Balance")
    toolTipSubText: {
        if (lastError !== "") {
            return lastError;
        }
        if (!info) {
            return i18n("Reading battery state...");
        }
        if (fieldMode) {
            return i18n("Field mode: wear protection is OFF");
        }
        const d = info.divergence_efc;
        return d === null || d === undefined
            ? i18n("No wear history yet")
            : i18n("Wear divergence: %1 EFC", d.toFixed(2));
    }

    Plasma5Support.DataSource {
        id: exec
        engine: "executable"
        connectedSources: []

        onNewData: (source, payload) => {
            disconnectSource(source);
            root.handleResult(source, payload);
        }

        function run(cmd) {
            connectSource(cmd);
        }
    }

    function refresh() {
        busy = true;
        exec.run(statusCmd);
    }

    // Privileged actions go through the scoped wrappers so the CLI never
    // runs as root: pkexec --user drops to the dell-battery-balance
    // service account, and the wrapper enforces its own action class.
    // Every argument is POSIX single-quoted before hitting the shell engine.
    function act(args, configure) {
        if (acting) return;
        if (!Array.isArray(args) || args.length === 0) return;
        const exe = configure ? configureExe : controlExe;
        let cmd;
        try {
            cmd = joinCmd(["pkexec", "--user", "dell-battery-balance", exe].concat(args));
        } catch (e) {
            lastError = i18n("Refused invalid command argument");
            return;
        }
        acting = true;
        _preserveActionError = false;
        exec.run(cmd);
    }

    function handleResult(source, payload) {
        const stdout = (payload["stdout"] || "").trim();
        const stderr = (payload["stderr"] || "").trim();
        const code = payload["exit code"];

        if (source === statusCmd) {
            busy = false;
            if (code !== 0) {
                lastError = stderr !== "" ? stderr : i18n("status failed");
                _preserveActionError = false;
                return;
            }
            try {
                info = JSON.parse(stdout);
                if (_preserveActionError) {
                    _preserveActionError = false;
                } else {
                    lastError = "";
                }
                raiseNotifications();
                raisePendingNotifications();
            } catch (e) {
                lastError = i18n("Could not parse status output");
            }
            return;
        }

        // A privileged action finished. pkexec exits 126 when the user
        // dismisses the prompt. Exit 127 indicates authorization failure or a
        // missing binary and must be surfaced rather than hidden.
        acting = false;
        if (code === 126) {
            lastError = "";
            _preserveActionError = false;
        } else if (code === 127) {
            lastError = stderr !== "" ? stderr : i18n("Authorization failed or pkexec was not found (exit 127)");
            _preserveActionError = true;
        } else if (code !== 0) {
            lastError = stderr !== "" ? stderr : i18n("Action failed (exit %1)", code);
            _preserveActionError = true;
        } else {
            lastError = "";
            _preserveActionError = false;
        }
        refresh();
    }

    Timer {
        interval: Math.max(10, Plasmoid.configuration.pollInterval) * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refresh()
    }

    compactRepresentation: CompactRepresentation {}
    fullRepresentation: FullRepresentation {}

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: i18n("Refresh now")
            icon.name: "view-refresh"
            onTriggered: root.refresh()
        }
    ]
}
