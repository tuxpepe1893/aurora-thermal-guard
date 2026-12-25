#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
    echo "Error: install.sh must be run as root." >&2
    exit 1
fi

install -D -p -m 0755 "${SCRIPT_DIR}/aurora-thermal-guard" /usr/libexec/aurora/aurora-thermal-guard
install -d /usr/bin
ln -sf ../libexec/aurora/aurora-thermal-guard /usr/bin/aurora-thermal-guard

if [[ ! -f /etc/aurora/thermal-guard.conf ]]; then
    install -D -p -m 0644 "${SCRIPT_DIR}/thermal-guard.conf" /etc/aurora/thermal-guard.conf
else
    echo "Keeping existing /etc/aurora/thermal-guard.conf"
fi

install -D -p -m 0644 "${SCRIPT_DIR}/aurora-thermal-guard.service" /usr/lib/systemd/system/aurora-thermal-guard.service
install -D -p -m 0644 "${SCRIPT_DIR}/90-aurora-thermal-guard.preset" /usr/lib/systemd/system-preset/90-aurora-thermal-guard.preset

if command -v restorecon >/dev/null 2>&1; then
    restorecon -Rv \
        /usr/libexec/aurora/aurora-thermal-guard \
        /usr/bin/aurora-thermal-guard \
        /etc/aurora/thermal-guard.conf \
        /usr/lib/systemd/system/aurora-thermal-guard.service \
        /usr/lib/systemd/system-preset/90-aurora-thermal-guard.preset
fi

systemctl daemon-reload
systemctl enable --now aurora-thermal-guard.service
systemctl status --no-pager aurora-thermal-guard.service || true
