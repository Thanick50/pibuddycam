#!/usr/bin/env bash
# PiBuddyCam Klipper/Moonraker Plugin Uninstaller
# Usage:
#   sudo ./uninstall.sh [--user USER] [--printer-data PATH] [--venv PATH] [--purge-venv] [--purge-config]
set -euo pipefail

TARGET_USER="${SUDO_USER:-$(id -un)}"
PRINTER_DATA=""
VENV_DIR=""
PURGE_VENV=0
PURGE_CONFIG=0
SERVICE_NAME="pibuddycam"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) TARGET_USER="$2"; shift 2 ;;
        --printer-data) PRINTER_DATA="$2"; shift 2 ;;
        --venv) VENV_DIR="$2"; shift 2 ;;
        --purge-venv) PURGE_VENV=1; shift ;;
        --purge-config) PURGE_CONFIG=1; shift ;;
        -h|--help)
            sed -n '2,4p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

if [[ "${EUID}" -ne 0 ]]; then
    echo "Please run with sudo: sudo ./uninstall.sh" >&2
    exit 1
fi

USER_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6 || true)"
if [[ -z "${USER_HOME}" ]]; then
    USER_HOME="$(eval echo "~${TARGET_USER}")"
fi

PRINTER_DATA="${PRINTER_DATA:-${USER_HOME}/printer_data}"
VENV_DIR="${VENV_DIR:-${USER_HOME}/pibuddycam-env}"
CONFIG_PATH="${PRINTER_DATA}/config/pibuddycam.conf"
ASVC_PATH="${PRINTER_DATA}/moonraker.asvc"
SERVICE_DEST="/etc/systemd/system/${SERVICE_NAME}.service"

echo "=== PiBuddyCam Klipper Plugin Uninstaller ==="

if command -v systemctl >/dev/null 2>&1; then
    systemctl stop "${SERVICE_NAME}.service" 2>/dev/null || true
    systemctl disable "${SERVICE_NAME}.service" 2>/dev/null || true
fi

if [[ -f "${SERVICE_DEST}" ]]; then
    rm -f "${SERVICE_DEST}"
    echo "  Removed ${SERVICE_DEST}"
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload
fi

if [[ -f "${ASVC_PATH}" ]] && grep -qxF "${SERVICE_NAME}" "${ASVC_PATH}"; then
    grep -vxF "${SERVICE_NAME}" "${ASVC_PATH}" > "${ASVC_PATH}.tmp" || true
    mv "${ASVC_PATH}.tmp" "${ASVC_PATH}"
    chown "${TARGET_USER}:${TARGET_USER}" "${ASVC_PATH}" || true
    echo "  Removed '${SERVICE_NAME}' from ${ASVC_PATH}"
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet moonraker.service 2>/dev/null; then
        systemctl restart moonraker.service || true
    fi
fi

if [[ "${PURGE_VENV}" -eq 1 && -d "${VENV_DIR}" ]]; then
    rm -rf "${VENV_DIR}"
    echo "  Removed virtualenv ${VENV_DIR}"
fi

if [[ "${PURGE_CONFIG}" -eq 1 && -f "${CONFIG_PATH}" ]]; then
    rm -f "${CONFIG_PATH}"
    echo "  Removed ${CONFIG_PATH}"
fi

echo ""
echo "PiBuddyCam uninstalled."
if [[ "${PURGE_CONFIG}" -eq 0 ]]; then
    echo "Preserved ${CONFIG_PATH} and timelapses (use --purge-config / --purge-venv to remove)."
fi
echo "If you added [update_manager pibuddycam] or [webcam pibuddycam] to moonraker.conf, remove those blocks manually."
