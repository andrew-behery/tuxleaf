# Shared runtime helpers for Tuxleaf. Sourced by the launcher and diagnostics.
# Tuxleaf runs as a Flatpak (io.github.andrew_behery.Tuxleaf): Android runs in
# Google's Android emulator (KVM), kept in the Flatpak's own data folder.
# shellcheck shell=bash
# shellcheck disable=SC2034

in_flatpak() { [[ -n ${FLATPAK_ID:-} || -f /.flatpak-info ]]; }

APP_ID=${FLATPAK_ID:-io.github.andrew_behery.Tuxleaf}
KINDLE_PKG=com.amazon.kindle
DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
APP_DIR=$DATA_HOME/tuxleaf
# Flatpak sets XDG_STATE_HOME since 1.15; before that, state goes under the data folder.
STATE_DIR=${XDG_STATE_HOME:-$DATA_HOME/state}/tuxleaf
STATE_FILE=$STATE_DIR/state
# Always use the launcher artwork, even if an earlier setup cached an APK icon.
LAUNCHER_NAME="Tuxleaf"
KINDLE_ICON=/app/share/icons/hicolor/scalable/apps/$APP_ID.svg
# Kindle's window is scrcpy showing a virtual Android screen that follows the window's size. The
# Flatpak bundles scrcpy and adb (KFL_SCRCPY_DIR points elsewhere for tests and development).
SCRCPY_DIR=${KFL_SCRCPY_DIR:-/app/lib/tuxleaf/scrcpy}
ADB_HOME=$APP_DIR/adb # adb's home directory: holds the key Android trusts (.android/adbkey)
WINDOW_ID=$APP_ID     # the window's app ID; matches the desktop entry
# Our own adb server and emulator ports (the sandbox shares the host's loopback), away from
# 5554-5585, where other emulators and adbs look.
export ANDROID_ADB_SERVER_PORT=5041
EMU_CONSOLE_PORT=5594

# Google's Android emulator runs the "Google APIs" Android 15 image: the Google-free images have
# no ARM translation, and Kindle is ARM-only.
EMU_SDK=$APP_DIR/sdk # the emulator and its system image
EMU_AVD_HOME=$APP_DIR/avd
EMU_AVD=Kindle # also the emulator window's title (seen when signing in)
EMU_SERIAL=emulator-$EMU_CONSOLE_PORT
# ...so our adb server looks there too.
export ADB_LOCAL_TRANSPORT_MAX_PORT=$((EMU_CONSOLE_PORT + 1))
# Forward adbd's TCP port (5555) over QEMU's user-mode network: the emulator's default
# virtio-vsock adb link (AdbVsockPipe) can drop mid-session under scrcpy load.
EMU_ADB_TCP_PORT=$((EMU_CONSOLE_PORT + 2))
EMU_ADB_TCP=127.0.0.1:$EMU_ADB_TCP_PORT

say() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
note() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m    Warning: %s\033[0m\n' "$*" >&2; }
die() {
  printf '\n\033[1;31mError: %s\033[0m\n' "$*" >&2
  exit 1
}

# Pure bash with atomic rename so concurrent readers/writers never race or spawn sed/tail.
state_get() {
  [[ -f $STATE_FILE ]] || return 0
  local line val=""
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line != "$1="* ]] || val=${line#*=}
  done <"$STATE_FILE"
  [[ -z $val ]] || printf '%s\n' "$val"
}
state_set() {
  mkdir -p "$STATE_DIR"
  local line tmp=$STATE_DIR/.state.$$
  {
    if [[ -f $STATE_FILE ]]; then
      while IFS= read -r line || [[ -n $line ]]; do
        [[ $line == "$1="* ]] || printf '%s\n' "$line"
      done <"$STATE_FILE"
    fi
    [[ -z $2 ]] || printf '%s=%s\n' "$1" "$2"
  } >"$tmp"
  mv -f "$tmp" "$STATE_FILE"
}

# --- Hardware & VM detection ------------------------------------------------------------------

in_vm() {
  if command -v systemd-detect-virt >/dev/null; then
    systemd-detect-virt -vq 2>/dev/null
  else
    grep -q '^flags[[:space:]]*:.* hypervisor' /proc/cpuinfo 2>/dev/null
  fi
}

