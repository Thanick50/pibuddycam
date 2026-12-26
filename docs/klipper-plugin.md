# Klipper / Moonraker Plugin (Crowsnest-style)

Run PiBuddyCam directly on your existing Klipper host (MainsailOS, FluiddPi, KIAUH, Raspberry Pi,
Orange Pi, BTT CB1, or Linux SBC) as a single Moonraker-managed service — just like
[Crowsnest](https://github.com/mainsail-crew/crowsnest) — instead of dedicating a separate
Raspberry Pi appliance.

## What changes in Klipper plugin mode

| Aspect | Standalone PiBuddyCam appliance | Klipper plugin (`klipper/`) |
|---|---|---|
| Deployment | Dedicated Raspberry Pi OS image + read-only root + `/data` partition | Single `pibuddycam.service` on your existing Klipper host |
| Configuration | `/data/pibuddycam/config/device.toml` + setup hotspot | `~/printer_data/config/pibuddycam.conf` (editable in Mainsail/Fluidd!) |
| Logs | Journald / `BOOT/bootlog.txt` | `~/printer_data/logs/pibuddycam.log` (downloadable in Mainsail/Fluidd) |
| Privileges | `pibuddycam` user + root `pibuddycam-priv` sudo helper | Unprivileged Klipper user (`pi`/`mks`/etc.), zero `sudo` needed |
| Ports | Owns `:80` and `:443` | Configurable `:8082` (or `:8080` if replacing Crowsnest) — never collides with nginx |
| Camera sources | Pi CSI camera only | Pi CSI (`rpicam`), USB/V4L2 (`v4l2`), **or existing Crowsnest stream** (`crowsnest`) |
| Reboot trigger | Reboots the whole Raspberry Pi | **Safe**: restarts only the camera pipeline, never aborts a running print |
| Timelapse trigger | Prusa GPIO Hackerboard / interval | **Moonraker print-state automation** + native Klipper G-code macros (`TIMELAPSE_TAKE_FRAME`) |

## Quick install

SSH into your Klipper host and run:

```bash
cd ~
git clone https://github.com/Thanick50/pibuddycam.git
cd pibuddycam
sudo make install
```

The installer:
1. Installs GStreamer and PyGObject dependencies (`klipper/system-dependencies.json`).
2. Creates `~/pibuddycam-env` (with `--system-site-packages` so `gi` works) and installs
   `klipper/requirements.txt`.
3. Drops a default config at `~/printer_data/config/pibuddycam.conf` (preserving any existing file).
4. Registers `pibuddycam` in `~/printer_data/moonraker.asvc` so you can start/stop/restart it from
   Mainsail/Fluidd's Services menu.
5. Optionally adds `[update_manager pibuddycam]` to `~/printer_data/config/moonraker.conf` and
   copies `pibuddycam_macros.cfg` to `~/printer_data/config/`.
6. Installs and starts `pibuddycam.service`.

Non-interactive example:

```bash
sudo ./install.sh --unattended --add-moonraker --install-macros
```

Re-run the setup wizard anytime:

```bash
sudo ./install.sh --reconfigure
```

To remove the service later (keeping your config and timelapses):

```bash
sudo ./uninstall.sh
```

## Two deployment modes

### Option A: Replace Crowsnest (PiBuddyCam owns the camera)

Set `[camera] mode` to `rpicam` (Raspberry Pi CSI camera) or `v4l2` (USB webcam), and optionally set
`[http] port: 8080` if you disabled Crowsnest:

```ini
[camera]
mode: v4l2
device: /dev/v4l/by-id/usb-YOUR_CAMERA_ID-video-index0
resolution: 1280x720
max_fps: 30
rotation: 0

[http]
enabled: true
port: 8080
```

Then in Mainsail/Fluidd (**Settings → Webcams → Add Webcam**):
- **Service:** `MJPEG-Streamer` or `Adaptive MJPEG-Streamer`
- **URL Stream:** `http://<printer-ip>:8080/?action=stream` (or `/webcam/?action=stream` when using port `8080` behind MainsailOS nginx)
- **URL Snapshot:** `http://<printer-ip>:8080/?action=snapshot` (or `/webcam/?action=snapshot`)

### Option B: Run alongside Crowsnest (zero camera contention)

Keep Crowsnest owning your camera on port `8080` and let PiBuddyCam ingest Crowsnest's stream on
port `8082`:

```ini
[camera]
mode: crowsnest
stream_url: http://127.0.0.1:8080/?action=stream
snapshot_url: http://127.0.0.1:8080/?action=snapshot

[http]
enabled: true
port: 8082
```

If Crowsnest uses `camera-streamer` with RTSP enabled, you can even ingest H.264 directly with zero
re-encoding (when `rotation: 0`):

```ini
[camera]
mode: crowsnest
stream_url: rtsp://127.0.0.1:8554/stream
snapshot_url: http://127.0.0.1:8080/?action=snapshot
```

## Enabling Prusa Connect

To obtain a Prusa Connect camera token:
1. Open [connect.prusa3d.com](https://connect.prusa3d.com) and sign in.
2. Select your printer and open the **Camera** tab.
3. Click **+ Add new camera** → **Add new other camera** (or **Token**).
4. Copy the generated 20-character token (note: new tokens expire after ~15 minutes if the camera does not connect first).

Paste the token during `sudo ./install.sh` (type `idk` at the token prompt anytime to display these steps) or open `~/printer_data/config/pibuddycam.conf` in Mainsail/Fluidd, paste it under `[prusa_connect]`, save, and restart `pibuddycam` from the Services menu:

```ini
[prusa_connect]
token: <YOUR_PRUSA_CONNECT_CAMERA_TOKEN>
camera_name: My Klipper Printer
snapshot_interval: 10
enable_webrtc: true
```

Leave `token:` empty to run purely locally (Mainsail/Fluidd MJPEG + RTSP + ONVIF + MQTT + Timelapse).

## Klipper per-layer timelapses

1. Enable `[timelapse]` and `[moonraker]` in `pibuddycam.conf`:
   ```ini
   [timelapse]
   enabled: true
   trigger: moonraker
   fps: 10
   auto_build: true
   ```
2. Include `pibuddycam_macros.cfg` in `printer.cfg`:
   ```ini
   [include pibuddycam_macros.cfg]
   ```
3. Add `TIMELAPSE_TAKE_FRAME` to your slicer's layer-change G-code.

When Klipper starts a print, PiBuddyCam opens a new session via Moonraker's `print_stats` stream;
each layer macro triggers a frame via Moonraker's native remote method (`pibuddycam_take_frame`, no
shell-command plugin needed); when the print finishes, the session closes and automatically builds
an `.avi` video under `~/printer_data/timelapse/pibuddycam/` (also downloadable at
`http://<printer-ip>:8082/timelapse/videos`).

## HTTP API endpoints

| Endpoint | Purpose |
|---|---|
| `GET /?action=snapshot` or `/snapshot.jpg` | Single JPEG snapshot (Mainsail/Fluidd compatible) |
| `GET /?action=stream` or `/stream.mjpg` | Shared on-demand MJPEG stream (zero idle CPU) |
| `GET /status` | JSON health & state (camera, Prusa Connect, RTSP, Moonraker, timelapse) |
| `POST /settings` | Live settings update via `SettingsCoordinator` (e.g. `{"rotation": 180}`) |
| `POST /timelapse/frame` | Capture one timelapse frame immediately |
| `POST /timelapse/session/start` | Open a new timelapse session |
| `POST /timelapse/session/stop` | Close active session (`{"build": true}` optional) |
| `POST /timelapse/build` | Assemble `.avi` from stored frames |
| `GET /timelapse/videos` | List assembled `.avi` videos |
| `GET /timelapse/videos/<name>` | Download an `.avi` video |
| `POST /onvif/device_service`, `/onvif/media_service` | Home Assistant ONVIF SOAP facade |

## Config validation & troubleshooting

Validate `pibuddycam.conf` at any time without restarting the service:

```bash
~/pibuddycam-env/bin/python3 -m klipper.daemon -c ~/printer_data/config/pibuddycam.conf --check-config
```

Check live logs:

```bash
tail -f ~/printer_data/logs/pibuddycam.log
# or
journalctl -u pibuddycam -f
```
