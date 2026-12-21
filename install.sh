#!/usr/bin/env bash
# Install dell-battery-balance with a scoped service account. Run as root.
set -euo pipefail
[[ $EUID -eq 0 ]] || {
    echo "run as root: sudo ./install.sh" >&2
    exit 1
}
src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SVC=dell-battery-balance
ddv_cycles=0
case "${1:-}" in
    "") ;;
    --ddv-cycles) ddv_cycles=1 ;;
    *)
        echo "usage: sudo ./install.sh [--ddv-cycles]" >&2
        exit 2
        ;;
esac

# Python 3.13 or newer is required (argparse "--" handling; see README).
python3 -c 'import sys; sys.exit(sys.version_info < (3, 13))' || {
    echo "Python 3.13 or newer is required (found $(python3 -V 2>&1)). Supported: Debian 13, Parrot, Pop!_OS with a 3.13 interpreter." >&2
    exit 1
}

# Stop anything from the previous layout.
systemctl disable --now dell-battery-balance-sample.timer 2>/dev/null || true
systemctl disable --now dell-battery-balance.timer 2>/dev/null || true
rm -f /etc/systemd/system/dell-battery-balance-sample.{service,timer} \
    /usr/share/polkit-1/actions/com.chiefgyk3d.dellbatterybalance.policy

getent group "$SVC" >/dev/null || groupadd --system "$SVC"
getent passwd "$SVC" >/dev/null ||
    useradd --system --gid "$SVC" --home-dir "/var/lib/$SVC" --shell /usr/sbin/nologin \
        --comment "dell-battery-balance service" "$SVC"

install -d -m755 "/usr/local/lib/$SVC"
rm -rf "/usr/local/lib/${SVC:?}/dbb"
cp -r "$src/dbb" "/usr/local/lib/$SVC/"
find "/usr/local/lib/$SVC" -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
# ProtectSystem=strict makes the tree read-only for the service, so
# precompile now -- otherwise every tick would try (and fail) to write
# __pycache__ and recompile from source every 2 minutes.
python3 -m compileall -q "/usr/local/lib/$SVC/dbb"
chmod -R a+rX "/usr/local/lib/$SVC"
install -Dm755 "$src/dell-battery-balance" /usr/local/bin/dell-battery-balance
install -Dm755 "$src/libexec/dell-battery-balance-grant" /usr/local/libexec/dell-battery-balance-grant
install -Dm755 "$src/libexec/dell-battery-balance-wake" /usr/local/libexec/dell-battery-balance-wake
install -Dm755 "$src/libexec/dell-battery-balance-cycles" /usr/local/libexec/dell-battery-balance-cycles
install -Dm755 "$src/libexec/dbb-control" /usr/local/libexec/dbb-control
install -Dm755 "$src/libexec/dbb-configure" /usr/local/libexec/dbb-configure
install -Dm644 "$src/README.md" "/usr/local/share/doc/$SVC/README.md"

install -d -m2775 -o "$SVC" -g "$SVC" "/var/lib/$SVC"
# Root-only home for the wake helper's ownership marker -- kept out of the
# service-writable state dir above so the service account can neither forge
# nor clear it (see libexec/dell-battery-balance-wake).
install -d -m755 -o root -g root "/var/lib/$SVC-wake"
install -d -m2775 -o root -g "$SVC" "/etc/$SVC"

# Tighten /var/lib/$SVC and install or tighten /etc/$SVC/config.toml strictly
# via O_NOFOLLOW|O_NONBLOCK descriptors and fchown/fchmod (no path-based TOCTOU).
/usr/bin/python3 -I - "$SVC" "/var/lib/$SVC" "/etc/$SVC" "$src/config/config.toml.default" <<'PY'
import errno
import os
import pwd
import stat
import sys

