#!/usr/bin/env bash
# PiBuddyCam Klipper/Moonraker Plugin Installer (Crowsnest-style)
#
# Interactive install (recommended):
#   sudo ./install.sh
#
# Re-run setup wizard on an existing install:
#   sudo ./install.sh --reconfigure
#
# Non-interactive install:
#   sudo ./install.sh --unattended [--mode crowsnest|rpicam|v4l2|rtsp|mjpeg] \
#       [--device /dev/video0] [--stream-url URL] [--snapshot-url URL] \
#       [--port 8082] [--resolution 1920x1080] [--rotation 0] \
#       [--camera-name "Klipper Camera"] [--token TOKEN] \
#       [--user USER] [--printer-data PATH] [--venv PATH] \
#       [--add-moonraker] [--add-webcam] [--install-macros] [--skip-apt]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="pibuddycam"

# Defaults / CLI overrides
TARGET_USER="${SUDO_USER:-$(id -un)}"
PRINTER_DATA=""
VENV_DIR=""
SKIP_APT=0
UNATTENDED="${PIBUDDYCAM_UNATTENDED:-0}"
RECONFIGURE=0
ADD_MOONRAKER=""
ADD_WEBCAM=""
INSTALL_MACROS=""

CFG_MODE=""
CFG_DEVICE=""
CFG_STREAM_URL=""
CFG_SNAPSHOT_URL=""
CFG_PORT=""
CFG_RESOLUTION="1920x1080"
CFG_ROTATION="0"
CFG_CAMERA_NAME="Klipper Camera"
CFG_TOKEN=""
CFG_TIMELAPSE="false"

# ANSI colors when running in an interactive terminal
if [[ -t 1 ]]; then
    C_BOLD=$'\033[1m'
    C_CYAN=$'\033[36m'
    C_GREEN=$'\033[32m'
    C_YELLOW=$'\033[33m'
    C_RED=$'\033[31m'
    C_DIM=$'\033[2m'
    C_RESET=$'\033[0m'
else
    C_BOLD=""; C_CYAN=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_DIM=""; C_RESET=""
fi

info()    { printf '%s[info]%s %s\n' "${C_CYAN}" "${C_RESET}" "$*"; }
ok()      { printf '%s[ok]%s   %s\n' "${C_GREEN}" "${C_RESET}" "$*"; }
warn()    { printf '%s[warn]%s %s\n' "${C_YELLOW}" "${C_RESET}" "$*"; }
err()     { printf '%s[err]%s  %s\n' "${C_RED}" "${C_RESET}" "$*" >&2; }
step()    { printf '\n%s==> %s%s\n' "${C_BOLD}" "$*" "${C_RESET}"; }

usage() {
    sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) TARGET_USER="$2"; shift 2 ;;
        --printer-data) PRINTER_DATA="$2"; shift 2 ;;
        --venv) VENV_DIR="$2"; shift 2 ;;
        --mode) CFG_MODE="$2"; shift 2 ;;
        --device) CFG_DEVICE="$2"; shift 2 ;;
        --stream-url) CFG_STREAM_URL="$2"; shift 2 ;;
        --snapshot-url) CFG_SNAPSHOT_URL="$2"; shift 2 ;;
        --port) CFG_PORT="$2"; shift 2 ;;
        --resolution) CFG_RESOLUTION="$2"; shift 2 ;;
        --rotation) CFG_ROTATION="$2"; shift 2 ;;
        --camera-name) CFG_CAMERA_NAME="$2"; shift 2 ;;
        --token) CFG_TOKEN="$2"; shift 2 ;;
        --enable-timelapse) CFG_TIMELAPSE="true"; shift ;;
        --add-moonraker) ADD_MOONRAKER="1"; shift ;;
        --add-webcam) ADD_WEBCAM="1"; shift ;;
        --install-macros) INSTALL_MACROS="1"; shift ;;
        --skip-apt) SKIP_APT=1; shift ;;
        --reconfigure) RECONFIGURE=1; shift ;;
        --unattended) UNATTENDED=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) err "Unknown option: $1"; usage; exit 2 ;;
    esac
done

if [[ "${EUID}" -ne 0 ]]; then
    err "Please run with sudo: sudo ./install.sh"
    exit 1
fi

if [[ "${TARGET_USER}" == "root" ]]; then
    warn "Installing for user 'root'. Pass --user <klipper-user> if Klipper runs as a non-root user."
