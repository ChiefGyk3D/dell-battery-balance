#!/usr/bin/env bash
# Reverse install.sh. Run as root. Pass --purge to also remove
# /etc/dell-battery-balance, /var/lib/dell-battery-balance, and the service user/group.
set -euo pipefail
[[ $EUID -eq 0 ]] || {
    echo "run as root: sudo ./uninstall.sh" >&2
    exit 1
}
SVC=dell-battery-balance
purge=0
case "${1:-}" in
    "") ;;
    --purge) purge=1 ;;
    *)
        echo "usage: ./uninstall.sh [--purge]" >&2
        exit 2
        ;;
esac

systemctl disable --now "$SVC.timer" 2>/dev/null || true
systemctl disable --now "$SVC-resume.service" 2>/dev/null || true

if [[ -n "${SUDO_USER:-}" ]] && command -v kpackagetool6 >/dev/null; then
    sudo -u "$SUDO_USER" -- kpackagetool6 --type Plasma/Applet \
        --remove com.chiefgyk3d.dellbatterybalance 2>/dev/null || true
fi

systemctl stop "$SVC.service" "$SVC-check.service" 2>/dev/null || true
rm -f "/etc/systemd/system/$SVC.service" \
    "/etc/systemd/system/$SVC.timer" \
    "/etc/systemd/system/$SVC-check.service" \
    "/etc/systemd/system/$SVC-resume.service"
rm -f "/etc/udev/rules.d/90-$SVC.rules"
# acpi_call stays installed and loaded until reboot (other tools may use it);
# only the boot-time load this tool added is removed.
rm -f "/etc/modules-load.d/$SVC-acpi_call.conf"
rm -rf "/run/${SVC:?}-cycles"
rm -f /usr/share/polkit-1/actions/com.chiefgyk3d.dellbatterybalance.control.policy \
    /usr/share/polkit-1/actions/com.chiefgyk3d.dellbatterybalance.configure.policy
rm -f /usr/share/knotifications6/dell_battery_balance.notifyrc

# Clear an RTC alarm only when the live RTC value still matches our marker
# (so an alarm replaced by another tool is never erased), then remove the
# marker's root-only directory outright -- it is not part of the
# service-writable state dir and so is not covered by --purge below.
if [[ ! -L "/var/lib/${SVC:?}-wake" && -f "/var/lib/${SVC:?}-wake/wakealarm.set" && ! -L "/var/lib/${SVC:?}-wake/wakealarm.set" && ! -L /sys/class/rtc/rtc0/wakealarm && -r /sys/class/rtc/rtc0/wakealarm && -w /sys/class/rtc/rtc0/wakealarm ]]; then
    if wake_mark_raw="$(timeout -k 5 5 head -c 32 "/var/lib/${SVC:?}-wake/wakealarm.set" 2>/dev/null)" &&
        wake_live_raw="$(timeout -k 5 5 head -c 32 /sys/class/rtc/rtc0/wakealarm 2>/dev/null)"; then
        wake_mark="$(printf '%s' "$wake_mark_raw" | tr -d '[:space:]')"
        wake_live="$(printf '%s' "$wake_live_raw" | tr -d '[:space:]')"
        if [[ -n "$wake_mark" && "$wake_mark" =~ ^[0-9]+$ && "$wake_live" == "$wake_mark" ]]; then
            echo 0 >/sys/class/rtc/rtc0/wakealarm 2>/dev/null || true
        fi
    fi
fi
rm -rf "/var/lib/${SVC:?}-wake"

rm -f /usr/local/libexec/dell-battery-balance-grant \
    /usr/local/libexec/dell-battery-balance-wake \
    /usr/local/libexec/dell-battery-balance-cycles \
    /usr/local/libexec/dbb-control \
    /usr/local/libexec/dbb-configure
rm -f /usr/local/bin/dell-battery-balance
rm -rf "/usr/local/lib/${SVC:?}"
rm -rf "/usr/local/share/doc/${SVC:?}"

udevadm control --reload
systemctl daemon-reload

if [[ $purge -eq 1 ]]; then
    rm -rf "/etc/${SVC:?}" "/var/lib/${SVC:?}"
    rm -f "/etc/${SVC:?}-admin.toml"
    if getent passwd "$SVC" >/dev/null; then
        userdel "$SVC" 2>/dev/null || true
    fi
    if getent group "$SVC" >/dev/null; then
        groupdel "$SVC" 2>/dev/null || true
    fi
    echo "Purged /etc/$SVC, /etc/$SVC-admin.toml, /var/lib/$SVC, and service user/group $SVC."
else
    echo "Left /etc/$SVC, /etc/$SVC-admin.toml (if present), /var/lib/$SVC, and service user/group $SVC in place. Re-run with --purge to remove them."
fi

echo "Note: firmware charge thresholds already written to the battery controller"
echo "persist across uninstall and reboots. Reset them in BIOS Setup or via"
echo "dell-wmi-sysman if you want factory charging behavior."
echo "Uninstalled."