svc, state_dir, etc_dir, default_cfg = sys.argv[1:5]
pw = pwd.getpwnam(svc)
uid, gid = pw.pw_uid, pw.pw_gid
dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def tighten_tree(dir_fd, rel_label):
    st = os.fstat(dir_fd)
    if not stat.S_ISDIR(st.st_mode):
        raise SystemExit(f"install.sh: refusing non-directory {rel_label}")
    os.fchown(dir_fd, uid, gid)
    os.fchmod(dir_fd, 0o2775)
    for name in os.listdir(dir_fd):
        child_label = f"{rel_label}/{name}"
        try:
            cfd = os.open(name, file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SystemExit(f"install.sh: refusing symlink {child_label}") from exc
            raise
        try:
            cst = os.fstat(cfd)
            if stat.S_ISDIR(cst.st_mode):
                tighten_tree(cfd, child_label)
            elif stat.S_ISREG(cst.st_mode):
                os.fchown(cfd, uid, gid)
                os.fchmod(cfd, 0o600 if name == "state.lock" else 0o644)
            else:
                raise SystemExit(f"install.sh: refusing non-regular file {child_label}")
        finally:
            os.close(cfd)


sfd = os.open(state_dir, dir_flags)
try:
    tighten_tree(sfd, state_dir)
finally:
    os.close(sfd)

efd = os.open(etc_dir, dir_flags)
try:
    try:
        cfd = os.open("config.toml", file_flags, dir_fd=efd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SystemExit(f"install.sh: refusing symlink {etc_dir}/config.toml") from exc
        if exc.errno != errno.ENOENT:
            raise
        with open(default_cfg, "rb") as src_fh:
            payload = src_fh.read()
        create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        nfd = os.open("config.toml", create_flags, 0o644, dir_fd=efd)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(nfd, view)
                view = view[written:]
            os.fchown(nfd, uid, gid)
            os.fchmod(nfd, 0o644)
            os.fsync(nfd)
        finally:
            os.close(nfd)
    else:
        try:
            cst = os.fstat(cfd)
            if not stat.S_ISREG(cst.st_mode):
                raise SystemExit(f"install.sh: refusing non-regular file {etc_dir}/config.toml")
            os.fchown(cfd, uid, gid)
            os.fchmod(cfd, 0o644)
        finally:
            os.close(cfd)
finally:
    os.close(efd)
PY

install -Dm644 "$src/polkit/com.chiefgyk3d.dellbatterybalance.control.policy" /usr/share/polkit-1/actions/com.chiefgyk3d.dellbatterybalance.control.policy
install -Dm644 "$src/polkit/com.chiefgyk3d.dellbatterybalance.configure.policy" /usr/share/polkit-1/actions/com.chiefgyk3d.dellbatterybalance.configure.policy
install -Dm644 "$src/plasmoid/notifyrc/dell_battery_balance.notifyrc" /usr/share/knotifications6/dell_battery_balance.notifyrc
install -Dm644 "$src/udev/90-dell-battery-balance.rules" /etc/udev/rules.d/90-dell-battery-balance.rules
install -Dm644 "$src/systemd/dell-battery-balance.service" /etc/systemd/system/dell-battery-balance.service
install -Dm644 "$src/systemd/dell-battery-balance.timer" /etc/systemd/system/dell-battery-balance.timer
install -Dm644 "$src/systemd/dell-battery-balance-check.service" /etc/systemd/system/dell-battery-balance-check.service
install -Dm644 "$src/systemd/dell-battery-balance-resume.service" /etc/systemd/system/dell-battery-balance-resume.service

# Firmware cycle count. Where the batteries implement ACPI _BIF rather than
# _BIX (the Latitude 5430 Rugged), the kernel's cycle_count is a placeholder
# 0; Dell's DDV WMI interface has the pack's real count, readable only with
# the acpi_call module. Report what this machine has; enable on request.
DDV_GUID=8A42EA14-4F2A-FD45-6422-0087F7A7E608
MODLOAD=/etc/modules-load.d/$SVC-acpi_call.conf
echo
echo "Firmware cycle count:"
placeholder=1
for b in /sys/class/power_supply/BAT*; do
    [[ -r $b/cycle_count ]] || continue
    c=$(<"$b/cycle_count")
    echo "  ${b##*/}: kernel cycle_count = $c"
    [[ $c == 0 ]] || placeholder=0
done
if ! compgen -G "/sys/bus/wmi/devices/$DDV_GUID*" >/dev/null; then
    echo "  No Dell DDV WMI interface (dell-wmi-ddv); only the kernel's value is available."
elif [[ $ddv_cycles -eq 1 ]]; then
    if ! modinfo acpi_call >/dev/null 2>&1; then
        if command -v apt-get >/dev/null; then
            if ! apt-get install -y acpi-call-dkms; then
                echo "  ERROR: failed to install acpi-call-dkms (check apt sources, kernel headers, and DKMS build logs)." >&2
                exit 1
            fi
        else
            echo "  ERROR: acpi_call is not installed; install your distribution's acpi_call (DKMS) package and rerun with --ddv-cycles." >&2
            exit 1
        fi
    fi
    if modprobe acpi_call; then
        tmp_modload="$(mktemp)"
        if ! printf 'acpi_call\n' >"$tmp_modload" || ! install -Dm644 -o root -g root "$tmp_modload" "$MODLOAD"; then
            rm -f "$tmp_modload"
            echo "  ERROR: failed to install $MODLOAD." >&2
            exit 1
        fi
        rm -f "$tmp_modload"
        echo "  acpi_call loaded and set to load at boot ($MODLOAD)."
        echo "  /proc/acpi/call mode: $(stat -c %a /proc/acpi/call) (root only is expected)"
        /usr/local/libexec/dell-battery-balance-cycles
        if [[ -s /run/$SVC-cycles/cycles ]]; then
            sed 's/^/  DDV WMI cycle count: /' "/run/$SVC-cycles/cycles"
        else
            echo "  DDV WMI returned no cycle count this machine's packs could be matched to; nothing will be read." >&2
        fi
    else
        echo "  ERROR: modprobe acpi_call failed (check Secure Boot module signing, DKMS status, and kernel headers)." >&2
        exit 1
    fi
elif [[ -e $MODLOAD ]]; then
    echo "  Read from the packs through Dell WMI (acpi_call, enabled earlier)."
elif [[ $placeholder -eq 1 ]]; then
    echo "  All 0: likely the ACPI placeholder, not the packs. Confirmed on the"
    echo "  Latitude 5430 Rugged, where the packs' real count is readable through"
    echo "  Dell WMI. To enable it (installs acpi-call-dkms; see README, Firmware"
    echo "  cycle count):  sudo $src/install.sh --ddv-cycles"
fi

udevadm control --reload
/usr/local/libexec/dell-battery-balance-grant
systemctl daemon-reload
systemctl enable dell-battery-balance-resume.service
systemctl enable --now dell-battery-balance.timer

if [[ -n "${SUDO_USER:-}" ]] && command -v kpackagetool6 >/dev/null; then
    sudo -u "$SUDO_USER" -- kpackagetool6 --type Plasma/Applet --upgrade "$src/plasmoid/package" 2>/dev/null ||
        sudo -u "$SUDO_USER" -- kpackagetool6 --type Plasma/Applet --install "$src/plasmoid/package"
fi

echo
echo "Installed. Service account: $SVC. Timer: dell-battery-balance.timer (tick every 2 min)."
echo "Config: /etc/$SVC/config.toml   State: /var/lib/$SVC"
echo "Verify:  sudo -u $SVC /usr/local/bin/dell-battery-balance status"