fi

USER_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6 || true)"
if [[ -z "${USER_HOME}" ]]; then
    USER_HOME="$(eval echo "~${TARGET_USER}")"
fi

PRINTER_DATA="${PRINTER_DATA:-${USER_HOME}/printer_data}"
VENV_DIR="${VENV_DIR:-${USER_HOME}/pibuddycam-env}"
CONFIG_DIR="${PRINTER_DATA}/config"
LOG_DIR="${PRINTER_DATA}/logs"
DB_DIR="${PRINTER_DATA}/database/pibuddycam"
TIMELAPSE_DIR="${PRINTER_DATA}/timelapse/pibuddycam"
CONFIG_PATH="${CONFIG_DIR}/pibuddycam.conf"
MACROS_PATH="${CONFIG_DIR}/pibuddycam_macros.cfg"
ASVC_PATH="${PRINTER_DATA}/moonraker.asvc"
MOONRAKER_CONF="${CONFIG_DIR}/moonraker.conf"
SERVICE_DEST="/etc/systemd/system/${SERVICE_NAME}.service"

run_as_user() {
    if [[ "$(id -un)" == "${TARGET_USER}" ]]; then
        "$@"
    else
        sudo -u "${TARGET_USER}" -H "$@"
    fi
}

prompt_val() {
    local prompt="$1"
    local default="$2"
    if [[ "${UNATTENDED}" == "1" ]]; then
        printf '%s' "${default}"
        return
    fi
    local reply=""
    if [[ -n "${default}" ]]; then
        read -r -p "${prompt} [${default}]: " reply || true
    else
        read -r -p "${prompt}: " reply || true
    fi
    printf '%s' "${reply:-${default}}"
}

prompt_yn() {
    local prompt="$1"
    local default="$2"
    if [[ "${UNATTENDED}" == "1" ]]; then
        [[ "${default}" == "y" ]]
        return
    fi
    local hint="[y/N]"
    [[ "${default}" == "y" ]] && hint="[Y/n]"
    local reply=""
    read -r -p "${prompt} ${hint}: " reply || true
    reply="${reply:-${default}}"
    [[ "${reply}" =~ ^[Yy]$ ]]
}

detect_crowsnest() {
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet crowsnest.service 2>/dev/null; then
        return 0
    fi
    if [[ -f "${CONFIG_DIR}/crowsnest.conf" ]]; then
        return 0
    fi
    return 1
}

detect_csi_camera() {
    local tool=""
    for candidate in rpicam-hello libcamera-hello; do
        if command -v "${candidate}" >/dev/null 2>&1; then
            tool="${candidate}"
            break
        fi
    done
    if [[ -n "${tool}" ]]; then
        if "${tool}" --list-cameras 2>/dev/null | grep -qE '^[0-9]+ :'; then
            return 0
        fi
    fi
    return 1
}

list_v4l2_devices() {
    local found=()
    if [[ -d /dev/v4l/by-id ]]; then
        while IFS= read -r dev; do
            [[ -n "${dev}" ]] && found+=("${dev}")
        done < <(find /dev/v4l/by-id -maxdepth 1 -type l -name '*-video-index0' 2>/dev/null | sort)
    fi
    if [[ "${#found[@]}" -eq 0 ]]; then
        for dev in /dev/video0 /dev/video1 /dev/video2; do
            [[ -e "${dev}" ]] && found+=("${dev}")
        done
    fi
    printf '%s\n' "${found[@]}"
}

print_prusa_token_guide() {
    printf '\n%s=== How to get your Prusa Connect camera token ===%s\n' "${C_BOLD}${C_CYAN}" "${C_RESET}"
    cat <<'GUIDE'
  1. Open https://connect.prusa3d.com in your browser and sign in.
  2. Click your printer in the Printers list.
  3. Open the "Camera" tab.
  4. Click "+ Add new camera" -> "Add new other camera" (or "Token").
  5. Copy the generated 20-character Token and paste it below.

  Notes:
  - Newly created tokens expire after ~15 minutes if the camera hasn't
    connected yet. You can paste it now or leave this blank and add it later
    in ~/printer_data/config/pibuddycam.conf (then restart pibuddycam).
  - Leave empty to skip Prusa Connect and run in local-only mode (Mainsail,
    Fluidd, RTSP, ONVIF, MQTT, and Klipper timelapses work without a token).
GUIDE
    echo ""
}

