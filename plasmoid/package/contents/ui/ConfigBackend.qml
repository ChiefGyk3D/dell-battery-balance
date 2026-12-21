/*
 * Copyright (C) 2026 ChiefGyk3D
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
import QtQuick
import org.kde.plasma.plasma5support as Plasma5Support

// Shared by the config pages: read the live config or status as JSON, run a
// privileged subcommand, or apply a replacement config through the
// configure-class polkit action. Each call is one shell command through the
// executable engine, so the pages stay declarative.
Item {
    id: backend

    property string cli: "/usr/local/bin/dell-battery-balance"
    property string controlExe: "/usr/local/libexec/dbb-control"
    property string configureExe: "/usr/local/libexec/dbb-configure"
    property string serviceUser: "dell-battery-balance"
    // Overridable so the pipeline can be exercised unprivileged (see tools/).
    property var privArgs: ["pkexec", "--user", "dell-battery-balance"]
    property var applyArgs: ["config", "apply", "--json", "--"]
    property bool busy: false
    // What the in-flight command is: "get" | "status" | "apply" | "act".
    // Routing on this, not on the command text, so a pack or profile name
    // can never be mistaken for one of our own markers.
    property string _kind: ""

    signal loaded(var cfg)
    signal statusLoaded(var info)
    signal applied()
    signal actionDone(string source)
    signal failed(string message)
    signal cancelled()

    Plasma5Support.DataSource {
        id: exec
        engine: "executable"
        connectedSources: []
        onNewData: (source, payload) => {
            disconnectSource(source);
            backend.busy = false;
            backend.handle(source, payload);
        }
    }

    function run(cmd, kind) {
        if (busy) return;   // one command at a time; the pages disable their controls while busy
        busy = true;
        _kind = kind;
        exec.connectSource(cmd);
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

    function load() { run(joinCmd([cli, "config", "get", "--json"]), "get"); }
    function loadStatus() { run(joinCmd([cli, "status", "--json"]), "status"); }

    function act(args, configure) {
        if (!Array.isArray(args) || args.length === 0) return;
        const exe = configure ? configureExe : controlExe;
        const prefix = Array.isArray(privArgs) ? privArgs : [];
        let cmd;
        try {
            cmd = joinCmd(prefix.concat([exe], args));
        } catch (e) {
            failed(i18n("refused invalid command argument"));
            return;
        }
        run(cmd, "act");
    }

    // The service account cannot read $XDG_RUNTIME_DIR (mode 700), so the
    // candidate goes through a private mktemp file in /tmp (umask 077, mode
    // 0600, cleaned up on EXIT/INT/TERM/HUP). When invoking through the
    // service account, a per-user ACL grants read access only to serviceUser
    // instead of making the file world-readable. Base64 plus positional
    // parameters keeps JSON and command tokens out of shell interpolation
    // entirely (Qt.btoa encodes UTF-8).
    function apply(cfg) {
        const b64 = Qt.btoa(JSON.stringify(cfg));
        const prefix = Array.isArray(privArgs) ? privArgs : [];
        const verb = Array.isArray(applyArgs) ? applyArgs : ["config", "apply", "--json", "--"];
        const aclUser = (prefix.length > 0 && serviceUser) ? serviceUser : "";
        const script = [
            "set -eu",
            "umask 077",
            "b64=$1; acl_user=$2; shift 2",
            "f=$(mktemp /tmp/dbb-config-XXXXXX.json)",
            "trap 'rm -f -- \"$f\"' EXIT",
            "trap 'rm -f -- \"$f\"; exit 130' INT",
            "trap 'rm -f -- \"$f\"; exit 143' TERM",
            "trap 'rm -f -- \"$f\"; exit 129' HUP",
            "printf '%s' \"$b64\" | base64 -d > \"$f\"",
            "if [ -n \"$acl_user\" ]; then command -v setfacl >/dev/null 2>&1 || { printf '%s\\n' 'setfacl not found; refusing to stage world-readable config' >&2; exit 2; }; setfacl -m \"u:${acl_user}:r\" -- \"$f\"; fi",
            "\"$@\" \"$f\""
        ].join("; ");
        let cmd;
        try {
            cmd = joinCmd(["sh", "-c", script, "_", b64, aclUser].concat(prefix, [configureExe], verb));
        } catch (e) {
            failed(i18n("refused invalid command argument"));
            return;
        }
        run(cmd, "apply");
    }

    function handle(source, payload) {
        const kind = _kind;
        _kind = "";
        const stdout = (payload["stdout"] || "").trim();
        const stderr = (payload["stderr"] || "").trim();
        const code = payload["exit code"];
        if (kind === "get" || kind === "status") {
            if (code !== 0) {
                failed(stderr !== "" ? stderr : i18n("could not read the tool's output"));
                return;
            }
            try {
                const parsed = JSON.parse(stdout);
                if (kind === "status") statusLoaded(parsed); else loaded(parsed);
            } catch (e) {
                failed(i18n("could not parse the tool's output"));
            }
            return;
        }
        // pkexec exits 126 when the prompt is dismissed and 127 when
        // authorization is refused; neither is an error to show.
        if (code === 126 || code === 127) { cancelled(); return; }
        if (code !== 0) {
            failed(stderr !== "" ? stderr : i18n("action failed (exit %1)", code));
            return;
        }
        if (kind === "apply") applied(); else actionDone(source);
    }
}