# Resolve a DRM sysfs node's real driver name (following virtio-pci -> child virtioN/uevent on
# QEMU virtio-vga) and print "<driver> <virtio_features_file_or_empty>".
_drm_node_info() { # $1 = /sys/class/drm/cardN or renderDN
  local dev=$1/device line drv="" feat="" vsub
  [[ -r $dev/uevent ]] || return 1
  while IFS= read -r line; do
    [[ $line != DRIVER=* ]] || drv=${line#DRIVER=}
  done <"$dev/uevent"
  if [[ $drv == virtio-pci ]]; then
    for vsub in "$dev"/virtio*; do
      [[ -r $vsub/uevent ]] || continue
      while IFS= read -r line; do
        [[ $line != DRIVER=* ]] || drv=${line#DRIVER=}
      done <"$vsub/uevent"
      [[ ! -r $vsub/features ]] || feat=$vsub/features
      break
    done
  elif [[ -r $dev/features ]]; then
    feat=$dev/features
  fi
  [[ -n $drv ]] && printf '%s %s\n' "$drv" "$feat"
}

# All DRM drivers present on render or display nodes (for diagnostics, including 2D VM framebuffers).
gpu_drivers_list() {
  local node drv seen=" " drvs=()
  for node in /sys/class/drm/renderD* /sys/class/drm/card[0-9]*; do
    read -r drv _ <<<"$(_drm_node_info "$node" || true)"
    [[ -n $drv ]] || continue
    if [[ $seen != *" $drv "* ]]; then
      seen+="$drv "
      drvs+=("$drv")
    fi
  done
  echo "${drvs[*]}"
}

_KFL_SCRCPY=""
_KFL_ADB=""
scrcpy_bin() {
  if [[ -x $SCRCPY_DIR/scrcpy ]]; then
    echo "$SCRCPY_DIR/scrcpy"
    return 0
  fi
  [[ -n $_KFL_SCRCPY ]] || _KFL_SCRCPY=$(command -v scrcpy || true)
  [[ -n $_KFL_SCRCPY ]] && echo "$_KFL_SCRCPY"
}
adb_bin() {
  if [[ -x $SCRCPY_DIR/adb ]]; then
    echo "$SCRCPY_DIR/adb"
    return 0
  fi
  [[ -n $_KFL_ADB ]] || _KFL_ADB=$(command -v adb || true)
  [[ -n $_KFL_ADB ]] && echo "$_KFL_ADB"
}
# adb with our key: a server it starts reads $ADB_HOME/.android/adbkey.
# Time-limited: adb waits forever on an Android that is frozen. `9>&-` (here and wherever a
# background process may start) keeps the launcher's window lock out of long-lived processes
# such as the adb server, which would otherwise hold it after the window closes.
kfl_adb() {
  local bin=$SCRCPY_DIR/adb
  if [[ ! -x $bin ]]; then
    [[ -n $_KFL_ADB ]] || _KFL_ADB=$(command -v adb || true)
    bin=$_KFL_ADB
  fi
  [[ -n $bin ]] || return 1
  HOME=$ADB_HOME timeout "${ADB_TIMEOUT:-30}" "$bin" "$@" 9>&-
}

# The desktop's scale factor (e.g. 1.6); nothing if it can't be found. The Flatpak app measures it
# and passes it on (KINDLE_DISPLAY_SCALE, see kfl-flatpak-app.py); otherwise GDK is asked.
display_scale() {
  local s=""
  if [[ ${KINDLE_DISPLAY_SCALE:-} =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "$KINDLE_DISPLAY_SCALE"
    return 0
  fi
  if [[ $(display_mode) != none ]] && command -v python3 >/dev/null; then
    s=$(python3 -c '
import gi
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk
Gtk.init()
d = Gdk.Display.get_default()
if d:
    mons = d.get_monitors()
    if mons.get_n_items() > 0:
        m = mons.get_item(0)
        sc = m.get_scale() if hasattr(m, "get_scale") else m.get_scale_factor()
        if sc and sc > 0:
            print(f"{sc:g}")
' 2>/dev/null || true)
  fi
  [[ -n $s ]] || s=${GDK_SCALE:-}
  [[ $s =~ ^[0-9]+(\.[0-9]+)?$ ]] && echo "$s"
}

# The size, in real pixels, of the screen Amazon's sign-in page opens on: a page recreated midway
# fails (Amazon rejects the device registration), so the sign-in screen can't follow the window
# and must be the window's size from the start. Prefer the live setup tile, then the last
# reader window, then a 900x1100 dp page. Round height up to even pixels.
# Floating desktops (GNOME, KDE, Cinnamon...) leave the setup window as it asked to be, so give no
# hint: there the page is fitted to the smallest screen (KINDLE_SCREEN_PX, real pixels, from the
# Flatpak app), less room for the desktop's bars and the window's title bar, so it's shown 1:1
# rather than shrunk to fit (a 1100 dp page is taller than a 1080p screen).
# $1 = density.
sign_in_size() {
  local d=$1 size="" w h min_w min_h max_w max_h
  size=$(state_get window_px)
  if [[ ${KINDLE_WINDOW_HINT:-} =~ ^([0-9]+)x([0-9]+)$ ]]; then
    size=$(awk -v w="${BASH_REMATCH[1]}" -v h="${BASH_REMATCH[2]}" -v s="$(display_scale || echo 1)" \
      'BEGIN { if (s <= 0) s = 1; printf "%dx%d", int(w * s + 0.5), int(h * s + 0.5) }')
  fi
  min_w=$((360 * d / 160)) min_h=$((480 * d / 160)) # Amazon's page needs about this much room
  if [[ $size =~ ^([0-9]+)x([0-9]+)$ ]] && ((BASH_REMATCH[1] >= min_w && BASH_REMATCH[2] >= min_h)); then
    w=${BASH_REMATCH[1]} h=${BASH_REMATCH[2]}
  else
    w=$((900 * d / 160)) h=$((1100 * d / 160))
    if [[ ${KINDLE_SCREEN_PX:-} =~ ^([0-9]+)x([0-9]+)$ ]]; then
      max_w=$((BASH_REMATCH[1] - 100 * d / 160)) max_h=$((BASH_REMATCH[2] - 120 * d / 160))
      ((w <= max_w)) || w=$max_w
      ((h <= max_h)) || h=$max_h
      ((w >= min_w)) || w=$min_w # a very small screen: still room for the page
      ((h >= min_h)) || h=$min_h
    fi
  fi
  echo "${w}x$(((h + 1) / 2 * 2))"
}

# Give GTK a chance to unmap the setup window before the new window is tiled.
# Continue on timeout if the controller died, and never wait on subsequent opens.
release_setup_tile() {
  [[ ${KFL_TILE_TOKEN:-} =~ ^[a-f0-9]{32}$ ]] || return 0
  local ready="$STATE_DIR/setup-ready-$KFL_TILE_TOKEN" i
  unset KFL_TILE_TOKEN
  : >"$ready" || return 0
  for ((i = 0; i < 50; i++)); do
    [[ -e $ready ]] || return 0
    sleep 0.05
  done
  rm -f "$ready"
}

# Display 0's size in pixels at density $1: 600x800 dp (Android's `large` tablet bucket, strictly
# below `xlarge`). Kindle computes its cover cache sizes once per process from Display 0's
# Application resources: a tiny screen (200x200) puts it in Android's `small` phone bucket
# (100x150 dp grid covers and a crash-looping Pixel Launcher), while `large` gives tablet covers
# (168x252 dp small, 600x600 dp medium, 720x720 dp large) at every display scale without triggering
# `xlarge`'s bigger reader/UI fonts (20sp vs 18sp). 600x800 dp stays `large` even after Android
# subtracts system bar insets in either orientation.
display0_size_for_density() {
  local d=${1:-160}
  [[ $d =~ ^[0-9]+$ && $d -gt 0 ]] || d=160
  echo "$((600 * d / 160))x$((800 * d / 160))"
}

# Kindle's screen density at display scale $1: Android's standard 160 × the scale, so one Android
# dp is one desktop (logical) pixel. Kindle's window is always in the screen's real pixels: the
# Flatpak's scrcpy is built with scrcpy's own fix for that (scrcpy-physical-pixels.patch), so
# Android draws it 1:1, sharp on scaled screens. 160 if the scale is unknown.
density_for_scale() {
  local percent=${KINDLE_UI_SCALE:-100}
  case $percent in
    80 | 90 | 100 | 110 | 125 | 150) ;;
    *) percent=100 ;;
  esac
  if [[ ${1:-} =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    awk -v s="$1" -v p="$percent" 'BEGIN { d = int(160 * s * p / 100 + 0.5); print (d > 0 ? d : 160) }'
  else
    echo "$(((160 * percent + 50) / 100))"
  fi
}

# The desktop's light/dark preference: "dark", "light", or nothing if it can't tell. Asked of the
# XDG desktop portal, which GNOME, KDE, Hyprland, Sway, Cinnamon and others all answer
# (color-scheme: 1 = prefer dark, 2 = prefer light, 0 = no preference, which means light).
PORTAL=(--session --dest org.freedesktop.portal.Desktop --object-path /org/freedesktop/portal/desktop)
desktop_color_scheme() {
  local v=""
  command -v gdbus >/dev/null || return 0
  v=$(timeout 3 gdbus call "${PORTAL[@]}" --method org.freedesktop.portal.Settings.ReadOne \
    org.freedesktop.appearance color-scheme 2>/dev/null ||
    timeout 3 gdbus call "${PORTAL[@]}" --method org.freedesktop.portal.Settings.Read \
      org.freedesktop.appearance color-scheme 2>/dev/null || true)
  case $v in
    *"uint32 1"*) echo dark ;;
    *"uint32 2"* | *"uint32 0"*) echo light ;;
  esac
}

# Kindle follows Android's dark mode; make Android's match the desktop. Android is only asked
# when the desktop's preference differs from what was last set. $1 = adb serial, [$2 = yes|no].
match_color_scheme() {
  local want=${2:-}
  case ${KINDLE_THEME:-} in
    dark) want=yes ;;
    light) want=no ;;
  esac
  if [[ -z $want ]]; then
    case $(desktop_color_scheme) in
      dark) want=yes ;;
      light) want=no ;;
      *) return 0 ;;
    esac
  fi
  [[ $(state_get night_emulator) != "$want" ]] || return 0
  if kfl_adb -s "$1" shell cmd uimode night "$want" >/dev/null 2>&1; then state_set night_emulator "$want"; fi
}