detect_lan_ip() {
    local ip=""
    if command -v hostname >/dev/null 2>&1; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    fi
    printf '%s' "${ip:-<printer-ip>}"
}

printf '%s' "${C_BOLD}${C_CYAN}"
cat <<'BANNER'
 ____  _ ____            _     _        ____
|  _ \(_) __ ) _   _  __| | __| |_   _ / ___|__ _ _ __ ___
| |_) | |  _ \| | | |/ _` |/ _` | | | | |   / _` | '_ ` _ \
|  __/| | |_) | |_| | (_| | (_| | |_| | |__| (_| | | | | | |
|_|   |_|____/ \__,_|\__,_|\__,_|\__, |\____\__,_|_| |_| |_|
                                 |___/   Klipper Plugin
BANNER
printf '%s\n' "${C_RESET}"
info "Repository   : ${REPO_DIR}"
info "Klipper user : ${TARGET_USER}"
info "printer_data : ${PRINTER_DATA}"
info "Virtualenv   : ${VENV_DIR}"

# --------------------------------------------------------------------------- #
# Interactive hardware detection & configuration wizard
# --------------------------------------------------------------------------- #
CROWSNEST_FOUND=0
if detect_crowsnest; then
    CROWSNEST_FOUND=1
    info "Detected existing Crowsnest installation."
fi

CSI_FOUND=0
if detect_csi_camera; then
    CSI_FOUND=1
    info "Detected Raspberry Pi CSI camera."
fi

mapfile -t USB_CAMS < <(list_v4l2_devices || true)
if [[ "${#USB_CAMS[@]}" -gt 0 ]]; then
    info "Detected V4L2/USB video device(s): ${USB_CAMS[*]}"
fi

WRITE_CONFIG=1
if [[ -f "${CONFIG_PATH}" && "${RECONFIGURE}" -eq 0 ]]; then
    info "Existing config found at ${CONFIG_PATH}."
    if [[ "${UNATTENDED}" == "1" ]]; then
        WRITE_CONFIG=0
    elif ! prompt_yn "Overwrite existing pibuddycam.conf with a fresh guided setup?" "n"; then
        WRITE_CONFIG=0
    fi
fi

if [[ "${WRITE_CONFIG}" -eq 1 ]]; then
    step "Camera & plugin configuration"

    # Choose default mode intelligently
    DEFAULT_MODE="rpicam"
    if [[ -n "${CFG_MODE}" ]]; then
        DEFAULT_MODE="${CFG_MODE}"
    elif [[ "${CROWSNEST_FOUND}" -eq 1 ]]; then
        DEFAULT_MODE="crowsnest"
    elif [[ "${CSI_FOUND}" -eq 1 ]]; then
        DEFAULT_MODE="rpicam"
    elif [[ "${#USB_CAMS[@]}" -gt 0 ]]; then
        DEFAULT_MODE="v4l2"
    fi

    if [[ -z "${CFG_MODE}" && "${UNATTENDED}" != "1" ]]; then
        echo ""
        echo "Select camera source:"
        echo "  1) crowsnest - Use existing Crowsnest stream (recommended if Crowsnest is running)"
        echo "  2) rpicam    - Raspberry Pi CSI camera (PiBuddyCam owns the camera)"
        echo "  3) v4l2      - USB webcam via /dev/video* (PiBuddyCam owns the camera)"
        echo "  4) rtsp      - Ingest an existing RTSP H.264 stream URL"
        echo "  5) mjpeg     - Ingest an existing HTTP MJPEG stream URL"
        local_default_num="2"
        case "${DEFAULT_MODE}" in
            crowsnest) local_default_num="1" ;;
            rpicam)    local_default_num="2" ;;
            v4l2)      local_default_num="3" ;;
            rtsp)      local_default_num="4" ;;
            mjpeg)     local_default_num="5" ;;
        esac
        choice="$(prompt_val "Choice [1-5]" "${local_default_num}")"
        case "${choice}" in
            1|crowsnest) CFG_MODE="crowsnest" ;;
            2|rpicam)    CFG_MODE="rpicam" ;;
            3|v4l2)      CFG_MODE="v4l2" ;;
            4|rtsp)      CFG_MODE="rtsp" ;;
            5|mjpeg)     CFG_MODE="mjpeg" ;;
            *)           CFG_MODE="${DEFAULT_MODE}" ;;
        esac
    else
        CFG_MODE="${CFG_MODE:-${DEFAULT_MODE}}"
    fi

    case "${CFG_MODE}" in
        v4l2)
            default_dev="${USB_CAMS[0]:-/dev/video0}"
            if [[ -z "${CFG_DEVICE}" && "${#USB_CAMS[@]}" -gt 1 && "${UNATTENDED}" != "1" ]]; then
                echo "Detected USB cameras:"
                for i in "${!USB_CAMS[@]}"; do
                    printf '  %d) %s\n' "$((i + 1))" "${USB_CAMS[$i]}"
                done
                dev_pick="$(prompt_val "Select camera [1-${#USB_CAMS[@]}] or enter path" "1")"
                if [[ "${dev_pick}" =~ ^[0-9]+$ ]] && (( dev_pick >= 1 && dev_pick <= ${#USB_CAMS[@]} )); then
                    CFG_DEVICE="${USB_CAMS[$((dev_pick - 1))]}"
                else
                    CFG_DEVICE="${dev_pick}"
                fi
            else
                CFG_DEVICE="${CFG_DEVICE:-$(prompt_val "V4L2 device path" "${default_dev}")}"
            fi
            ;;
        crowsnest)
            CFG_STREAM_URL="${CFG_STREAM_URL:-$(prompt_val "Crowsnest stream URL" "http://127.0.0.1:8080/?action=stream")}"
            CFG_SNAPSHOT_URL="${CFG_SNAPSHOT_URL:-$(prompt_val "Crowsnest snapshot URL" "http://127.0.0.1:8080/?action=snapshot")}"
            ;;
        rtsp)
            CFG_STREAM_URL="${CFG_STREAM_URL:-$(prompt_val "RTSP stream URL" "rtsp://127.0.0.1:8554/stream")}"
            ;;
        mjpeg)
            CFG_STREAM_URL="${CFG_STREAM_URL:-$(prompt_val "MJPEG stream URL" "http://127.0.0.1:8080/?action=stream")}"
            CFG_SNAPSHOT_URL="${CFG_SNAPSHOT_URL:-$(prompt_val "Snapshot URL (optional)" "")}"
            ;;
    esac

    default_port="8080"
    if [[ "${CROWSNEST_FOUND}" -eq 1 || "${CFG_MODE}" == "crowsnest" ]]; then
        default_port="8082"
    fi
    CFG_PORT="${CFG_PORT:-$(prompt_val "HTTP/MJPEG/ONVIF port" "${default_port}")}"
    CFG_RESOLUTION="$(prompt_val "Resolution (640x480, 1280x720, 1920x1080)" "${CFG_RESOLUTION}")"
    CFG_ROTATION="$(prompt_val "Clockwise rotation (0, 90, 180, 270)" "${CFG_ROTATION}")"
    CFG_CAMERA_NAME="$(prompt_val "Camera display name" "${CFG_CAMERA_NAME}")"
    if [[ -z "${CFG_TOKEN}" && "${UNATTENDED}" != "1" ]]; then
        while true; do
            token_input="$(prompt_val "Prusa Connect camera token (Enter to skip, or type 'idk' for help)" "")"
            token_lower="$(printf '%s' "${token_input}" | tr '[:upper:]' '[:lower:]')"
            case "${token_lower}" in
                idk|help|\?)
                    print_prusa_token_guide
                    ;;
                *)
                    CFG_TOKEN="${token_input}"
                    break
                    ;;
            esac
        done
    fi
    if [[ "${CFG_TIMELAPSE}" != "true" ]] && prompt_yn "Enable Moonraker-driven per-print timelapses?" "n"; then
        CFG_TIMELAPSE="true"
    fi
