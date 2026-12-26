# PiBuddyCam for Klipper

**A Crowsnest-style Klipper/Moonraker camera plugin that speaks the Prusa Connect Buddy3D camera protocol** — plus Mainsail/Fluidd MJPEG streaming, RTSP, ONVIF, Home Assistant MQTT, and Moonraker-driven per-layer timelapses, all running directly on your existing Klipper host instead of a second Raspberry Pi.

![PiBuddyCam live 30 fps WebRTC stream in Prusa Connect on a Klipper printer](docs/prusa-connect-live.jpg)

Based on [bullitt186/pibuddycam](https://github.com/bullitt186/pibuddycam), stripped of the standalone Pi OS appliance layer (no read-only rootfs, no `/data` partition, no setup Wi-Fi hotspot, no root sudo helper) and rebuilt as a single unprivileged Moonraker-managed service.

## Features

- **Single Moonraker-managed service (`pibuddycam.service`)**: configured via `~/printer_data/config/pibuddycam.conf` right inside Mainsail/Fluidd, with logs in `~/printer_data/logs/pibuddycam.log` and `moonraker.asvc` + `[update_manager pibuddycam]` integration.
- **Flexible camera sources**:
  - `crowsnest` — ingest an existing Crowsnest HTTP MJPEG or RTSP stream (runs alongside Crowsnest with zero camera-lock conflict)
  - `rpicam` — Raspberry Pi CSI camera via `rpicam-vid` / `libcamera` (replaces Crowsnest)
  - `v4l2` — USB / V4L2 webcams with auto hardware (`v4l2h264enc`) or software (`x264enc`) H.264 encoding (replaces Crowsnest)
  - `rtsp` / `mjpeg` — ingest any existing network camera stream
- **Mainsail & Fluidd ready**: built-in Crowsnest-compatible `/?action=snapshot` and shared on-demand `/?action=stream` MJPEG server (zero idle CPU when no browser is open) on a non-conflicting port (`8082` alongside Crowsnest, or `8080` replacing it).
- **Prusa Connect integration** (optional — leave `token:` empty to run purely locally):
  - registers with a standard Prusa Connect camera token and uploads snapshots;
  - follows remote settings (name, quality, snapshot interval, RTSP toggle);
  - answers WebRTC live-view requests;
  - **safe remote reboot**: restarts only the camera pipeline, never reboots your Klipper host mid-print.
- **RTSP, ONVIF & MQTT**: built-in GStreamer RTSP (`rtsp://<host>:8554/live` + optional always-on HA endpoint `:8555/live`), ONVIF SOAP + WS-Discovery, and Home Assistant MQTT discovery.
- **Klipper/Moonraker timelapses**: subscribes to Moonraker `print_stats` to open/close/auto-build per-print `.avi` timelapses, and registers native Klipper remote methods (`TIMELAPSE_TAKE_FRAME`) — no `gcode_shell_command` plugin needed.

## Quick install

SSH into your Klipper host and run:

```bash
git clone https://github.com/Thanick50/pibuddycam.git ~/pibuddycam
cd ~/pibuddycam
sudo ./install.sh
```

(Or `sudo make install`.)

The interactive installer automatically detects:
- whether **Crowsnest** is already running (suggests `mode: crowsnest` on port `8082`),
- connected **Raspberry Pi CSI** cameras (`rpicam-hello`), and
- connected **USB/V4L2** webcams (`/dev/v4l/by-id/*`),

then installs system dependencies, creates `~/pibuddycam-env`, generates and validates `~/printer_data/config/pibuddycam.conf`, registers `pibuddycam` with Moonraker, and starts the service.

### Unattended / scripted install

```bash
# Example: run alongside existing Crowsnest
sudo ./install.sh --unattended --mode crowsnest --port 8082 --add-moonraker

# Example: replace Crowsnest with a USB webcam + Klipper timelapse macros
sudo ./install.sh --unattended --mode v4l2 --device /dev/video0 --port 8080 \
  --resolution 1280x720 --add-moonraker --install-macros
```

### Reconfigure or uninstall

```bash
sudo ./install.sh --reconfigure   # Re-run setup wizard (backs up old config)
sudo ./uninstall.sh               # Remove service & moonraker.asvc entry (keeps config & timelapses)
sudo ./uninstall.sh --purge-venv --purge-config
```

## Configuration (`~/printer_data/config/pibuddycam.conf`)

Open `pibuddycam.conf` in Mainsail/Fluidd's Config editor, make changes, and restart `pibuddycam` from the Services menu.

### Getting a Prusa Connect camera token

1. Open [connect.prusa3d.com](https://connect.prusa3d.com) and sign in.
2. Select your printer, then open the **Camera** tab.
3. Click **+ Add new camera** → **Add new other camera** (or **Token**).
4. Copy the generated 20-character token and paste it into the installer (you can also type `idk` at the installer's token prompt to see these steps) or into `~/printer_data/config/pibuddycam.conf` under `[prusa_connect]`.

> **Tip:** New Prusa Connect tokens expire after ~15 minutes if the camera hasn't connected yet. Leave `token:` empty if you only want local Mainsail/Fluidd/RTSP/ONVIF/MQTT/Timelapse without Prusa Connect.

### Running alongside Crowsnest

```ini
[camera]
mode: crowsnest
stream_url: http://127.0.0.1:8080/?action=stream
snapshot_url: http://127.0.0.1:8080/?action=snapshot

[http]
enabled: true
port: 8082

[prusa_connect]
token: <YOUR_PRUSA_CONNECT_TOKEN>
camera_name: My Klipper Printer
```

### Replacing Crowsnest (USB webcam or Pi CSI)

```ini
[camera]
mode: v4l2                                      # or rpicam for Pi CSI
device: /dev/v4l/by-id/usb-YOUR_CAM-video-index0
resolution: 1280x720
max_fps: 30
rotation: 0

[http]
enabled: true
port: 8080
```

In Mainsail/Fluidd (**Settings → Webcams → Add Webcam**):
- **Service:** `MJPEG-Streamer` or `Adaptive MJPEG-Streamer`
- **URL Stream:** `http://<printer-ip>:8080/?action=stream` (or `/webcam/?action=stream` behind nginx)
- **URL Snapshot:** `http://<printer-ip>:8080/?action=snapshot`

## Klipper per-layer timelapses

1. Enable `[timelapse]` in `pibuddycam.conf`:
   ```ini
   [timelapse]
   enabled: true
   trigger: moonraker
   fps: 10
   auto_build: true
   ```
2. Add `[include pibuddycam_macros.cfg]` to your `printer.cfg` (installed by `./install.sh` or copied from [klipper/templates/pibuddycam_macros.cfg](klipper/templates/pibuddycam_macros.cfg)).
3. Add `TIMELAPSE_TAKE_FRAME` to your slicer's layer-change G-code.

Videos are saved to `~/printer_data/timelapse/pibuddycam/` and downloadable at `http://<printer-ip>:<port>/timelapse/videos`.

## HTTP endpoints

| Endpoint | Description |
|---|---|
| `GET /?action=snapshot` or `/snapshot.jpg` | JPEG snapshot (Mainsail/Fluidd compatible) |
| `GET /?action=stream` or `/stream.mjpg` | Shared on-demand MJPEG stream |
| `GET /status` | JSON status (camera, Prusa Connect, RTSP, Moonraker, timelapse) |
| `POST /settings` | Live settings update (e.g. `{"rotation": 180}`) |
| `POST /timelapse/frame` | Capture a timelapse frame |
| `POST /timelapse/session/start` / `stop` | Open or close a timelapse session |
| `POST /timelapse/build` | Assemble `.avi` from stored frames |
| `GET /timelapse/videos` / `/timelapse/videos/<name>` | List / download assembled `.avi` videos |
| `POST /onvif/device_service`, `/onvif/media_service` | Home Assistant ONVIF SOAP facade |

## Repository layout

- `install.sh` / `uninstall.sh` / `Makefile` — interactive installer, uninstaller, and test targets
- `klipper/` — Klipper daemon, config parser, multi-source pipelines, process supervisor, HTTP/MJPEG server, Moonraker bridge, systemd & macro templates
- `app/` — core PiBuddyCam Prusa Connect protocol, H.264 stream mux, RTSP, WebRTC, ONVIF, MQTT, and timelapse engine
- `docs/klipper-plugin.md` — extended configuration & troubleshooting guide
- `tests/klipper/` — unit test suite (`make test`)

## License

MIT License — see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).