# While Kindle's window is open, follow the desktop switching between light and dark (the portal
# announces it). Runs until killed. $1 = adb serial.
follow_color_scheme() {
  [[ ${KINDLE_THEME:-} != dark && ${KINDLE_THEME:-} != light ]] || return 0
  command -v gdbus >/dev/null || return 0
  local mpid="" fd="" line
  # shellcheck disable=SC2329
  _stop_monitor() {
    [[ -z $mpid ]] || kill "$mpid" 2>/dev/null || true
    [[ -z $fd ]] || exec {fd}<&- 2>/dev/null || true
  }
  trap _stop_monitor EXIT
  trap 'exit 0' INT TERM HUP
  exec {fd}< <(exec gdbus monitor "${PORTAL[@]}" 2>/dev/null)
  mpid=$!
  while IFS= read -r -u "$fd" line; do
    [[ $line == *SettingChanged*org.freedesktop.appearance*color-scheme* ]] || continue
    case $line in
      *"uint32 1"*) match_color_scheme "$1" yes ;;
      *"uint32 2"*) match_color_scheme "$1" no ;;
      *) match_color_scheme "$1" ;;
    esac
  done
}

# Wayland, X11, or none (no desktop session).
display_mode() {
  if [[ -n ${WAYLAND_DISPLAY:-} ]]; then
    echo wayland
  elif [[ -n ${DISPLAY:-} ]]; then
    echo x11
  else
    echo none
  fi
}

# --- The emulator ------------------------------------------------------------------------------