fi

# --------------------------------------------------------------------------- #
# 1. System packages
# --------------------------------------------------------------------------- #
step "[1/6] Installing system dependencies"
if [[ "${SKIP_APT}" -eq 0 ]]; then
    if command -v apt-get >/dev/null 2>&1; then
        mapfile -t PKGS < <(python3 - "${REPO_DIR}/klipper/system-dependencies.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    for pkg in json.load(f).get("debian", []):
        print(pkg)
PY
        )
        apt-get update
        apt-get install -y --no-install-recommends "${PKGS[@]}"
        if [[ "${CFG_MODE:-rpicam}" == "rpicam" ]] && apt-cache show rpicam-apps-lite >/dev/null 2>&1; then
            apt-get install -y --no-install-recommends rpicam-apps-lite || true
        fi
        ok "System packages installed."
    else
        warn "apt-get not found; ensure GStreamer, PyGObject (python3-gi), and gst-rtsp-server are installed."
    fi
else
    info "Skipped (--skip-apt)."
fi

# --------------------------------------------------------------------------- #
# 2. Directories & video group
# --------------------------------------------------------------------------- #
step "[2/6] Preparing printer_data directories and permissions"
for grp in video render; do
    if getent group "${grp}" >/dev/null 2>&1; then
        usermod -aG "${grp}" "${TARGET_USER}" || true
    fi
