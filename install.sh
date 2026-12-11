#!/usr/bin/env bash
# Install this scanner as a station on a Jetson (Orin Nano, IMX219 on CAM0).
#
#   ./install.sh                 full install: packages, Python environment, lab
#                                UI, camera service, scanner service, station check
#   ./install.sh --no-services   Python environment, lab UI and decoder benchmark
#                                only; nothing is installed system-wide or started
#   ./install.sh --lan           also serve the lab UI to the network (default is
#                                this machine only; the API has no password
#                                unless DPM_TOKEN is set in data/service.env)
#   ./install.sh --no-ui         do not build the lab UI (IoTiView does not use it)
#   ./install.sh --replace       take over from a scanner installed in another folder
#   ./install.sh --skip-benchmark
#
# Run as the station's normal user, not root. It asks for the sudo password
# once, for: apt packages, v4l2loopback config, the camera system service, and
# linger. Safe to re-run; an existing data/settings.json is never overwritten.
# It does not change boot files: see docs/JETSON-SETUP.md, "Camera bring-up".
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICES=1 HOST=127.0.0.1 REPLACE=0 BENCHMARK=1 UI=1
for arg in "$@"; do
    case "$arg" in
        --no-services)    SERVICES=0 ;;
        --lan)            HOST=0.0.0.0 ;;
        --no-ui)          UI=0 ;;
        --replace)        REPLACE=1 ;;
        --skip-benchmark) BENCHMARK=0 ;;
        -h|--help)        sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)                echo "Unknown option: $arg (see --help)"; exit 2 ;;
    esac
done

say()  { printf "\n\033[1m== %s\033[0m\n" "$1"; }
ok()   { printf "   \033[32mOK\033[0m   %s\n" "$1"; }
warn() { printf "   \033[33mWARN\033[0m %s\n" "$1"; }
fail() { printf "   \033[31mFAIL\033[0m %s\n" "$1"; exit 1; }
json() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)" 2>/dev/null; }

USER_UNIT="$HOME/.config/systemd/user/dpm-scanner-lab.service"
CAMERA_UNIT=/etc/systemd/system/csi-webcam.service
CAMERA_LIB=/usr/local/lib/dpm-scanner-lab
VENV="$HERE/.venv"
DATA="$HERE/data"
NODE_HOME="$HOME/.local/lib/nodejs"

# ---------------------------------------------------------------- preflight
say "Preflight"
[[ "$EUID" -ne 0 ]] || fail "run as the station user, not root (sudo is requested when needed)"
[[ "$(uname -m)" == "aarch64" ]] || warn "expected a Jetson (aarch64); this is $(uname -m)"
python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' \
    || fail "Python 3.12+ required (JetPack 7 / Ubuntu 24.04); found $(python3 -V 2>&1)"
L4T=$(dpkg-query -W -f='${Version}' nvidia-l4t-core 2>/dev/null || true)
ok "user $USER, $(python3 -V), L4T ${L4T:-unknown} (reference station: 39.2.0, JetPack 7.2)"

if (( SERVICES )) && [[ -f "$USER_UNIT" ]]; then
    existing=$(sed -n 's/^WorkingDirectory=//p' "$USER_UNIT" | sed "s|%h|$HOME|")
    if [[ "$existing" != "$HERE" && "$REPLACE" -eq 0 ]]; then
        fail "a scanner is already installed from $existing. Re-run with --replace to switch this
        machine to $HERE (its scan history and settings stay behind in $existing/data;
        copy that data folder here first to keep them)."
    fi
fi

# ------------------------------------------------------------- apt packages
missing=()
[[ -x "$VENV/bin/python" ]] || python3 -c 'import ensurepip' 2>/dev/null || missing+=(python3-venv)
command -v curl >/dev/null || missing+=(curl)
if (( SERVICES )); then
    modinfo v4l2loopback >/dev/null 2>&1 || missing+=(v4l2loopback-dkms)
    command -v v4l2-ctl >/dev/null || missing+=(v4l-utils)
    command -v gst-inspect-1.0 >/dev/null || missing+=(gstreamer1.0-tools)
    python3 -c "import gi; gi.require_version('Gst','1.0'); from gi.repository import Gst" 2>/dev/null \
        || missing+=(python3-gi gir1.2-gstreamer-1.0)
    dpkg-query -W gstreamer1.0-plugins-good >/dev/null 2>&1 || missing+=(gstreamer1.0-plugins-good)