emu_env() {
  local extra=()
  if [[ ${KINDLE_AUDIO:-0} == 1 ]]; then
    [[ ! -f $HOME/.pulse-cookie ]] || extra+=(PULSE_COOKIE="${PULSE_COOKIE:-$HOME/.pulse-cookie}")
    [[ ! -f $HOME/.config/pulse/cookie ]] || extra+=(PULSE_COOKIE="${PULSE_COOKIE:-$HOME/.config/pulse/cookie}")
  fi
  env HOME="$ADB_HOME" ANDROID_SDK_ROOT="$EMU_SDK" ANDROID_HOME="$EMU_SDK" ANDROID_AVD_HOME="$EMU_AVD_HOME" \
    ANDROID_EMULATOR_HOME="$ADB_HOME/.android" "${extra[@]}" "$@"
}
# Keep SDK paths, adb ports and hardware detection shared with setup. One Python
# implementation owns the emulator lifecycle for every entry point.
EMULATOR_PY=$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/emulator.py
_emulator() {
  emu_env STATE_DIR="$STATE_DIR" EMU_AVD="$EMU_AVD" EMU_CONSOLE_PORT="$EMU_CONSOLE_PORT" \
    KFL_ADB="$(adb_bin || true)" python3 -I "$EMULATOR_PY" "$@" 9>&-
}
emu_pid() { _emulator pid; }
emu_windowed() { _emulator windowed; }
android_state() { _emulator state; }
android_sleep() { _emulator pause; }
android_wake() { _emulator wake "$@"; }
android_resume() { _emulator resume; } # prints the state before waking: STOPPED, FROZEN or RUNNING
stop_android() { _emulator stop; }
start_android() { # timeout in seconds; EMU_WINDOW=1 for the separate sign-in window
  local gpu actual
  gpu=$(emu_gpu)
  actual=$(_emulator start "${1:-180}" "$gpu" "$(avd_ram_mb)" "$(avd_cpu_cores)") || return 1
  # Remember only a successful fallback. An AVD lock collision isn't a GPU failure.
  if [[ $gpu == host && $actual == swangle_indirect ]]; then state_set emu_gpu_fallback 1; fi
}

# Transport setup uses the emulator console to forward adb over TCP.
emu_console() { ADB_TIMEOUT=10 kfl_adb -s "$EMU_SERIAL" emu "$@" 2>/dev/null | tr -d '\r'; }

# Guest virtual CPU cores for the emulator AVD, capped at 6 so multi-core hosts boot Android and
# launch ARM-translated Kindle faster without QEMU SMP spinlock overhead on large servers.
avd_cpu_cores() {
  if [[ ${KINDLE_EMULATOR_CORES:-} =~ ^[0-9]+$ && ${KINDLE_EMULATOR_CORES:-0} -ge 1 ]]; then
    echo "$KINDLE_EMULATOR_CORES"
    return 0
  fi
  local n
  n=$(nproc 2>/dev/null || echo 2)
  ((n <= 6)) || n=6
  echo "$n"
}

# Guest RAM size (MB) for the emulator AVD, scaled to host memory so 4 GB VMs don't OOM while
# larger hosts save ~1 GB of RSS compared with Android 15's 2560 MB default.
avd_ram_mb() {
  if [[ ${KINDLE_EMULATOR_RAM:-} =~ ^[0-9]+$ && ${KINDLE_EMULATOR_RAM:-0} -ge 1024 ]]; then
    echo "$KINDLE_EMULATOR_RAM"
    return 0
  fi
  local mem_gb
  mem_gb=$(awk '/^MemTotal:/ { printf "%d", $2 / 1048576 + 0.5 }' /proc/meminfo)
  if ((mem_gb <= 4)); then
    echo 1536
  elif ((mem_gb <= 8)); then
    echo 1792
  else
    echo 1920
  fi
}

# Whether NVIDIA host OpenGL/GLX is available in this environment. Inside Flatpak, NVIDIA only
# works when the matching org.freedesktop.Platform.GL.nvidia-* extension is mounted; otherwise GLX
# silently falls back to CPU llvmpipe (slower than swangle_indirect).
_nvidia_gl_available() {
  if ! in_flatpak; then
    return 0
  fi
  compgen -G "${KFL_GL_DIR:-/usr/lib/x86_64-linux-gnu/GL}/nvidia-*" >/dev/null
}

# GPU: host hardware Vulkan/GLES when a real, accessible 3D render node exists (including NVIDIA
# when the matching Flatpak NVIDIA GL runtime is installed); ANGLE-on-SwiftShader
# (`swangle_indirect`) software rendering on unaccelerated VMs, VirGL-without-Venus VMs, with no X
# display (the host renderer draws through GLX, even with -no-window), on NVIDIA inside Flatpak
# without a matching GL runtime, or after a previous `-gpu host` startup failure.
# KINDLE_EMULATOR_GPU overrides.
# Why `swangle_indirect` instead of legacy `swiftshader_indirect`: legacy `gles_swiftshader/libGLESv2.so`
# executes JIT code on the process `[heap]`, which SELinux-enforcing distros (`selinuxuser_execheap=off`,
# e.g. Fedora/RHEL/Bazzite) deny with `SIGSEGV`; `swangle_indirect` uses modern Vulkan SwiftShader
# (Subzero) via `memfd`/`mmap` (no `execheap`) and works cleanly under SELinux Enforcing.
# Not EGL through host ANGLE (ANDROID_EGL_ON_EGL=1, ANGLE_DEFAULT_PLATFORM=vulkan), which would
# avoid X: the emulator then composes Android's screen with desktop-GL ("#version 330 core") shaders
# that host ANGLE's OpenGL ES rejects, and every frame is black (AMD and Intel, emulator 37.3.10).
emu_gpu() {
  if [[ -n ${KINDLE_EMULATOR_GPU:-} ]]; then
    echo "$KINDLE_EMULATOR_GPU"
    return 0
  fi
  if [[ -z ${DISPLAY:-} || $(state_get emu_gpu_fallback) == 1 ]]; then
    echo swangle_indirect
    return 0
  fi
  local node dev drv
  for node in /sys/class/drm/renderD*; do
    dev=/dev/dri/${node##*/}
    [[ -r $dev && -w $dev ]] || continue
    read -r drv _ <<<"$(_drm_node_info "$node" || true)"
    [[ -n $drv ]] || continue
    case $drv in
      nvidia)
        _nvidia_gl_available || continue
        ;;
      nouveau | vmwgfx | bochs | bochs-drm | cirrus | qxl | vboxvideo | simpledrm | vkms | udl | evdi | vgem | hyperv_drm | ast | mgag200 | gm12u320 | gud | repaper | virtio-pci | virtio_gpu) continue ;;
    esac
    echo host
    return 0
  done
  echo swangle_indirect
}