done
run_as_user mkdir -p "${CONFIG_DIR}" "${LOG_DIR}" "${DB_DIR}" "${TIMELAPSE_DIR}"
ok "Directories ready under ${PRINTER_DATA}."

# --------------------------------------------------------------------------- #
# 3. Python virtualenv (--system-site-packages for apt python3-gi)
# --------------------------------------------------------------------------- #
step "[3/6] Setting up Python virtualenv (${VENV_DIR})"
if [[ ! -x "${VENV_DIR}/bin/python3" ]]; then
    run_as_user python3 -m venv --system-site-packages "${VENV_DIR}"
fi
run_as_user "${VENV_DIR}/bin/pip" install --quiet --upgrade pip
run_as_user "${VENV_DIR}/bin/pip" install --quiet -r "${REPO_DIR}/klipper/requirements.txt"
ok "Python dependencies installed."

# --------------------------------------------------------------------------- #
# 4. Write & validate pibuddycam.conf (+ optional Klipper macros)
# --------------------------------------------------------------------------- #
step "[4/6] Writing and validating configuration"
if [[ "${WRITE_CONFIG}" -eq 1 ]]; then
    if [[ -f "${CONFIG_PATH}" ]]; then
        run_as_user cp "${CONFIG_PATH}" "${CONFIG_PATH}.bak"
        info "Backed up previous config to ${CONFIG_PATH}.bak"
    fi
    run_as_user env \
        CFG_PATH="${CONFIG_PATH}" \
        CFG_MODE="${CFG_MODE}" \
        CFG_DEVICE="${CFG_DEVICE:-/dev/video0}" \
        CFG_STREAM_URL="${CFG_STREAM_URL}" \
        CFG_SNAPSHOT_URL="${CFG_SNAPSHOT_URL}" \
        CFG_PORT="${CFG_PORT}" \
        CFG_RESOLUTION="${CFG_RESOLUTION}" \
        CFG_ROTATION="${CFG_ROTATION}" \
        CFG_CAMERA_NAME="${CFG_CAMERA_NAME}" \
        CFG_TOKEN="${CFG_TOKEN}" \
        CFG_TIMELAPSE="${CFG_TIMELAPSE}" \
        python3 - <<'PY'
import os

stream_line = (
    f"stream_url: {os.environ['CFG_STREAM_URL']}"
    if os.environ['CFG_STREAM_URL']
    else "# stream_url: http://127.0.0.1:8080/?action=stream"
)
snap_line = (
    f"snapshot_url: {os.environ['CFG_SNAPSHOT_URL']}"
    if os.environ['CFG_SNAPSHOT_URL']
    else "# snapshot_url: http://127.0.0.1:8080/?action=snapshot"
)
token_line = (
    f"token: {os.environ['CFG_TOKEN']}"
    if os.environ['CFG_TOKEN']
    else "token:"
)