fi
if (( ${#missing[@]} )); then
    say "System packages: ${missing[*]}"
    sudo apt-get update
    sudo apt-get install -y "${missing[@]}"
    ok "installed"
fi

# ------------------------------------------------------- Python environment
say "Scanner Python environment (own venv; system OpenCV is not touched)"
[[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -r "$HERE/requirements-jetson-lock.txt"
ok "pinned packages installed in $VENV"

mkdir -p "$DATA/tmp"
chmod 700 "$DATA"
if [[ -f "$DATA/settings.json" ]]; then
    ok "kept existing $DATA/settings.json"
else
    # The camera service reads this file for exposure before the scanner first runs.
    install -m 600 "$HERE/config/calibration.example.json" "$DATA/settings.json"
    ok "calibration applied (v4l2 device 10, Data Matrix only, exposure compensation 1.25)"
fi
[[ -f "$DATA/service.env" ]] || { printf 'DPM_TOKEN=\n' > "$DATA/service.env"; chmod 600 "$DATA/service.env"; }

if (( BENCHMARK )); then
    say "Decoder benchmark (synthetic Data Matrix, about a minute)"
    result=$(cd "$HERE" && PYTHONDONTWRITEBYTECODE=1 "$VENV/bin/python" scripts/benchmark-data-matrix.py \
        --output "$DATA/benchmark.json" | sed -n 's/^optimized //p')
    reads=$(json "d['read_frames']" <<<"$result"); frames=$(json "d['frames']" <<<"$result")
    false_reads=$(json "d['false_reads']" <<<"$result")
    [[ -n "$frames" && "$reads" == "$frames" && "$false_reads" == "0" ]] \
        || fail "benchmark read ${reads:-?}/${frames:-?} frames with ${false_reads:-?} false reads (expected all, 0)"
    ok "read $reads/$frames frames, 0 false reads"
fi

# ------------------------------------------------------------------ lab UI
node_ok() { command -v node >/dev/null && node -e 'const [a,b]=process.versions.node.split(".").map(Number);process.exit(a>22||(a===22&&b>=12)?0:1)'; }
if (( UI )); then
    say "Lab UI"
    if [[ -f "$HERE/dist/index.html" && -z "$(find "$HERE/frontend" "$HERE/package.json" "$HERE/pnpm-lock.yaml" -newer "$HERE/dist/index.html" -print -quit)" ]]; then
        ok "dist/ is up to date"
    else
        if ! node_ok; then
            # Ubuntu 24.04 ships Node 18; the build needs 22.12+. Use a private copy.
            newest=$(ls -d "$NODE_HOME"/node-v22.*/bin 2>/dev/null | sort -V | tail -1 || true)
            [[ -n "$newest" ]] && PATH="$newest:$PATH"
        fi
        if ! node_ok; then
            case "$(uname -m)" in aarch64) arch=arm64 ;; x86_64) arch=x64 ;; *) fail "no Node.js build for $(uname -m); use --no-ui" ;; esac
            base=https://nodejs.org/dist/latest-v22.x
            sums=$(curl -fsSL "$base/SHASUMS256.txt") || fail "could not reach nodejs.org; re-run with --no-ui or install Node 22.12+"
            line=$(grep "linux-$arch.tar.xz\$" <<<"$sums")
            archive=${line##* }
            download=$(mktemp -d)
            curl -fsSL -o "$download/$archive" "$base/$archive"
            (cd "$download" && sha256sum -c --status <<<"$line") || fail "Node.js download failed its checksum"
            mkdir -p "$NODE_HOME"
            tar -xJf "$download/$archive" -C "$NODE_HOME"
            rm -rf "$download"
            PATH="$NODE_HOME/${archive%.tar.xz}/bin:$PATH"
            ok "Node $(node -v) installed privately in $NODE_HOME"
        fi
        (cd "$HERE" && COREPACK_ENABLE_DOWNLOAD_PROMPT=0 corepack pnpm install --frozen-lockfile --silent \
            && COREPACK_ENABLE_DOWNLOAD_PROMPT=0 corepack pnpm build >/dev/null) || fail "lab UI build failed (run 'corepack pnpm build' to see why, or use --no-ui)"
        ok "built dist/ with Node $(node -v)"
    fi
else
    warn "lab UI not built (--no-ui); http://127.0.0.1:8095 serves the API only"
fi

if (( ! SERVICES )); then
    say "Done (no services installed)"
    echo "   Re-run without --no-services on the station to install the camera and scanner services."
    exit 0
fi

# ------------------------------------------------------------ camera service
say "Camera service (needs sudo)"
for element in nvarguscamerasrc nvvidconv v4l2sink; do
    gst-inspect-1.0 "$element" >/dev/null 2>&1 \
        || fail "GStreamer element '$element' is missing. nvarguscamerasrc/nvvidconv come from nvidia-l4t-gstreamer (JetPack)."
done
modinfo v4l2loopback >/dev/null 2>&1 \
    || fail "v4l2loopback did not build for kernel $(uname -r). Install nvidia-l4t-kernel-headers, then: sudo dpkg-reconfigure v4l2loopback-dkms"

sudo install -m 644 "$HERE/deploy/v4l2loopback-modprobe.conf" /etc/modprobe.d/v4l2loopback.conf
sudo install -m 644 "$HERE/deploy/v4l2loopback-modules-load.conf" /etc/modules-load.d/v4l2loopback.conf
sudo install -d -m 755 "$CAMERA_LIB"
sudo install -m 644 "$HERE/scripts/jetson-calibration-camera.py" "$HERE/backend/camera_controls.py" "$CAMERA_LIB/"

unit=$(mktemp)
sed "s|@DIR@|$HERE|g" "$HERE/deploy/csi-webcam.service" > "$unit"
if sudo test -f "$CAMERA_UNIT" && ! sudo cmp -s "$unit" "$CAMERA_UNIT"; then
    backup="$CAMERA_UNIT.before-dpm-$(date +%Y%m%dT%H%M%S)"
    sudo cp -p "$CAMERA_UNIT" "$backup"
    warn "existing csi-webcam.service saved as $backup"
fi
sudo systemctl stop csi-webcam.service 2>/dev/null || true
sudo install -m 644 "$unit" "$CAMERA_UNIT"
rm -f "$unit"

# The module only reads its options when it loads; reload if /dev/video10 is absent.
if [[ ! -e /dev/video10 ]]; then
    sudo modprobe -r v4l2loopback 2>/dev/null || true
    sudo modprobe v4l2loopback || fail "could not load v4l2loopback"
fi
[[ -e /dev/video10 ]] || fail "/dev/video10 was not created. Another program holds v4l2loopback with different options; reboot and re-run."

sudo systemctl daemon-reload
sudo systemctl enable csi-webcam.service >/dev/null 2>&1
sudo systemctl restart csi-webcam.service
sudo loginctl enable-linger "$USER"
ok "csi-webcam.service installed and started; linger enabled for $USER"

frames=0
for _ in $(seq 1 40); do
    frames=$(curl -s -m 2 http://127.0.0.1:8096/status | json "d.get('frames_received', 0)" || true)
    [[ "${frames:-0}" -gt 0 ]] && break
    sleep 1
done
if [[ "${frames:-0}" -le 0 ]]; then
    cat <<EOF
   FAIL the camera service is running but the IMX219 delivers no frames.
        This is camera bring-up, not the scanner. Check, in order:
          1. journalctl -u csi-webcam.service -n 30
          2. v4l2-ctl --list-devices      (an imx219 entry must exist besides "IMX219 Camera")
          3. The ribbon cable is in CAM0 and fully latched (power off first).
          4. The boot entry loads the IMX219 overlay: docs/JETSON-SETUP.md, "Camera bring-up".
        Re-run ./install.sh once 'curl http://127.0.0.1:8096/status' shows frames_received > 0.
EOF
    exit 1
fi
ok "camera is delivering frames to /dev/video10"

# ----------------------------------------------------------- scanner service
say "Scanner service"
mkdir -p "$(dirname "$USER_UNIT")"
sed -e "s|@DIR@|$HERE|g" -e "s|@HOST@|$HOST|g" "$HERE/deploy/dpm-scanner-lab-user.service" > "$USER_UNIT"
systemctl --user daemon-reload
systemctl --user enable dpm-scanner-lab.service >/dev/null 2>&1
systemctl --user restart dpm-scanner-lab.service
ok "dpm-scanner-lab.service installed (listening on $HOST:8095, station mode, stall watchdog)"
for _ in $(seq 1 30); do
    curl -s -m 2 -o /dev/null http://127.0.0.1:8095/api/health && break
    sleep 1
done

say "Station check"
"$VENV/bin/python" "$HERE/scripts/check-station.py" || fail "station check failed; fix the lines marked FAIL and run scripts/check-station.py again"

say "Done"
cat <<EOF
   Scanner:          http://127.0.0.1:8095
   Camera controls:  http://127.0.0.1:8096/status
   Re-check anytime: .venv/bin/python scripts/check-station.py

   Left for a person at the station:
     1. Focus the lens by hand with a holder about 6 inches (150 mm) away.
     2. Open IoTiView in this Jetson's Chromium and click Allow when it asks
        to access the local network.
EOF