# Switch off Google and AOSP background apps Kindle never uses: saves ~600 MB of guest RSS and
# prevents broadcast wakeups when Android unfreezes. Also suppress "keeps stopping" dialogs so a
# background system crash can never cover Kindle where sign-in looks for Amazon's button. Safe to
# run repeatedly (guarded by state).
ensure_emulator_trimmed() { # $1 = serial
  [[ $(state_get android_trimmed) != 4 ]] || return 0
  # shellcheck disable=SC2016
  kfl_adb -s "$1" shell '
    for pkg in \
      com.google.android.gms com.google.android.gsf com.android.vending \
      com.google.android.googlequicksearchbox com.google.android.apps.wellbeing \
      com.google.android.as com.google.android.as.oss com.google.android.apps.messaging \
      com.google.android.apps.maps com.google.android.apps.photos com.google.android.apps.docs \
      com.google.android.apps.youtube.music com.google.android.gm com.google.android.calendar \
      com.google.android.dialer com.google.android.contacts com.android.chrome \
      com.google.android.apps.restore com.google.android.apps.safetyhub \
      com.google.android.feedback com.google.android.partnersetup \
      com.google.android.tts com.google.android.marvin.talkback \
      com.google.android.settings.intelligence com.google.android.rkpdapp \
      com.android.providers.calendar com.google.android.apps.wallpaper \
      com.google.android.cellbroadcastreceiver com.android.traceur \
      com.google.android.configupdater com.google.android.healthconnect.controller \
      com.google.android.health.connect.backuprestore \
      com.android.printspooler com.android.bips com.google.android.printservice.recommendation \
      com.android.localtransport com.google.android.federatedcompute \
      com.google.android.ondevicepersonalization.services \
      com.google.android.apps.wallpaper.nexus com.google.android.apps.customization.pixel \
      com.google.android.telephony.satellite com.google.android.onetimeinitializer \
      com.google.android.youtube com.google.android.deskclock \
      com.google.android.projection.gearhead com.google.android.tag \
      com.android.camera2 com.android.imsserviceentitlement \
      com.android.DeviceAsWebcam com.android.dreams.basic com.android.emergency; do
      pm disable-user --user 0 "$pkg" >/dev/null 2>&1 || true
    done
    settings put global hide_error_dialogs 1
  ' >/dev/null 2>&1 || return 0
  state_set android_trimmed 4
}

# The emulator's download carries QEMU for every kind of guest CPU. Kindle's virtual device is
# x86_64, so the ARM, 32-bit x86 and RISC-V builds (~170 MB) are never used: remove them.
emu_prune() {
  local f
  for f in "$EMU_SDK"/emulator/qemu/linux-x86_64/qemu-system-{aarch64,armel,i386,riscv64}{,-headless}; do
    [[ ! -e $f ]] || rm -f "$f"
  done
}

# What the emulator actually renders with, from its log ("" until the renderer has started), e.g.
# "AMD Radeon Graphics (radeonsi, renoir, ACO, ...)", or "llvmpipe (...)" on the CPU. $1 = emulator.log
emu_renderer() {
  sed -n 's/.*Graphics Adapter Android Emulator OpenGL ES Translator (\(.*\))$/\1/p' "$1" 2>/dev/null | tail -n1
}