content = f"""#### pibuddycam.conf
#### Generated by PiBuddyCam Klipper Plugin installer.
#### Edit in Mainsail/Fluidd and restart the `pibuddycam` service to apply changes.

[pibuddycam]
log_path: ~/printer_data/logs/pibuddycam.log
log_level: info                      # debug, info, warning, error
delete_log: false
state_dir: ~/printer_data/database/pibuddycam
# interface: wlan0                   # Auto-detected (Wi-Fi or Ethernet) if omitted

[camera]
mode: {os.environ['CFG_MODE']}
device: {os.environ['CFG_DEVICE']}
v4l2_format: auto                    # auto, mjpeg, raw (for mode: v4l2)
{stream_line}
{snap_line}
resolution: {os.environ['CFG_RESOLUTION']}
max_fps: 30
rotation: {os.environ['CFG_ROTATION']}
encoder: auto                        # auto, v4l2h264enc, x264enc
mux_port: 8888
mux_patched_port: 8889

[http]
enabled: true
host: 0.0.0.0
port: {os.environ['CFG_PORT']}
mjpeg_fps: 10
enable_onvif: true

[rtsp]
enabled: true
port: 8554
path: /live
ha_enabled: false
ha_port: 8555
ha_path: /live

[prusa_connect]
{token_line}
# fingerprint:
server: connect.prusa3d.com
camera_name: {os.environ['CFG_CAMERA_NAME']}
snapshot_interval: 10
snapshot_upload_enabled: true
enable_webrtc: true

[timelapse]
enabled: {os.environ['CFG_TIMELAPSE']}
output_dir: ~/printer_data/timelapse/pibuddycam
trigger: moonraker                   # moonraker, gcode, interval
interval: 10
fps: 10
auto_build: true

[moonraker]
enabled: true
url: http://127.0.0.1:7125
# api_key:

[mqtt]
enabled: false
uri: mqtt://127.0.0.1:1883
username:
password:
client_id:
discovery_prefix: homeassistant
topic_prefix: pibuddycam
ca_file:
"""
with open(os.environ['CFG_PATH'], 'w', encoding='utf-8') as handle:
    handle.write(content)
PY
    ok "Wrote ${CONFIG_PATH}"
fi

# Validate config before touching systemd
(cd "${REPO_DIR}" && run_as_user "${VENV_DIR}/bin/python3" -m klipper.daemon -c "${CONFIG_PATH}" --check-config)

DO_MACROS=0
if [[ "${INSTALL_MACROS}" == "1" ]]; then
    DO_MACROS=1
elif [[ -z "${INSTALL_MACROS}" ]] && prompt_yn "Install Klipper timelapse macros (${MACROS_PATH})?" "${CFG_TIMELAPSE/true/y}"; then
    DO_MACROS=1
fi
if [[ "${DO_MACROS}" -eq 1 ]]; then
    if [[ ! -f "${MACROS_PATH}" ]]; then
        run_as_user cp "${REPO_DIR}/klipper/templates/pibuddycam_macros.cfg" "${MACROS_PATH}"
        ok "Installed ${MACROS_PATH} (add '[include pibuddycam_macros.cfg]' to printer.cfg)"
    else
        info "Keeping existing ${MACROS_PATH}"
    fi
fi

# --------------------------------------------------------------------------- #
# 5. Moonraker integration (moonraker.asvc, update_manager, optional webcam)
# --------------------------------------------------------------------------- #
step "[5/6] Integrating with Moonraker"
MOONRAKER_TOUCHED=0
if [[ -f "${ASVC_PATH}" ]]; then
    if ! grep -qxF "${SERVICE_NAME}" "${ASVC_PATH}"; then
        printf '\n%s\n' "${SERVICE_NAME}" >> "${ASVC_PATH}"
        chown "${TARGET_USER}:${TARGET_USER}" "${ASVC_PATH}" || true
        ok "Registered '${SERVICE_NAME}' in ${ASVC_PATH}"
        MOONRAKER_TOUCHED=1
    else
        info "'${SERVICE_NAME}' already in ${ASVC_PATH}"
    fi
else
    printf '%s\n' "${SERVICE_NAME}" > "${ASVC_PATH}"
    chown "${TARGET_USER}:${TARGET_USER}" "${ASVC_PATH}" || true
    ok "Created ${ASVC_PATH} with '${SERVICE_NAME}'"
    MOONRAKER_TOUCHED=1
fi

if [[ -f "${MOONRAKER_CONF}" ]]; then
    if grep -qE '^\[update_manager[[:space:]]+pibuddycam\]' "${MOONRAKER_CONF}"; then
        info "[update_manager pibuddycam] already present in ${MOONRAKER_CONF}"
    elif [[ "${ADD_MOONRAKER}" == "1" ]] || { [[ -z "${ADD_MOONRAKER}" ]] && prompt_yn "Add [update_manager pibuddycam] to ${MOONRAKER_CONF}?" "y"; }; then
        cat >> "${MOONRAKER_CONF}" <<EOF

