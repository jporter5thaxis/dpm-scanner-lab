# Jetson station setup

A station is a Jetson whose scanner feeds the IoTiView page open in that
Jetson's Chromium. `install.sh` reproduces the working reference station on a
compatible IMX219 machine. It does not flash the board or change boot files.

## Preflight

The reference is a Jetson Orin Nano Super developer kit, JetPack 7.2 (Ubuntu
24.04.4, NVIDIA L4T R39.2.0, kernel 6.8.12-1021-tegra, Python 3.12), with an
IMX219 on CAM0 and a manually focused lens.

Before installing, confirm the camera produces frames. An enumerated sensor is
not proof of readable frames; see [Camera bring-up](#camera-bring-up). Never
touch the CSI ribbon while powered. Keep NVIDIA packages, overlays and kernel
modules matched to the installed release; do not install R36 packages on R39.

## Install

```sh
git clone https://github.com/jporter5thaxis/dpm-scanner-lab.git ~/dpm-scanner-lab
cd ~/dpm-scanner-lab
./install.sh
```

Run it as the station's normal user. It asks for the sudo password once and
needs internet access for apt, PyPI and (for the lab UI) nodejs.org. It is safe
to re-run, and it never overwrites an existing `data/settings.json`.

| Option | Effect |
| --- | --- |
| `--no-services` | Python environment, lab UI and decoder benchmark only. |
| `--lan` | Listen on all interfaces so the lab UI is reachable from other machines. The API has no password unless `DPM_TOKEN` is set in `data/service.env`. |
| `--no-ui` | Skip building the lab UI. IoTiView does not use it. |
| `--replace` | Take over from a scanner installed from another folder. |
| `--skip-benchmark` | Skip the one-minute decoder benchmark. |

What it does, in order:

1. Installs missing apt packages: `python3-venv`, `v4l2loopback-dkms`,
   `v4l-utils`, GStreamer tools and Python bindings.
2. Builds the private venv from `requirements-jetson-lock.txt`. System OpenCV
   is not touched; the scanner uses headless OpenCV inside the venv.
3. Seeds `data/settings.json` from `config/calibration.example.json` on a
   fresh install, and runs `scripts/benchmark-data-matrix.py`.
4. Builds the lab UI. Ubuntu 24.04 ships Node 18 and the build needs 22.12 or
   newer, so a private Node 22 is downloaded to `~/.local/lib/nodejs` when no
   suitable one is found.
5. Installs the v4l2loopback configuration (`/dev/video10`), the camera
   producer in `/usr/local/lib/dpm-scanner-lab/`, and `csi-webcam.service`.
   An existing `csi-webcam.service` is backed up beside it.
6. Installs `dpm-scanner-lab.service` as a user service, listening on
   `127.0.0.1:8095`, and enables linger so it starts at boot without a login.
7. Runs `scripts/check-station.py` and fails if any check fails.

Two steps remain for a person:

1. Focus the lens by hand on a mark at the working distance, about six inches
   in the reference setup. Copying JSON cannot transfer physical focus.
2. Open IoTiView in the Jetson's Chromium and click **Allow** when it asks to
   access the local network.

## What runs on a station

| Part | Runs as | Port |
| --- | --- | --- |
| `csi-webcam.service`: IMX219 sensor 0, mode 2, flip 6, 1920x1080 at 30 fps, to `/dev/video10`, with bounded exposure controls | root system service | 127.0.0.1:8096 |
| `dpm-scanner-lab.service`: decoder, API and lab UI | user service, linger on | 127.0.0.1:8095 |

The producer pipeline is NVMM NV12 -> I420 -> YUY2, then `identity
drop-allocation=true` and `v4l2sink sync=false`. Adapt
`scripts/jetson-calibration-camera.py` for a different sensor, mode or
orientation. Only this producer may open the CSI sensor; the scanner and the
browser read `/dev/video10`.

### Station mode

The unit sets `DPM_STATION=1`. In station mode the scanner:

- starts a fresh installation from the calibration instead of the browser
  camera;
- refuses, and repairs on load, the two saved settings that silently break
  IoTiView: `adapter: browser` (IoTiView shows black) and QR decoding;
- resumes capture after a service restart if the client had it running.

QR decoding is off because the QR reader in zxing-cpp 3.1.1 can loop forever on
some frames. That happened on the reference station on 2026-12-10: the decode
worker spun in `ZXing::QRCode::Reader::read` for six hours while the preview
kept streaming. To permit QR codes anyway, add `DPM_ALLOW_QR=1` to
`data/service.env` and restart the service; the watchdog below then recovers a
stall, at the cost of about 40 seconds without reads.

### Capture lifecycle and recovery

The client owns capture: the scan dialog calls `POST /api/camera/start` when it
opens and `POST /api/camera/stop` when it closes. The scanner does not start
capture at boot.

- **Stalled decoder.** The decode loop sends a systemd watchdog heartbeat. If a
  decoder call never returns, systemd aborts the service after 30 seconds
  (`WatchdogSec=30`) and restarts it. A station then resumes capture by itself.
  Measured on the reference station: decoding again 36 seconds after a forced
  stall. `GET /api/status` keeps answering during a stall.
- **Shared camera reads.** A read of `/dev/video10` fails whenever another
  reader closes the device. The v4l2 adapter retries until capture is stopped,
  and normally recovers in about two seconds.
- **MJPEG preview.** A client's `/api/stream` connection ends when the service
  restarts. The client must reconnect.

The scanner applies Linux Landlock write restrictions and permits only the
camera and GPU character devices its libraries need. Its limits are 1500 MB of
memory and two CPU cores. Do not solve a device permission failure by disabling
the restrictions.

## Checking a station

```sh
.venv/bin/python scripts/check-station.py
```

It reports pass or fail for: camera frames, scanner health and deployed commit,
station mode, source and symbology, status response time, Chromium's
private-network preflight for each IoTiView origin, a short real capture, the
watchdog and linger. The capture test starts capture only if it is stopped and
stops it again; use `--no-capture-test` while an operator is scanning.

| Symptom | Cause | Fix |
| --- | --- | --- |
| IoTiView shows the camera but never decodes | The scanner service is down, or the page fell back to the browser camera. | Run the check. `journalctl --user -u dpm-scanner-lab -n 40`. |
| IoTiView shows a black image | Saved settings have `adapter: browser`. | Cannot happen in station mode. On a lab install, re-apply the calibration. |
| IoTiView cannot reach the scanner | Chromium's local-network prompt was dismissed. | Allow local network access for the IoTiView site in Chromium's site settings. |
| Weak reads, purple or washed-out image | Focus, white balance or strong backlight. | Refocus at the working distance; keep bright doors and windows out of frame. |
| `Watchdog timeout` in the scanner's journal | The decoder stalled and was restarted. | Expected only with `DPM_ALLOW_QR=1`. Otherwise capture a diagnostic frame and report it. |

Re-apply the calibration by hand:

```sh
curl --fail -X POST http://127.0.0.1:8095/api/camera/stop
curl --fail -X PATCH -H 'Content-Type: application/json' \
  --data-binary @config/calibration.example.json http://127.0.0.1:8095/api/settings
```

Stop capture before applying differing capture properties. Format and frame
rate are fixed on the live-controls feed. Native exposure bounds are requested
camera properties, not measured exposure telemetry.

## Camera bring-up

`install.sh` stops with instructions if the camera service runs but no frames
arrive. That is a camera problem, not a scanner problem.

On the reference station the IMX219 produced frames only after adding a boot
entry that loads the single-camera overlay, and making it the default in
`/boot/extlinux/extlinux.conf`:

```
DEFAULT IMX219

LABEL IMX219
	MENU LABEL primary kernel + IMX219 camera (CAM0)
	LINUX /boot/Image
	INITRD /boot/initrd
	APPEND <copy the APPEND line of the existing "primary" entry unchanged>
	FDT /boot/tegra234-p3768-0000+p3767-0005-nv-super.dtb
	OVERLAYS /boot/tegra234-p3767-camera-p3768-imx219-A.dtbo
```

Keep the `primary` entry as a fallback. The `FDT` file must match the board
(`cat /proc/device-tree/model`). After a reboot, `v4l2-ctl --list-devices`
should list an `imx219` device. Never copy another station's `/boot` tree,
kernel modules, IP address or host keys as a shortcut.

## Updating and rollback

```sh
cd ~/dpm-scanner-lab
git pull
./install.sh
```

`data/` holds this station's settings, presets, scan history and logs, and is
never replaced. Before a risky update, copy `data/` and note the commit from
`curl http://127.0.0.1:8095/api/health`. To roll back, check out that commit
and run `./install.sh` again.

For a station first installed from an archive rather than a clone, clone into a
new folder, copy the old `data/` folder into it, and run
`./install.sh --replace`.