# A single enabled current-book control in Kindle's own navigation bar.
# Never infer it from a title, the first library item or a fixed screen position.
current_book_button() {
  python3 -I -c '
import re, sys, xml.etree.ElementTree as ET
xml = sys.stdin.read()
try:
    root = ET.fromstring(xml[:xml.index("</hierarchy>") + len("</hierarchy>")])
except (ValueError, ET.ParseError):
    sys.exit(1)
pkg = "com.amazon.kindle"
def kindle(node):
    return node.get("package") == pkg and node.get("enabled") == "true"
def target(node):
    return node.get("resource-id") in (pkg + ":id/book_in_bottom_bar", pkg + ":id/book_bar_layout")
# On the tablet layout the cover is an ImageView inside Compose. Neither the
# image nor its parent advertises clickable. Verify the surrounding navigation.
libraries = [n for n in root.iter("node") if kindle(n) and n.get("resource-id") == pkg + ":id/library_root_view"]
if len(libraries) != 1:
    sys.exit(1)
nodes = [n for n in libraries[0].iter("node") if kindle(n)]
buttons = [n for n in nodes if target(n)]
if len(buttons) != 1 or not {"library_tab", "home_tab"} <= {n.get("resource-id") for n in nodes}:
    sys.exit(1)
button = buttons[0]
b = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", button.get("bounds", ""))
if not b:
    sys.exit(1)
x, y, right, bottom = map(int, b.groups())
if x >= right or y >= bottom:
    sys.exit(1)
print((x + right) // 2, (y + bottom) // 2)
'
}

# Open the selected destination on Android's hidden main display. scrcpy's standard
# launcher intent then moves that running task to the reader window (as for sign-in).
# Read the UI only for Continue Reading, before anyone can interact with the window.
prepare_destination() { # serial, preference
  local tab=library coords x y attempt
  case $2 in
    home) tab=home ;;
    continue | library) ;;
    *) return 0 ;;
  esac
  ADB_TIMEOUT=8 kfl_adb -s "$1" shell am start -W --display 0 -a android.intent.action.VIEW \
    -n "$KINDLE_PKG/.ThirdPartyUpgradePage" -d "https://read.amazon.com/application/$tab" \
    >/dev/null 2>&1 || return 0
  [[ $2 == continue ]] || return 0
  for attempt in 1 2; do
    if coords=$(ADB_TIMEOUT=4 kfl_adb -s "$1" exec-out uiautomator dump /dev/tty 2>/dev/null |
      current_book_button 2>/dev/null); then
      read -r x y <<<"$coords"
      ADB_TIMEOUT=3 kfl_adb -s "$1" shell input -d 0 tap "$x" "$y" >/dev/null 2>&1 || true
      return 0
    fi
  done
  return 0 # no current book, dialog, or unknown Kindle version: stay in Library
}
# Bring up eth0 (QEMU's slirp NIC, 10.0.2.15) when Android's simulated cellular stack didn't:
# on a fresh AVD's first boot, CarrierConfigLoader can race with System unlocked and leave
# defaultDataSubId=-1 and eth0 DOWN for the whole boot, blocking the forwarded TCP adb link
# (127.0.0.1:5596) and forcing a fallback to the emulator's virtio-vsock adb link, which drops
# under scrcpy load. Uses a dedicated policy-routing table (200) scoped only to replies from
# 10.0.2.15 to QEMU's slirp gateway (10.0.2.2), leaving wlan0 and netd's tables untouched.
# Preserves adbd's current uid (root vs shell).
_ensure_emu_eth0() {
  local was_root=0 wait_dl uid=""
  if [[ $(ADB_TIMEOUT=5 kfl_adb -s "$EMU_SERIAL" shell id -u 2>/dev/null | tr -d '\r') == 0 ]]; then
    was_root=1
  else
    [[ $(ADB_TIMEOUT=5 kfl_adb -s "$EMU_SERIAL" shell getprop ro.debuggable 2>/dev/null | tr -d '\r') == 1 ]] || return 1
    kfl_adb -s "$EMU_SERIAL" root >/dev/null 2>&1 || return 1
    sleep "${EMU_ROOT_SETTLE:-0.5}"
    wait_dl=$((SECONDS + 8))
    until [[ $(ADB_TIMEOUT=5 kfl_adb -s "$EMU_SERIAL" shell id -u 2>/dev/null | tr -d '\r') == 0 ]]; do
      ((SECONDS < wait_dl)) || return 1
      sleep 0.2
    done
  fi
  ADB_TIMEOUT=10 kfl_adb -s "$EMU_SERIAL" shell '
    ip link set eth0 up
    ip addr replace 10.0.2.15/24 dev eth0
    ip route replace 10.0.2.2/32 dev eth0 table 200
    ip rule del from 10.0.2.15/32 to 10.0.2.2/32 lookup 200 pref 9500 2>/dev/null || true
    ip rule add from 10.0.2.15/32 to 10.0.2.2/32 lookup 200 pref 9500
  ' >/dev/null 2>&1 || true
  if ((!was_root)); then
    kfl_adb -s "$EMU_SERIAL" unroot >/dev/null 2>&1 || true
    sleep "${EMU_ROOT_SETTLE:-0.5}"
    wait_dl=$((SECONDS + 8))
    until uid=$(ADB_TIMEOUT=5 kfl_adb -s "$EMU_SERIAL" shell id -u 2>/dev/null | tr -d '\r') &&
      [[ $uid =~ ^[1-9][0-9]*$ ]]; do
      ((SECONDS < wait_dl)) || break
      sleep 0.2
    done
  fi
}
# Connect our adb to Android and print its serial. $1 = seconds to keep trying (default 20).
android_connect() {
  local deadline=$((SECONDS + ${1:-20})) st adb
  adb=$(adb_bin) || return 1
  st=$(HOME=$ADB_HOME timeout 5 "$adb" -s "$EMU_ADB_TCP" get-state 2>/dev/null 9>&- || true)
  if [[ $st == device ]]; then
    echo "$EMU_ADB_TCP"
    return 0
  fi
  kfl_adb start-server >/dev/null 2>&1 || return 1
  [[ $st != offline ]] || kfl_adb disconnect "$EMU_ADB_TCP" >/dev/null 2>&1 || true
  until [[ $(ADB_TIMEOUT=5 kfl_adb -s "$EMU_SERIAL" get-state 2>/dev/null) == device ]]; do
    ((SECONDS < deadline)) || return 1
    sleep 0.15
  done
  if emu_console redir list | grep -qE "(^|[[:space:]])tcp:${EMU_ADB_TCP_PORT}[[:space:]]" ||
    [[ $(emu_console redir add "tcp:$EMU_ADB_TCP_PORT:5555") == *OK* ]]; then
    _try_adb_tcp() {
      HOME=$ADB_HOME timeout 3 "$adb" connect "$EMU_ADB_TCP" >/dev/null 2>&1 9>&- || true
      [[ $(HOME=$ADB_HOME timeout 5 "$adb" -s "$EMU_ADB_TCP" get-state 2>/dev/null 9>&- || true) == device ]]
    }
    _eth0_ready() {
      [[ $1 == *"inet "* && ($1 == *",UP,"* || $1 == *"<UP,"* || $1 == *",UP>"*) ]]
    }
    # Right after a boot, Android's simulated cellular stack (which owns eth0) comes up a moment
    # after boot_completed, and until then `adb connect` hangs for its whole timeout. Wait briefly
    # for eth0 to come up; if it didn't (e.g. first-boot CarrierConfigLoader race), bring eth0 up
    # directly so scrcpy always gets the stable TCP link instead of the flaky vsock transport.
    local net_deadline=$((SECONDS + ${EMU_ETH0_WAIT:-8})) eth_out=""
    until eth_out=$(ADB_TIMEOUT=3 kfl_adb -s "$EMU_SERIAL" shell ip -4 addr show eth0 2>/dev/null) &&
      _eth0_ready "$eth_out"; do
      ((SECONDS < net_deadline)) || break
      sleep 0.1
    done
    if _eth0_ready "$eth_out" && _try_adb_tcp; then
      echo "$EMU_ADB_TCP"
      return 0
    fi
    kfl_adb disconnect "$EMU_ADB_TCP" >/dev/null 2>&1 || true
    if _ensure_emu_eth0 && _try_adb_tcp; then
      echo "$EMU_ADB_TCP"
      return 0
    fi
    kfl_adb disconnect "$EMU_ADB_TCP" >/dev/null 2>&1 || true
  fi
  echo "$EMU_SERIAL"
}