[update_manager pibuddycam]
type: git_repo
path: ${REPO_DIR}
origin: https://github.com/Thanick50/pibuddycam.git
primary_branch: main
managed_services: ${SERVICE_NAME}
virtualenv: ${VENV_DIR}
requirements: klipper/requirements.txt
system_dependencies: klipper/system-dependencies.json
EOF
        chown "${TARGET_USER}:${TARGET_USER}" "${MOONRAKER_CONF}" || true
        ok "Added [update_manager pibuddycam] to ${MOONRAKER_CONF}"
        MOONRAKER_TOUCHED=1
    fi

    if ! grep -qE '^\[webcam[[:space:]]+pibuddycam\]' "${MOONRAKER_CONF}"; then
        if [[ "${ADD_WEBCAM}" == "1" ]] || { [[ -z "${ADD_WEBCAM}" ]] && prompt_yn "Add [webcam pibuddycam] entry to ${MOONRAKER_CONF} for Mainsail/Fluidd?" "n"; }; then
            HTTP_PORT_VAL="$(python3 - "${CONFIG_PATH}" "${REPO_DIR}" <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
from klipper.config import load_config
print(load_config(sys.argv[1]).http.port)
PY
)"
            cat >> "${MOONRAKER_CONF}" <<EOF

[webcam pibuddycam]
location: printer
service: mjpegstreamer-adaptive
stream_url: http://$(detect_lan_ip):${HTTP_PORT_VAL}/?action=stream
snapshot_url: http://$(detect_lan_ip):${HTTP_PORT_VAL}/?action=snapshot
target_fps: 10
EOF
            chown "${TARGET_USER}:${TARGET_USER}" "${MOONRAKER_CONF}" || true
            ok "Added [webcam pibuddycam] to ${MOONRAKER_CONF}"
            MOONRAKER_TOUCHED=1
        fi
    fi
else
    warn "${MOONRAKER_CONF} not found; skipping Moonraker update_manager snippet."
fi

# --------------------------------------------------------------------------- #
# 6. Install & start systemd service
# --------------------------------------------------------------------------- #
step "[6/6] Installing and starting ${SERVICE_NAME}.service"
python3 - "${REPO_DIR}/klipper/templates/pibuddycam.service" "${SERVICE_DEST}" \
    "${TARGET_USER}" "${REPO_DIR}" "${VENV_DIR}" "${CONFIG_PATH}" <<'PY'
import sys
src, dst, user, repo, venv, cfg = sys.argv[1:7]
with open(src, encoding='utf-8') as f:
    text = f.read()
text = (
    text.replace('%USER%', user)
        .replace('%REPO_DIR%', repo)
        .replace('%VENV_DIR%', venv)
        .replace('%CONFIG_PATH%', cfg)
)
with open(dst, 'w', encoding='utf-8') as f:
    f.write(text)
PY

if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload
    systemctl enable "${SERVICE_NAME}.service" >/dev/null
    systemctl restart "${SERVICE_NAME}.service"
    if [[ "${MOONRAKER_TOUCHED}" -eq 1 ]] && systemctl is-active --quiet moonraker.service 2>/dev/null; then
        systemctl restart moonraker.service || true
    fi
    sleep 1
    if systemctl is-active --quiet "${SERVICE_NAME}.service"; then
        ok "${SERVICE_NAME}.service is active and running!"
    else
        warn "${SERVICE_NAME}.service is not active yet — check: journalctl -u ${SERVICE_NAME} -n 50"
    fi
fi

LAN_IP="$(detect_lan_ip)"
ACTIVE_PORT="$(python3 - "${CONFIG_PATH}" "${REPO_DIR}" <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
from klipper.config import load_config
print(load_config(sys.argv[1]).http.port)
PY
)"

printf '\n%s=== Installation Complete ===%s\n' "${C_BOLD}${C_GREEN}" "${C_RESET}"
echo "  Config file : ${CONFIG_PATH} (editable in Mainsail/Fluidd)"
echo "  Log file    : ${LOG_DIR}/pibuddycam.log"
echo "  MJPEG URL   : http://${LAN_IP}:${ACTIVE_PORT}/?action=stream"
echo "  Snapshot    : http://${LAN_IP}:${ACTIVE_PORT}/?action=snapshot"
echo "  Status JSON : http://${LAN_IP}:${ACTIVE_PORT}/status"
echo "  RTSP stream : rtsp://${LAN_IP}:8554/live"
echo "  Reconfigure : sudo ${REPO_DIR}/install.sh --reconfigure"
echo "  Uninstall   : sudo ${REPO_DIR}/uninstall.sh"