# Android 15's emulator starts a background `dhcpclient -i wlan0 --no-gateway` on boot. When
# Wi-Fi reconnects (e.g. on first boot as telephony sets the country code), it can race with
# IpClient's DHCP: IpClient then replaces wlan0's address, the kernel flushes the on-link route
# from wlan0's routing table, and netd's default route fails with ENETUNREACH — leaving Android
# with no IPv4 routes for the rest of the boot. Check for a default IPv4 route (which QEMU's
# virtual network always gives, even when the host itself is offline) and bounce Wi-Fi if it's
# missing. Fast (~30 ms) when healthy.
ensure_android_network() { # $1 = serial, [$2 = seconds to wait before bouncing Wi-Fi, default 6]
  local s=$1 wait_s=${2:-6} deadline
  _kfl_has_route() {
    ADB_TIMEOUT=5 kfl_adb -s "$s" shell ip -4 route show table all 2>/dev/null | grep -q '^default via '
  }
  _kfl_has_route && return 0
  deadline=$((SECONDS + wait_s))
  while ((SECONDS < deadline)); do
    sleep 0.2
    _kfl_has_route && return 0
  done
  for _ in 1 2; do
    # Stopping dhcpclient_wifi (needs root; ignored as shell) keeps it from racing on reconnect.
    ADB_TIMEOUT=10 kfl_adb -s "$s" shell '
      setprop ctl.stop dhcpclient_wifi >/dev/null 2>&1 || true
      cmd wifi set-wifi-enabled disabled >/dev/null 2>&1 || true
    ' >/dev/null 2>&1 || true
    sleep 1
    ADB_TIMEOUT=10 kfl_adb -s "$s" shell '
      cmd wifi set-wifi-enabled enabled >/dev/null 2>&1 || true
    ' >/dev/null 2>&1 || true
    deadline=$((SECONDS + 10))
    while ((SECONDS < deadline)); do
      sleep 0.2
      _kfl_has_route && return 0
    done
  done
  return 1
}

# Whether Android can reach Amazon (DNS + TCP 443). Kindle calls api.amazon.com on startup
# regardless of region.
android_online() { # $1 = serial
  ADB_TIMEOUT=15 kfl_adb -s "$1" shell '
    toybox nc -z -w 5 api.amazon.com 443 >/dev/null 2>&1 ||
      toybox nc -z -w 5 www.amazon.com 443 >/dev/null 2>&1
  ' >/dev/null 2>&1
}

# Whether Kindle has an active Amazon account in its local MAP datastore (requires root).
# 0 = signed in, 1 = signed out, 2 = unknown (e.g. a future Kindle build changed its database).
kindle_signed_in() { # $1 = serial (root)
  local out
  out=$(ADB_TIMEOUT=10 kfl_adb -s "$1" shell "
    [ \"\$(id -u)\" = 0 ] || exit 1
    app=/data/data/$KINDLE_PKG
    [ -d \"\$app\" ] || exit 1
    dir=\$app/databases
    db=\$dir/map_data_storage.db
    if [ -f \"\$db\" ]; then
      sqlite3 \"\$db\" 'SELECT count(*) FROM accounts WHERE account_deleted = 0;' 2>/dev/null
    elif [ ! -d \"\$dir\" ] || [ -z \"\$(ls \"\$dir\"/*.db 2>/dev/null)\" ]; then
      echo 0
    fi
  " 2>/dev/null | tr -d '\r' | tail -n1 || true)
  [[ $out =~ ^[0-9]+$ ]] || return 2
  ((out > 0)) && return 0 || return 1
}

# Raise Kindle's cached cover-size floor in UserSettings.xml (336x504 small, 600x600 medium,
# 720x720 large — matching a stock 320 dpi tablet) and optionally clear cached small/medium covers
# so Kindle re-fetches them sharply. Requires root (`adb root`) with Kindle stopped (`am force-stop`)
# so SharedPreferences doesn't overwrite UserSettings.xml on flush. Safe no-op if a future Kindle
# build changes its XML or database layout.
# Why:
#   - At 1x scale (160 dpi), even `large` small covers (168x252) are softer than fullscreen Library
#     grid cells (~200x300), and Kindle 8.160.1.0's DefaultCoverProvider mutates the shared
#     ImageSizes Dimension in-place by ~0.5-1 px per undownloaded personal document in a session
#     (140+ personal docs ratchet 100x150 all the way down to 16x24 blobs). Starting at 336x504
#     keeps fullscreen crisp and gives >200 px of headroom.
#   - Upgrading installs from earlier versions have already-cached 100x150 (or 16x24) covers that
#     Kindle never invalidates on its own; clearing coverssmall/coversmedium + their rows in
#     covers.db forces a clean re-fetch without touching books, reading progress, or sign-in.
# $1 = serial (root), [$2 = clear_cache (1/0, default 0)]
ensure_kindle_cover_sizes() {
  local s=$1 clear=${2:-0} root=${3:-/data/data}
  ADB_TIMEOUT=15 kfl_adb -s "$s" shell sh -s "$KINDLE_PKG" "$clear" "$root" >/dev/null 2>&1 <<'SH'
pkg=$1
clear=$2
root=$3
if [ "$root" = /data/data ] && [ "$(id -u)" != 0 ]; then
  exit 1
fi
app=$root/$pkg
[ -d "$app" ] || exit 1
prefs=$app/shared_prefs
xml=$prefs/UserSettings.xml
ug=""
ctx=""
if [ "$(id -u)" = 0 ]; then
  ug=$(stat -c '%u:%g' "$app" 2>/dev/null) || exit 1
  ctx=$(ls -Zd "$app" 2>/dev/null | awk '{print $1}')
fi
if [ ! -d "$prefs" ]; then
  mkdir -p "$prefs" || exit 1
  if [ -n "$ug" ]; then
    chown "$ug" "$prefs" || exit 1
    chmod 771 "$prefs" || exit 1
    [ -z "$ctx" ] || chcon "$ctx" "$prefs" 2>/dev/null || true
  fi
fi
if [ -f "$xml" ]; then
  tmp=$xml.kfltmp
  if awk '
    BEGIN {
      req["COVER_IMAGE_WIDTH_SMALL"] = 336
      req["COVER_IMAGE_HEIGHT_SMALL"] = 504
      req["COVER_IMAGE_WIDTH_MEDIUM"] = 600
      req["COVER_IMAGE_HEIGHT_MEDIUM"] = 600
      req["COVER_IMAGE_WIDTH_LARGE"] = 720
      req["COVER_IMAGE_HEIGHT_LARGE"] = 720
      order[1] = "COVER_IMAGE_WIDTH_SMALL"
      order[2] = "COVER_IMAGE_HEIGHT_SMALL"
      order[3] = "COVER_IMAGE_WIDTH_MEDIUM"
      order[4] = "COVER_IMAGE_HEIGHT_MEDIUM"
      order[5] = "COVER_IMAGE_WIDTH_LARGE"
      order[6] = "COVER_IMAGE_HEIGHT_LARGE"
      wrote_end = 0
    }
    /<map[[:space:]]*\/>/ {
      print "<map>"
      for (i = 1; i <= 6; i++) {
        k = order[i]
        printf "    <int name=\"%s\" value=\"%d\" />\n", k, req[k]
      }
      print "</map>"
      wrote_end = 1
      next
    }
    /<\/map>/ {
      for (i = 1; i <= 6; i++) {
        k = order[i]
        if (!seen[k]) {
          printf "    <int name=\"%s\" value=\"%d\" />\n", k, req[k]
        }
      }
      print
      wrote_end = 1
      next
    }
    {
      for (i = 1; i <= 6; i++) {
        k = order[i]
        pat = "name=\"" k "\""
        if (index($0, pat) && index($0, "<int ")) {
          seen[k] = 1
          line = $0
          if (match(line, /value="[0-9]+"/)) {
            cur = substr(line, RSTART + 7, RLENGTH - 8) + 0
            if (cur < req[k]) {
              $0 = substr(line, 1, RSTART - 1) "value=\"" req[k] "\"" substr(line, RSTART + RLENGTH)
            }
          }
          break
        }
      }
      print
    }
    END { if (!wrote_end) exit 2 }
  ' "$xml" >"$tmp" 2>/dev/null && [ -s "$tmp" ]; then
    cat "$tmp" >"$xml"
  fi
  rm -f "$tmp"
else
  cat >"$xml" <<'XML'
<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <int name="COVER_IMAGE_WIDTH_SMALL" value="336" />
    <int name="COVER_IMAGE_HEIGHT_SMALL" value="504" />
    <int name="COVER_IMAGE_WIDTH_MEDIUM" value="600" />
    <int name="COVER_IMAGE_HEIGHT_MEDIUM" value="600" />
    <int name="COVER_IMAGE_WIDTH_LARGE" value="720" />
    <int name="COVER_IMAGE_HEIGHT_LARGE" value="720" />
</map>
XML
  if [ -n "$ug" ]; then
    chown "$ug" "$xml" 2>/dev/null || true
    chmod 660 "$xml" 2>/dev/null || true
    [ -z "$ctx" ] || chcon "$ctx" "$xml" 2>/dev/null || true
  fi
fi
if [ "$clear" = 1 ]; then
  for d in "$app/files/coverssmall" "$app/files/coversmedium"; do
    [ -d "$d" ] && find "$d" -mindepth 1 -maxdepth 1 -type f -delete >/dev/null 2>&1 || true
  done
  db=$app/databases/covers.db
  if [ -f "$db" ]; then
    sqlite3 "$db" "DELETE FROM Covers WHERE COVER_SIZE IN ('small', 'medium');" >/dev/null 2>&1 || true
    if [ -n "$ug" ]; then
      chown "$ug" "$db"* 2>/dev/null || true
      [ -z "$ctx" ] || chcon "$ctx" "$db"* 2>/dev/null || true
    fi
  fi
fi
SH
}
