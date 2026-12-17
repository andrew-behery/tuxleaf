#!/usr/bin/env bash
# Offline unit and CLI tests for Tuxleaf helpers.
# Runs with an isolated HOME/XDG state so it never touches the host user's setup.
set -euo pipefail

ROOT=$(dirname "$(dirname "$(readlink -f "$0")")")
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

export HOME=$TMP/home
export XDG_DATA_HOME=$TMP/data
export XDG_STATE_HOME=$TMP/state
export XDG_CACHE_HOME=$TMP/cache
mkdir -p "$HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"

PASS=0
FAIL=0

assert_eq() {
  local name=$1 want=$2 got=$3
  if [[ $got == "$want" ]]; then
    printf '  ok   %s\n' "$name"
    PASS=$((PASS + 1))
  else
    printf '  FAIL %s\n    want: %q\n    got:  %q\n' "$name" "$want" "$got" >&2
    FAIL=$((FAIL + 1))
  fi
}

assert_contains() {
  local name=$1 needle=$2 hay=$3
  if [[ $hay == *"$needle"* ]]; then
    printf '  ok   %s\n' "$name"
    PASS=$((PASS + 1))
  else
    printf '  FAIL %s (missing %q)\n' "$name" "$needle" >&2
    FAIL=$((FAIL + 1))
  fi
}

assert_not_contains() {
  local name=$1 needle=$2 hay=$3
  if [[ $hay != *"$needle"* ]]; then
    printf '  ok   %s\n' "$name"
    PASS=$((PASS + 1))
  else
    printf '  FAIL %s (unexpectedly contained %q)\n' "$name" "$needle" >&2
    FAIL=$((FAIL + 1))
  fi
}

# --- lib.sh tests ------------------------------------------------------------------------------

printf '==> lib.sh\n'
# shellcheck source=lib.sh
source "$ROOT/lib.sh"

# state_get / state_set
assert_eq "state_get missing file returns empty" "" "$(state_get foo)"
state_set alpha one
state_set beta "two=three four"
assert_eq "state_get reads simple key" "one" "$(state_get alpha)"
assert_eq "state_get preserves = and spaces" "two=three four" "$(state_get beta)"
state_set alpha updated
assert_eq "state_set updates key in place" "updated" "$(state_get alpha)"
assert_eq "state_set preserves sibling keys" "two=three four" "$(state_get beta)"
state_set alpha ""
assert_eq "state_set empty removes key" "" "$(state_get alpha)"
assert_eq "state_set removal preserves sibling keys" "two=three four" "$(state_get beta)"

# display_mode
assert_eq "display_mode wayland" "wayland" "$(env -u DISPLAY WAYLAND_DISPLAY=wayland-1 bash -c "source '$ROOT/lib.sh'; display_mode")"
assert_eq "display_mode x11" "x11" "$(env -u WAYLAND_DISPLAY DISPLAY=:0 bash -c "source '$ROOT/lib.sh'; display_mode")"
assert_eq "display_mode none" "none" "$(env -u WAYLAND_DISPLAY -u DISPLAY bash -c "source '$ROOT/lib.sh'; display_mode")"

# Emulator GPU mode: the host renderer draws through GLX, so no X display means swangle_indirect
# (ANGLE on Vulkan SwiftShader Subzero; avoids SELinux execheap denial from legacy gles_swiftshader).
assert_eq "emu_gpu without an X display is swangle_indirect" "swangle_indirect" \
  "$(env -u DISPLAY -u KINDLE_EMULATOR_GPU WAYLAND_DISPLAY=wayland-1 bash -c "source '$ROOT/lib.sh'; emu_gpu")"
assert_eq "emu_gpu KINDLE_EMULATOR_GPU overrides" "host" \
  "$(env -u DISPLAY KINDLE_EMULATOR_GPU=host bash -c "source '$ROOT/lib.sh'; emu_gpu")"
# _nvidia_gl_available: in Flatpak, requires a mounted nvidia-* GL runtime extension
mkdir -p "$TMP/gl-with-nv/nvidia-620-73-04" "$TMP/gl-no-nv/default"
assert_eq "_nvidia_gl_available true in Flatpak with matching nvidia-* dir" "yes" \
  "$(FLATPAK_ID=io.github.andrew_behery.Tuxleaf KFL_GL_DIR="$TMP/gl-with-nv" bash -c "source '$ROOT/lib.sh'; _nvidia_gl_available && echo yes || echo no")"
assert_eq "_nvidia_gl_available false in Flatpak without nvidia-* dir" "no" \
  "$(FLATPAK_ID=io.github.andrew_behery.Tuxleaf KFL_GL_DIR="$TMP/gl-no-nv" bash -c "source '$ROOT/lib.sh'; _nvidia_gl_available && echo yes || echo no")"
assert_eq "_nvidia_gl_available true outside Flatpak" "yes" \
  "$(env -u FLATPAK_ID KFL_GL_DIR="$TMP/gl-no-nv" bash -c "source '$ROOT/lib.sh'; _nvidia_gl_available && echo yes || echo no")"
emu_log=$TMP/emulator.log
: >"$emu_log"
# Lifecycle tests (including stale locks, GPU retries and transient exec) live in emulator_test.py.
assert_eq "emu_renderer is empty before the renderer starts" "" \
  "$(bash -c "source '$ROOT/lib.sh'; emu_renderer '$emu_log'")"
printf '%s\n' 'INFO         | Graphics Adapter Vendor Google (AMD)' \
  'INFO         | Graphics Adapter Android Emulator OpenGL ES Translator (AMD Radeon Graphics (radeonsi, renoir, ACO, DRM 3.64, 7.2.15-1-omarchy))' >"$emu_log"
assert_eq "emu_renderer reads the renderer in use" \
  "AMD Radeon Graphics (radeonsi, renoir, ACO, DRM 3.64, 7.2.15-1-omarchy)" \
  "$(bash -c "source '$ROOT/lib.sh'; emu_renderer '$emu_log'")"

# Stub commands (the desktop portal for the color scheme, adb and scrcpy)
STUB=$TMP/stubs
mkdir -p "$STUB"
cat >"$STUB/gdbus" <<'EOF'
#!/usr/bin/env bash
if [[ "$*" == *"org.freedesktop.appearance color-scheme"* ]]; then
  printf '%s\n' "${MOCK_PORTAL_OUT:-}"
  exit "${MOCK_PORTAL_RC:-0}"
fi
EOF
cat >"$STUB/adb" <<'EOF'
#!/usr/bin/env bash
if [[ $1 == -s && $3 == get-state ]]; then
  printf '%s\n' "${MOCK_ADB_STATE-device}"
elif [[ $1 == connect ]]; then
  printf 'connected\n'
fi
EOF
cat >"$STUB/scrcpy" <<'EOF'
#!/usr/bin/env bash
printf 'scrcpy 5.0.1\n'
EOF
chmod +x "$STUB"/*

# display_scale: the Flatpak app passes it; otherwise GDK, then GDK_SCALE
assert_eq "display_scale respects KINDLE_DISPLAY_SCALE" "1.75" \
  "$(KINDLE_DISPLAY_SCALE=1.75 bash -c "source '$ROOT/lib.sh'; display_scale")"
assert_eq "display_scale GDK_SCALE fallback" "2" \
  "$(env -u DISPLAY -u WAYLAND_DISPLAY GDK_SCALE=2 bash -c "source '$ROOT/lib.sh'; display_scale")"

# Kindle's density: 160 × scale for a window in real pixels, 160 when the scale is unknown
assert_eq "density_for_scale 1.6" "256" "$(density_for_scale 1.6)"
assert_eq "density_for_scale 1.25" "200" "$(density_for_scale 1.25)"
assert_eq "density_for_scale 2" "320" "$(density_for_scale 2)"
assert_eq "density_for_scale unknown" "160" "$(density_for_scale '')"
assert_eq "density_for_scale junk" "160" "$(density_for_scale 'abc')"
assert_eq "125% sizing respects fractional monitor scale" "320" "$(KINDLE_UI_SCALE=125 density_for_scale 1.6)"
assert_eq "unsupported sizing falls back to automatic" "200" "$(KINDLE_UI_SCALE=0 density_for_scale 1.25)"

# Kindle 8.160 tablet navigation: the current book is a non-clickable ImageView in Compose.
library='<hierarchy><node package="com.amazon.kindle" enabled="true" resource-id="com.amazon.kindle:id/library_root_view">
  <node package="com.amazon.kindle" enabled="true" resource-id="home_tab"/>
  <node package="com.amazon.kindle" enabled="true" resource-id="library_tab"/>'
book='<node package="com.amazon.kindle" resource-id="com.amazon.kindle:id/book_in_bottom_bar" clickable="false" enabled="true" bounds="[18,668][63,740]"/>'
end='</node></hierarchy>UI hierchary dumped to: /dev/tty'
assert_eq "locate the current book using its actual bounds" "40 704" "$(current_book_button <<<"$library$book$end")"
for invalid in "$library$end" "$library$book$book$end" "$library${book/true/false}$end" \
  "$library${book/package=\"com.amazon.kindle\"/package=\"other\"}$end" "$library$book" "<hierarchy>$book</hierarchy>"; do
  assert_eq "skip ambiguous, missing or invalid navigation" "" "$(current_book_button <<<"$invalid" || true)"
done
(
  kfl_adb() {
    echo "$*" >>"$TMP/destination"
    if [[ $* == *uiautomator* ]]; then echo "$library$book$end"; fi
    return 0
  }
  prepare_destination serial unknown
  [[ ! -f $TMP/destination ]]
  prepare_destination serial home
  prepare_destination serial continue
)
assert_contains "Home uses Kindle’s own URI" "application/home" "$(<"$TMP/destination")"
assert_contains "Continue targets display 0" "input -d 0 tap 40 704" "$(<"$TMP/destination")"
assert_eq "only one tap for Continue" 1 "$(grep -c 'input -d' "$TMP/destination")"

# Display 0 size: 600x800 dp scaled by density (Android's `large` tablet bucket, below `xlarge`)
assert_eq "display0_size_for_density 160" "600x800" "$(display0_size_for_density 160)"
assert_eq "display0_size_for_density 200" "750x1000" "$(display0_size_for_density 200)"
assert_eq "display0_size_for_density 256" "960x1280" "$(display0_size_for_density 256)"
assert_eq "display0_size_for_density 320" "1200x1600" "$(display0_size_for_density 320)"
assert_eq "display0_size_for_density fallback" "600x800" "$(display0_size_for_density '')"
assert_eq "display0_size_for_density junk" "600x800" "$(display0_size_for_density 'abc')"

# The sign-in screen's size: Kindle's last window, else the setup window's (in desktop pixels, times
# the scale), else a 900x1100 dp page; never smaller than Amazon's page needs; even height
sis() { bash -c "source '$ROOT/lib.sh'; state_set window_px '$1'; sign_in_size $2" 2>/dev/null; }
assert_eq "sign_in_size uses Kindle's last window" "930x1000" "$(sis 930x1000 256)"
assert_eq "sign_in_size rounds the height up to even" "930x1000" "$(sis 930x999 256)"
assert_eq "sign_in_size uses the setup window's size times the scale" "930x1000" \
  "$(KINDLE_WINDOW_HINT=581x625 KINDLE_DISPLAY_SCALE=1.6 sis '' 256)"
assert_eq "fresh setup tile overrides a tall previous window" "941x508" \
  "$(KINDLE_WINDOW_HINT=941x508 KINDLE_DISPLAY_SCALE=1 sis 940x1030 160)"
assert_eq "sign_in_size ignores a window too small for the page" "900x1100" "$(sis 300x300 160)"
assert_eq "sign_in_size falls back to a 900x1100 dp page" "1440x1760" "$(sis '' 256)"
# Floating desktops (no hint): the page fits the smallest screen, less 100x120 dp for bars and title bar
assert_eq "sign_in_size fits a 1080p screen (GNOME at 100%)" "900x960" "$(KINDLE_SCREEN_PX=1920x1080 sis '' 160)"
assert_eq "sign_in_size fits a 1080p screen at 125%" "1125x930" "$(KINDLE_SCREEN_PX=1920x1080 sis '' 200)"
assert_eq "sign_in_size fits a 1366x768 screen" "900x648" "$(KINDLE_SCREEN_PX=1366x768 sis '' 160)"
assert_eq "sign_in_size leaves a big screen's page alone" "1440x1760" "$(KINDLE_SCREEN_PX=3840x2160 sis '' 256)"
assert_eq "sign_in_size keeps room for the page on a tiny screen" "360x480" "$(KINDLE_SCREEN_PX=400x500 sis '' 160)"
assert_eq "sign_in_size prefers Kindle's last window to the screen" "930x1000" "$(KINDLE_SCREEN_PX=1920x1080 sis 930x1000 256)"
assert_eq "sign_in_size prefers the setup window's size to the screen" "930x1000" \
  "$(KINDLE_SCREEN_PX=1920x1080 KINDLE_WINDOW_HINT=581x625 KINDLE_DISPLAY_SCALE=1.6 sis '' 256)"
state_set window_px ""

# The checked-in server was rebuilt from the patch: it rounds odd flex widths & heights up to even
# (1:1 sharp H.264 / VP8), refreshes KindleInput window state asynchronously, guards Ctrl+F so
# pressing it again inside search refocuses & highlights the search bar instead of opening Android's
# legacy SearchDialog overlay, and cold-starts Kindle onto Library instead of Home
assert_eq "secure-display.patch has the even-size constrainFlex fix" "1" \
  "$(grep -c 'private static Size constrainFlex' "$ROOT/scrcpy-server/secure-display.patch")"
assert_eq "secure-display.patch guards Ctrl+F search() and refocuses search bar" "1" \
  "$(grep -c 'private static void refocusAndSelectSearch' "$ROOT/scrcpy-server/secure-display.patch")"
assert_eq "secure-display.patch cold-starts Kindle onto Library deep link" "1" \
  "$(grep -c 'https://read.amazon.com/application/library' "$ROOT/scrcpy-server/secure-display.patch")"
# desktop_color_scheme
assert_eq "desktop_color_scheme portal dark" "dark" \
  "$(PATH="$STUB:$PATH" MOCK_PORTAL_OUT='(<uint32 1>,)' bash -c "source '$ROOT/lib.sh'; desktop_color_scheme")"
assert_eq "desktop_color_scheme portal light" "light" \
  "$(PATH="$STUB:$PATH" MOCK_PORTAL_OUT='(<uint32 2>,)' bash -c "source '$ROOT/lib.sh'; desktop_color_scheme")"
assert_eq "desktop_color_scheme portal no preference is light" "light" \
  "$(PATH="$STUB:$PATH" MOCK_PORTAL_OUT='(<uint32 0>,)' bash -c "source '$ROOT/lib.sh'; desktop_color_scheme")"
assert_eq "desktop_color_scheme unknown without the portal" "" \
  "$(PATH="$STUB:$PATH" MOCK_PORTAL_RC=1 bash -c "source '$ROOT/lib.sh'; desktop_color_scheme")"

# _drm_node_info on synthetic sysfs nodes (direct driver + virtio-pci -> virtio_gpu child)
mkdir -p "$TMP/sys/card0/device" "$TMP/sys/renderD128/device/virtio0"
printf 'DRIVER=amdgpu\n' >"$TMP/sys/card0/device/uevent"
printf 'DRIVER=virtio-pci\n' >"$TMP/sys/renderD128/device/uevent"
printf 'DRIVER=virtio_gpu\n' >"$TMP/sys/renderD128/device/virtio0/uevent"
printf '10001000\n' >"$TMP/sys/renderD128/device/virtio0/features"
read -r drv feat <<<"$(_drm_node_info "$TMP/sys/card0")"
assert_eq "_drm_node_info direct driver" "amdgpu" "$drv"
assert_eq "_drm_node_info direct features empty" "" "$feat"
read -r drv feat <<<"$(_drm_node_info "$TMP/sys/renderD128")"
assert_eq "_drm_node_info virtio-pci child driver" "virtio_gpu" "$drv"
assert_eq "_drm_node_info virtio-pci child features path" "$TMP/sys/renderD128/device/virtio0/features" "$feat"

# avd_cpu_cores
assert_eq "avd_cpu_cores respects valid override" "5" "$(KINDLE_EMULATOR_CORES=5 avd_cpu_cores)"
cores_default=$(KINDLE_EMULATOR_CORES=0 avd_cpu_cores)
if [[ $cores_default =~ ^[1-6]$ ]]; then
  printf '  ok   avd_cpu_cores caps default to 1-6 (%s)\n' "$cores_default"
  PASS=$((PASS + 1))
else
  printf '  FAIL avd_cpu_cores unexpected value: %s\n' "$cores_default" >&2
  FAIL=$((FAIL + 1))
fi

# avd_ram_mb
assert_eq "avd_ram_mb respects valid override" "2048" "$(KINDLE_EMULATOR_RAM=2048 avd_ram_mb)"
ram_default=$(KINDLE_EMULATOR_RAM=512 avd_ram_mb)
if [[ $ram_default =~ ^(1536|1792|1920)$ ]]; then
  printf '  ok   avd_ram_mb ignores too-small override (%s MB)\n' "$ram_default"
  PASS=$((PASS + 1))
else
  printf '  FAIL avd_ram_mb unexpected value: %s\n' "$ram_default" >&2
  FAIL=$((FAIL + 1))
fi

# ensure_android_network, android_online, kindle_signed_in (stub adb)
NET_STUB=$TMP/net-stub
mkdir -p "$NET_STUB"
cat >"$NET_STUB/adb" <<'EOF'
#!/usr/bin/env bash
shift 2 # -s SERIAL
[[ ${1:-} == shell ]] && shift
cmd="$*"
if [[ $cmd == *"ip -4 route show table all"* ]]; then
  if [[ -n ${MOCK_ROUTE_FLAG:-} && ! -f $MOCK_ROUTE_FLAG ]]; then
    printf 'default dev dummy0 table 1002 proto static scope link\n'
    printf '10.0.2.0/24 dev wlan0 proto kernel scope link src 10.0.2.16\n'
  else
    printf 'default via 10.0.2.2 dev wlan0 table 1016 proto static\n'
  fi
elif [[ $cmd == *"set-wifi-enabled disabled"* ]]; then
  printf 'disabled\n' >>"${MOCK_NET_LOG:-/dev/null}"
elif [[ $cmd == *"set-wifi-enabled enabled"* ]]; then
  printf 'enabled\n' >>"${MOCK_NET_LOG:-/dev/null}"
  [[ -z ${MOCK_ROUTE_FLAG:-} ]] || : >"$MOCK_ROUTE_FLAG"
elif [[ $cmd == *"toybox nc"* ]]; then
  exit "${MOCK_ONLINE_RC:-0}"
elif [[ $cmd == *"map_data_storage.db"* ]]; then
  printf '%s\n' "${MOCK_SIGNED_OUT-}"
fi
EOF
chmod +x "$NET_STUB/adb"
assert_eq "ensure_android_network passes immediately with a default route" "0" \
  "$(KFL_SCRCPY_DIR="$NET_STUB" bash -c "source '$ROOT/lib.sh'; ensure_android_network emu 0; echo \$?")"
net_log=$TMP/net-bounce.log
route_flag=$TMP/route-restored
bounce_rc=$(KFL_SCRCPY_DIR="$NET_STUB" MOCK_NET_LOG="$net_log" MOCK_ROUTE_FLAG="$route_flag" \
  bash -c "source '$ROOT/lib.sh'; ensure_android_network emu 0; echo \$?")
assert_eq "ensure_android_network recovers when default route is missing" "0" "$bounce_rc"
assert_eq "ensure_android_network bounces Wi-Fi (disabled then enabled)" $'disabled\nenabled' "$(<"$net_log")"
assert_eq "android_online returns 0 when Amazon is reachable" "0" \
  "$(KFL_SCRCPY_DIR="$NET_STUB" MOCK_ONLINE_RC=0 bash -c "source '$ROOT/lib.sh'; android_online emu; echo \$?")"
assert_eq "android_online returns non-zero when offline" "1" \
  "$(KFL_SCRCPY_DIR="$NET_STUB" MOCK_ONLINE_RC=1 bash -c "source '$ROOT/lib.sh'; android_online emu && echo 0 || echo 1")"
assert_eq "kindle_signed_in returns 0 for active Amazon account" "0" \
  "$(KFL_SCRCPY_DIR="$NET_STUB" MOCK_SIGNED_OUT=1 bash -c "source '$ROOT/lib.sh'; rc=0; kindle_signed_in emu || rc=\$?; echo \$rc")"
assert_eq "kindle_signed_in returns 1 when signed out" "1" \
  "$(KFL_SCRCPY_DIR="$NET_STUB" MOCK_SIGNED_OUT=0 bash -c "source '$ROOT/lib.sh'; rc=0; kindle_signed_in emu || rc=\$?; echo \$rc")"
assert_eq "kindle_signed_in returns 2 when account store is unknown" "2" \
  "$(KFL_SCRCPY_DIR="$NET_STUB" MOCK_SIGNED_OUT="" bash -c "source '$ROOT/lib.sh'; rc=0; kindle_signed_in emu || rc=\$?; echo \$rc")"

# ensure_kindle_cover_sizes (runs the real sh/awk script via a local-shell adb stub)
COV_STUB=$TMP/cov-stub
mkdir -p "$COV_STUB"
cat >"$COV_STUB/adb" <<'EOF'
#!/usr/bin/env bash
shift 2 # -s SERIAL
[[ ${1:-} == shell ]] && shift
exec "$@"
EOF
chmod +x "$COV_STUB/adb"

# 1. Existing UserSettings.xml + cached covers + covers.db (clear=1)
cov_root=$TMP/cov-existing
cov_app=$cov_root/com.amazon.kindle
mkdir -p "$cov_app/shared_prefs" "$cov_app/files/coverssmall" "$cov_app/files/coversmedium" \
  "$cov_app/files/coverslarge" "$cov_app/files/home/cover" "$cov_app/databases"
cat >"$cov_app/shared_prefs/UserSettings.xml" <<'EOF'
<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <int name="COVER_IMAGE_WIDTH_SMALL" value="100" />
    <int name="COVER_IMAGE_HEIGHT_SMALL" value="150" />
    <int name="COVER_IMAGE_WIDTH_LARGE" value="900" />
    <boolean name="other_pref" value="true" />
</map>
EOF
touch "$cov_app/files/coverssmall/B0001" "$cov_app/files/coversmedium/B0001" \
  "$cov_app/files/coverslarge/B0001" "$cov_app/files/home/cover/B0001"
python3 - "$cov_app/databases/covers.db" <<'PYDB'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("CREATE TABLE Covers (BOOKID TEXT, COVERID TEXT, FILE_PATH TEXT, COVER_SIZE TEXT, COVER_TYPE TEXT, LAST_RETRY_DATE TIMESTAMP)")
con.executemany("INSERT INTO Covers VALUES (?, ?, ?, ?, 'WEBSERVICE', 1)", [
    ("B1", "B1", "/f/small/B1", "small"),
    ("B1", "B1", "/f/medium/B1", "medium"),
    ("B1", "B1", "/f/large/B1", "large"),
])
con.commit()
con.close()
PYDB
cov_rc=$(KFL_SCRCPY_DIR="$COV_STUB" bash -c "source '$ROOT/lib.sh'; ensure_kindle_cover_sizes emu 1 '$cov_root'; echo \$?")
assert_eq "ensure_kindle_cover_sizes succeeds on existing install" "0" "$cov_rc"
cov_xml=$(<"$cov_app/shared_prefs/UserSettings.xml")
assert_contains "cover floor raises SMALL width to 336" 'name="COVER_IMAGE_WIDTH_SMALL" value="336"' "$cov_xml"
assert_contains "cover floor raises SMALL height to 504" 'name="COVER_IMAGE_HEIGHT_SMALL" value="504"' "$cov_xml"
assert_contains "cover floor adds missing MEDIUM width 600" 'name="COVER_IMAGE_WIDTH_MEDIUM" value="600"' "$cov_xml"
assert_contains "cover floor preserves larger existing LARGE width 900" 'name="COVER_IMAGE_WIDTH_LARGE" value="900"' "$cov_xml"
assert_contains "cover floor adds missing LARGE height 720" 'name="COVER_IMAGE_HEIGHT_LARGE" value="720"' "$cov_xml"
assert_contains "cover floor preserves unrelated prefs" 'name="other_pref" value="true"' "$cov_xml"
assert_eq "clear=1 removes coverssmall files" "0" "$(find "$cov_app/files/coverssmall" -type f | wc -l)"
assert_eq "clear=1 removes coversmedium files" "0" "$(find "$cov_app/files/coversmedium" -type f | wc -l)"
assert_eq "clear=1 keeps coverslarge files" "1" "$(find "$cov_app/files/coverslarge" -type f | wc -l)"
assert_eq "clear=1 keeps home/cover files" "1" "$(find "$cov_app/files/home/cover" -type f | wc -l)"
if command -v sqlite3 >/dev/null; then
  db_left=$(python3 -c 'import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); print(",".join(r[0] for r in c.execute("SELECT COVER_SIZE FROM Covers")))' "$cov_app/databases/covers.db")
  assert_eq "clear=1 deletes small/medium rows from covers.db and keeps large" "large" "$db_left"
fi

# 2. Missing UserSettings.xml & shared_prefs/ (fresh install, clear=0)
cov_fresh=$TMP/cov-fresh
mkdir -p "$cov_fresh/com.amazon.kindle/files/coverssmall"
touch "$cov_fresh/com.amazon.kindle/files/coverssmall/keepme"
cov_rc=$(KFL_SCRCPY_DIR="$COV_STUB" bash -c "source '$ROOT/lib.sh'; ensure_kindle_cover_sizes emu 0 '$cov_fresh'; echo \$?")
assert_eq "ensure_kindle_cover_sizes seeds fresh UserSettings.xml" "0" "$cov_rc"
fresh_xml=$(<"$cov_fresh/com.amazon.kindle/shared_prefs/UserSettings.xml")
assert_contains "fresh XML has SMALL 336" 'name="COVER_IMAGE_WIDTH_SMALL" value="336"' "$fresh_xml"
assert_contains "fresh XML has MEDIUM 600" 'name="COVER_IMAGE_HEIGHT_MEDIUM" value="600"' "$fresh_xml"
assert_eq "clear=0 preserves existing cover files" "1" "$(find "$cov_fresh/com.amazon.kindle/files/coverssmall" -type f | wc -l)"

# 3. Self-closing <map /> and malformed XML
cov_edge=$TMP/cov-edge
mkdir -p "$cov_edge/com.amazon.kindle/shared_prefs"
printf "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map />\n" >"$cov_edge/com.amazon.kindle/shared_prefs/UserSettings.xml"
KFL_SCRCPY_DIR="$COV_STUB" bash -c "source '$ROOT/lib.sh'; ensure_kindle_cover_sizes emu 0 '$cov_edge'"
edge_xml=$(<"$cov_edge/com.amazon.kindle/shared_prefs/UserSettings.xml")
assert_contains "self-closing <map /> expands with SMALL 336" 'name="COVER_IMAGE_WIDTH_SMALL" value="336"' "$edge_xml"
assert_contains "self-closing <map /> closes </map>" '</map>' "$edge_xml"

printf 'not-xml-future-format\n' >"$cov_edge/com.amazon.kindle/shared_prefs/UserSettings.xml"
KFL_SCRCPY_DIR="$COV_STUB" bash -c "source '$ROOT/lib.sh'; ensure_kindle_cover_sizes emu 0 '$cov_edge'"
assert_eq "malformed UserSettings.xml is left untouched" "not-xml-future-format" "$(<"$cov_edge/com.amazon.kindle/shared_prefs/UserSettings.xml")"

# android_connect & _ensure_emu_eth0 (stub adb)
CON_STUB=$TMP/con-stub
mkdir -p "$CON_STUB"
cat >"$CON_STUB/adb" <<'EOF'
#!/usr/bin/env bash
state_dir=${MOCK_CON_DIR:?}
log=$state_dir/log
if [[ $1 == start-server ]]; then
  exit 0
elif [[ $1 == connect ]]; then
  printf 'connect %s\n' "$2" >>"$log"
  if [[ -f $state_dir/eth0_up ]]; then
    : >"$state_dir/tcp_up"
    printf 'connected to %s\n' "$2"
  else
    printf 'failed to connect to %s\n' "$2"
  fi
  exit 0
elif [[ $1 == disconnect ]]; then
  rm -f "$state_dir/tcp_up"
  exit 0
elif [[ $1 == -s ]]; then
  ser=$2
  shift 2
  case $1 in
    get-state)
      if [[ $ser == 127.0.0.1:* ]]; then
        [[ -f $state_dir/tcp_up ]] && printf 'device\n' || printf 'offline\n'
      else
        printf 'device\n'
      fi
      ;;
    emu)
      if [[ $2 == redir && $3 == list ]]; then
        printf 'ipv4 tcp:5596 => 5555\nOK\n'
      elif [[ $2 == redir && $3 == add ]]; then
        printf 'OK\n'
      fi
      ;;
    root)
      printf 'root\n' >>"$log"
      printf '0\n' >"$state_dir/uid"
      ;;
    unroot)
      printf 'unroot\n' >>"$log"
      printf '2000\n' >"$state_dir/uid"
      ;;
    shell)
      shift
      cmd="$*"
      if [[ $cmd == "id -u" ]]; then
        cat "$state_dir/uid"
      elif [[ $cmd == "getprop ro.debuggable" ]]; then
        printf '%s\n' "${MOCK_DEBUGGABLE:-1}"
      elif [[ $cmd == "ip -4 addr show eth0" ]]; then
        if [[ -f $state_dir/eth0_up ]]; then
          printf '15: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP\n    inet 10.0.2.15/24 scope global eth0\n'
        elif [[ -f $state_dir/eth0_stale_down ]]; then
          printf '15: eth0: <BROADCAST,MULTICAST> mtu 1500 state DOWN\n    inet 10.0.2.15/24 scope global eth0\n'
        fi
      elif [[ $cmd == *"ip link set eth0 up"* ]]; then
        printf 'eth0_setup uid=%s\n' "$(cat "$state_dir/uid")" >>"$log"
        : >"$state_dir/eth0_up"
      fi
      ;;
  esac
fi
EOF
chmod +x "$CON_STUB/adb"

# 1. Fast path: eth0 already UP -> connects to TCP without touching root
cdir=$TMP/con-fast
mkdir -p "$cdir"
printf '2000\n' >"$cdir/uid"
: >"$cdir/eth0_up"
ser=$(KFL_SCRCPY_DIR="$CON_STUB" MOCK_CON_DIR="$cdir" EMU_ETH0_WAIT=0 EMU_ROOT_SETTLE=0 \
  bash -c "source '$ROOT/lib.sh'; android_connect 5")
assert_eq "android_connect uses TCP when eth0 is already UP" "127.0.0.1:5596" "$ser"
assert_not_contains "android_connect fast path does not call root" "root" "$(<"$cdir/log")"

# 2. Recovery (shell uid 2000): eth0 DOWN -> roots, brings up eth0, unroots back to 2000, connects TCP
cdir=$TMP/con-recover-shell
mkdir -p "$cdir"
printf '2000\n' >"$cdir/uid"
ser=$(KFL_SCRCPY_DIR="$CON_STUB" MOCK_CON_DIR="$cdir" EMU_ETH0_WAIT=0 EMU_ROOT_SETTLE=0 \
  bash -c "source '$ROOT/lib.sh'; android_connect 5")
assert_eq "android_connect recovers eth0 when DOWN and returns TCP" "127.0.0.1:5596" "$ser"
assert_eq "android_connect restores non-root uid after eth0 recovery" "2000" "$(<"$cdir/uid")"
assert_contains "android_connect ran eth0 setup as root" "eth0_setup uid=0" "$(<"$cdir/log")"
assert_contains "android_connect unrooted after eth0 setup" "unroot" "$(<"$cdir/log")"

# 3. Recovery (stale IP on DOWN link): also brings eth0 UP
cdir=$TMP/con-stale-down
mkdir -p "$cdir"
printf '2000\n' >"$cdir/uid"
: >"$cdir/eth0_stale_down"
ser=$(KFL_SCRCPY_DIR="$CON_STUB" MOCK_CON_DIR="$cdir" EMU_ETH0_WAIT=0 EMU_ROOT_SETTLE=0 \
  bash -c "source '$ROOT/lib.sh'; android_connect 5")
assert_eq "android_connect recovers eth0 when link is DOWN with stale IP" "127.0.0.1:5596" "$ser"

# 4. Recovery (already root uid 0, e.g. sign-in mode): preserves root (never calls unroot)
cdir=$TMP/con-recover-root
mkdir -p "$cdir"
printf '0\n' >"$cdir/uid"
ser=$(KFL_SCRCPY_DIR="$CON_STUB" MOCK_CON_DIR="$cdir" EMU_ETH0_WAIT=0 EMU_ROOT_SETTLE=0 \
  bash -c "source '$ROOT/lib.sh'; android_connect 5")
assert_eq "android_connect recovers eth0 while already root" "127.0.0.1:5596" "$ser"
assert_eq "android_connect preserves root uid when called as root" "0" "$(<"$cdir/uid")"
assert_not_contains "android_connect does not unroot when already root" "unroot" "$(<"$cdir/log")"

# 5. Fallback when ro.debuggable=0 and eth0 is DOWN -> emulator-5594
cdir=$TMP/con-fallback
mkdir -p "$cdir"
printf '2000\n' >"$cdir/uid"
ser=$(KFL_SCRCPY_DIR="$CON_STUB" MOCK_CON_DIR="$cdir" MOCK_DEBUGGABLE=0 EMU_ETH0_WAIT=0 EMU_ROOT_SETTLE=0 \
  bash -c "source '$ROOT/lib.sh'; android_connect 5")
assert_eq "android_connect falls back to vsock serial when eth0 cannot be recovered" "emulator-5594" "$ser"

# --- Python helpers (apkcert.py) ------------------------------------------------

printf '==> apkcert.py\n'
python3 - "$ROOT" "$TMP" <<'PYTEST'
import hashlib, io, os, struct, subprocess, sys, zipfile

root, tmp = sys.argv[1], sys.argv[2]
sys.path.insert(0, root)
import apkcert


def lp(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


def make_apk(path: str, cert: bytes, files: dict[str, bytes]) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    raw = buf.getvalue()
    eocd = raw.rfind(b"PK\x05\x06")
    cd_off = struct.unpack_from("<I", raw, eocd + 16)[0]

    # Build minimal v2 APK Signing Block with one signer holding `cert`
    signed_data = lp(b"") + lp(lp(cert)) + lp(b"")
    signer = lp(signed_data) + lp(b"") + lp(b"")
    v2_val = lp(lp(signer))
    pair_body = struct.pack("<I", 0x7109871A) + v2_val
    pairs = struct.pack("<Q", len(pair_body)) + pair_body
    block_size = len(pairs) + 24
    sig_block = struct.pack("<Q", block_size) + pairs + struct.pack("<Q", block_size) + b"APK Sig Block 42"

    new_cd_off = cd_off + len(sig_block)
    out = bytearray(raw[:cd_off] + sig_block + raw[cd_off:])
    new_eocd = out.rfind(b"PK\x05\x06")
    struct.pack_into("<I", out, new_eocd + 16, new_cd_off)
    with open(path, "wb") as f:
        f.write(out)
    return hashlib.sha256(cert).hexdigest()


cert_bytes = b"fake-amazon-der-certificate-bytes"
other_sha = hashlib.sha256(b"someone-else").hexdigest()

play_apk = os.path.join(tmp, "play.apk")
sha = make_apk(play_apk, cert_bytes, {
    "AndroidManifest.xml": b"com.amazon.kindle.MainActivity",
    "lib/arm64-v8a/libdummy.so": b"ELF",
})
assert apkcert.signer_certs(play_apk) == [(sha, "v2")]
assert subprocess.run([sys.executable, f"{root}/apkcert.py", play_apk, "--expect", sha]).returncode == 0
assert subprocess.run([sys.executable, f"{root}/apkcert.py", play_apk, "--expect", other_sha]).returncode == 1
assert subprocess.run([sys.executable, f"{root}/apkcert.py", play_apk, "--kindle", sha]).returncode == 0

fire_utf8 = os.path.join(tmp, "fire8.apk")
make_apk(fire_utf8, cert_bytes, {
    "AndroidManifest.xml": b"android.permission.ACCESS_ALL_DOWNLOADS",
    "lib/arm64-v8a/libdummy.so": b"ELF",
})
assert subprocess.run([sys.executable, f"{root}/apkcert.py", fire_utf8, "--kindle", sha], stderr=subprocess.DEVNULL).returncode == 3

fire_utf16 = os.path.join(tmp, "fire16.apk")
make_apk(fire_utf16, cert_bytes, {
    "AndroidManifest.xml": "com.amazon.kindle.TabletStartActivity".encode("utf-16-le"),
    "lib/arm64-v8a/libdummy.so": b"ELF",
})
assert subprocess.run([sys.executable, f"{root}/apkcert.py", fire_utf16, "--kindle", sha], stderr=subprocess.DEVNULL).returncode == 3

no_arm64 = os.path.join(tmp, "arm32.apk")
make_apk(no_arm64, cert_bytes, {
    "AndroidManifest.xml": b"com.amazon.kindle.MainActivity",
    "lib/armeabi-v7a/libdummy.so": b"ELF",
})
assert subprocess.run([sys.executable, f"{root}/apkcert.py", no_arm64, "--kindle", sha], stderr=subprocess.DEVNULL).returncode == 4

corrupt = os.path.join(tmp, "corrupt.apk")
with open(corrupt, "wb") as f:
    f.write(b"not a zip at all")
assert subprocess.run([sys.executable, f"{root}/apkcert.py", corrupt], stderr=subprocess.DEVNULL).returncode == 2

print("  ok   apkcert.py assertions passed")
PYTEST
PASS=$((PASS + 1))

# --- kindle CLI & --diagnostics tests ----------------------------------------------------------

printf '==> kindle CLI & --diagnostics\n'
ver_file=$(<"$ROOT/VERSION")
assert_eq "kindle --version" "tuxleaf $ver_file" "$("$ROOT/tuxleaf" --version)"
help_out=$("$ROOT/tuxleaf" --help)
assert_contains "launcher name in help" "Tuxleaf" "$help_out"
assert_eq "launcher icon does not depend on the APK" "/app/share/icons/hicolor/scalable/apps/$APP_ID.svg" "$KINDLE_ICON"
assert_contains "kindle --help mentions --diagnostics" "--diagnostics" "$help_out"
assert_contains "kindle --help mentions Preferences" "--preferences" "$help_out"
status_out=$("$ROOT/tuxleaf" --status)
assert_contains "kindle --status before setup" "Not set up yet" "$status_out"
# Interrupted setup (emulator and virtual device there, but setup never finished) must still need
# setup; once setup has finished, --status shows Android's state. (The emulator is a stub.)
mkdir -p "$XDG_DATA_HOME/tuxleaf/sdk/emulator" "$XDG_DATA_HOME/tuxleaf/avd/Kindle.avd"
printf '#!/bin/sh\n' >"$XDG_DATA_HOME/tuxleaf/sdk/emulator/emulator"
chmod +x "$XDG_DATA_HOME/tuxleaf/sdk/emulator/emulator"
: >"$XDG_DATA_HOME/tuxleaf/avd/Kindle.avd/config.ini"
assert_contains "kindle --status after interrupted setup still needs setup" "Not set up yet" \
  "$(KFL_SCRCPY_DIR="$STUB" "$ROOT/tuxleaf" --status)"
state_set command "flatpak run io.github.andrew_behery.Tuxleaf"
assert_contains "kindle --status after completed setup shows Android state" "Android: STOPPED" \
  "$(KFL_SCRCPY_DIR="$STUB" "$ROOT/tuxleaf" --status)"
fp_needs=$(KFL_SHARE_DIR="$ROOT" python3 -c 'import importlib.util, sys
spec = importlib.util.spec_from_file_location("kfl_fp", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(mod.needs_setup())' "$ROOT/packaging/flatpak/kfl-flatpak-app.py")
assert_eq "Flatpak app agrees setup is finished (no endless setup)" "False" "$fp_needs"
state_set command ""
rm -rf "$XDG_DATA_HOME/tuxleaf"
"$ROOT/tuxleaf" --stop
printf '  ok   kindle --stop exits 0 before setup\n'
PASS=$((PASS + 1))

"$ROOT/tuxleaf" --density 120 >/dev/null
assert_eq "kindle --density 120 saved" "120" "$(state_get density)"
"$ROOT/tuxleaf" --density reset >/dev/null
assert_eq "kindle --density reset clears state" "" "$(state_get density)"
if "$ROOT/tuxleaf" --density 999 >/dev/null 2>&1; then
  printf '  FAIL kindle --density 999 should fail\n' >&2
  FAIL=$((FAIL + 1))
else
  printf '  ok   kindle --density 999 rejected\n'
  PASS=$((PASS + 1))
fi

# Seed a fake log with $HOME and ANSI codes to verify redaction + stripping
mkdir -p "$XDG_STATE_HOME/tuxleaf"
printf '\033[1;34m==> Starting in %s/secret-path\033[0m\n' "$HOME" >"$XDG_STATE_HOME/tuxleaf/install.log"
diag_out=$("$ROOT/tuxleaf" --diagnostics)
assert_contains "diagnostics has [System]" "[System]" "$diag_out"
assert_contains "diagnostics has [Graphics & Virtualization]" "[Graphics & Virtualization]" "$diag_out"
assert_contains "diagnostics has [Desktop]" "[Desktop]" "$diag_out"
assert_contains "diagnostics has [Install & State]" "[Install & State]" "$diag_out"
assert_contains "diagnostics has [Recent logs]" "[Recent logs]" "$diag_out"
# shellcheck disable=SC2088
assert_contains "diagnostics redacts HOME to ~ in logs" "~/secret-path" "$diag_out"
assert_not_contains "diagnostics hides raw HOME path" "$HOME" "$diag_out"
assert_not_contains "diagnostics strips ANSI escapes" $'\033[' "$diag_out"

# --- Flatpak mode tests ------------------------------------------------------------------------

printf '==> Flatpak mode & helpers\n'
# Its own runtime dir too: otherwise a Kindle running on this computer answers through its
# control socket ($XDG_RUNTIME_DIR/app/<id>/control.sock) instead of the code under test.
fp_env=(
  FLATPAK_ID=io.github.andrew_behery.Tuxleaf
  XDG_DATA_HOME="$TMP/fp-data"
  XDG_CACHE_HOME="$TMP/fp-cache"
  XDG_RUNTIME_DIR="$TMP/fp-run"
)
mkdir -p "$TMP/fp-data" "$TMP/fp-cache" "$TMP/fp-run"

assert_eq "Flatpak lib.sh detects in_flatpak" "yes" \
  "$(env -u XDG_STATE_HOME "${fp_env[@]}" bash -c "source '$ROOT/lib.sh'; in_flatpak && echo yes")"
assert_eq "Flatpak lib.sh falls back STATE_DIR under XDG_DATA_HOME when XDG_STATE_HOME unset" \
  "$TMP/fp-data/state/tuxleaf" \
  "$(env -u XDG_STATE_HOME "${fp_env[@]}" bash -c "source '$ROOT/lib.sh'; echo \"\$STATE_DIR\"")"
assert_eq "Flatpak lib.sh uses isolated ADB and emulator ports" "5041 5594 io.github.andrew_behery.Tuxleaf" \
  "$(env "${fp_env[@]}" bash -c "source '$ROOT/lib.sh'; echo \"\$ANDROID_ADB_SERVER_PORT \$EMU_CONSOLE_PORT \$WINDOW_ID\"")"


fp_diag=$(env -u XDG_STATE_HOME "${fp_env[@]}" "$ROOT/tuxleaf" --diagnostics)
assert_contains "Flatpak diagnostics reports flatpak=yes" "flatpak=yes (io.github.andrew_behery.Tuxleaf)" "$fp_diag"
assert_contains "Flatpak diagnostics reports the emulator" "emulator:       not installed" "$fp_diag"

# Stateless / headless Flatpak wrapper invocations work without D-Bus
fp_ver=$(env -u DBUS_SESSION_BUS_ADDRESS "${fp_env[@]}" KFL_SHARE_DIR="$ROOT" \
  python3 "$ROOT/packaging/flatpak/kfl-flatpak-app.py" --version)
assert_eq "Flatpak wrapper --version works headless" "tuxleaf $ver_file" "$fp_ver"

fp_status=$(env -u DBUS_SESSION_BUS_ADDRESS -u XDG_STATE_HOME "${fp_env[@]}" KFL_SHARE_DIR="$ROOT" \
  python3 "$ROOT/packaging/flatpak/kfl-flatpak-app.py" --status)
assert_contains "Flatpak wrapper --status works headless" "Not set up yet" "$fp_status"
fp_prefs=$(env -u DBUS_SESSION_BUS_ADDRESS -u XDG_STATE_HOME "${fp_env[@]}" KFL_SHARE_DIR="$ROOT" \
  python3 "$ROOT/packaging/flatpak/kfl-flatpak-app.py" --preferences 2>&1 || true)
assert_contains "headless Preferences explains desktop requirement" "desktop session" "$fp_prefs"

KFL_TEST_TMP="$TMP" python3 - "$ROOT" <<'PYFP'
import importlib.util, os, xml.etree.ElementTree as ET

root = __import__("sys").argv[1]
spec = importlib.util.spec_from_file_location("kfl_fp", os.path.join(root, "packaging/flatpak/kfl-flatpak-app.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert mod.strip_ansi("\x1b[1;34m==> Hello\x1b[0m") == "==> Hello"

with open(os.path.join(root, "packaging/flatpak/scrcpy-no-disconnect-icon.patch")) as f:
    assert 'getenv("SCRCPY_NO_DISCONNECT_ICON")' in f.read()
with open(os.path.join(root, "tuxleaf")) as f:
    assert "SCRCPY_NO_DISCONNECT_ICON=1" in f.read()
with open(os.path.join(root, "packaging/flatpak/scrcpy-physical-pixels.patch")) as f:
    patch = f.read()
for commit in ("20cecf15c7047768adf38df99700657aa34fa0ea", "ddbffff0d712e8eeaf5b2dceda189dae13b1f481",
               "8b585e5f51ca6878d30f870045e119f143bcbdcb", "154fa466c8c200faec3ebd0f5fed817d6eecdc72"):
    assert f"(cherry picked from commit {commit})" in patch, commit

# A measured scale is kept for its monitor layout only.
state = os.path.join(os.environ["KFL_TEST_TMP"], "fp-scale-state")
os.environ["XDG_STATE_HOME"] = state
layout = "eDP-1:960x540@2"
assert mod._measured_scale(layout) is None
mod._save_measured_scale(layout, 1.6)
assert mod._measured_scale(layout) == 1.6
assert mod._measured_scale("eDP-1:960x540@2;DP-1:1920x1080@1") is None

# Tray icon: the sandbox may reach the tray; its menu, pixmap format and idle settings.
# The tray asks for a -symbolic glyph (trays tint it to their panel), which the Flatpak ships
# under that name; tinting needs plain fills (GTK recolors fills, Omarchy paints through alpha).
assert mod.TRAY_ICON == "io.github.andrew_behery.Tuxleaf-symbolic"
glyph = ET.parse(os.path.join(root, "packaging/tuxleaf-symbolic.svg")).getroot()
assert glyph.get("viewBox") == "0 0 16 16"
assert not [e for e in glyph.iter() if e.get("stroke") or "stroke" in (e.get("style") or "")], "glyph must be fills only"
try:
    from gi.repository import Gio, GLib
except ImportError:  # no PyGObject (CI): the D-Bus side is checked where the app runs
    Gio = None
if Gio is not None:
    info = Gio.DBusNodeInfo.new_for_xml(mod.SNI_XML)
    assert info.lookup_interface(mod.SNI_IFACE) and info.lookup_interface(mod.MENU_IFACE)
    layout = GLib.Variant("(u(ia{sv}av))", (1, mod._menu_node(0, -1, [])))
    _rev, (root_id, root_props, children) = layout.unpack()
    assert root_id == 0 and root_props == {"children-display": "submenu"}
    labels = [(c[0], c[1].get("label") or c[1].get("type")) for c in children]
    assert labels == [(mod.TRAY_OPEN, "Open Kindle"), (mod.TRAY_PREFERENCES, "Preferences"),
                      (2, "separator"), (mod.TRAY_QUIT, "Quit Kindle")], labels
    assert GLib.Variant("(ia{sv}av)", mod._menu_node(0, 0, [])).unpack()[2] == []
    assert mod._menu_props(mod.TRAY_QUIT, ["type"]) == {}
    # Without the glyph installed (outside the Flatpak), the tray names the app's own icon: a tray
    # that recolors -symbolic names would paint the full-color fallback as a solid square.
    assert mod._Tray(lambda: None, lambda: None, lambda: None, lambda: None)._icon_name == mod.APP_ID
# One RGBA pixel (red, half transparent) and one padded row → ARGB, network byte order.
assert mod._rgba_to_argb(1, 2, 8, bytes([255, 0, 0, 128, 9, 9, 9, 9, 0, 0, 255, 255, 9, 9, 9, 9])) == \
    bytes([128, 255, 0, 0, 255, 0, 0, 255])
os.environ.pop("KINDLE_IDLE_STOP_MINUTES", None)
assert mod._idle_override() is None and mod.IDLE_STOP_MINUTES == 15
os.environ["KINDLE_IDLE_STOP_MINUTES"] = "0"
assert mod._idle_override() == 0
os.environ["KINDLE_IDLE_STOP_MINUTES"] = "soon"
assert mod._idle_override() is None
# The smallest screen in real pixels (KINDLE_SCREEN_PX): GDK's geometry times the scale it divided by.
class _Geo:
    def __init__(self, w, h): self.width, self.height = w, h
class _Mon:
    def __init__(self, w, h, sc): self._g, self._sc = _Geo(w, h), sc
    def get_geometry(self): return self._g
    def get_scale(self): return self._sc
class _Mons:
    def __init__(self, *m): self._m = m
    def get_n_items(self): return len(self._m)
    def get_item(self, i): return self._m[i]
assert mod._smallest_screen_px(_Mons(_Mon(1920, 1080, 1))) == "1920x1080"
assert mod._smallest_screen_px(_Mons(_Mon(1536, 864, 1.25))) == "1920x1080"  # GNOME at 125%
assert mod._smallest_screen_px(_Mons(_Mon(2560, 1440, 1), _Mon(1080, 1920, 1))) == "1080x1440"  # one portrait
assert mod._smallest_screen_px(_Mons()) == ""
assert mod.APP_NAME == "Tuxleaf"
assert "unaffiliated with amazon" in mod.ATTRIBUTION.lower()
# Tray IconThemePath points directly to the directory containing the symbolic SVG (needed for Ubuntu St.IconTheme).
with open(os.path.join(root, "packaging/flatpak/kfl-flatpak-app.py")) as f:
    src = f.read()
assert '"share", "icons", "hicolor", "symbolic", "apps"' in src
assert "GLib.set_prgname(APP_ID)" in src
assert "Gtk.Window.set_default_icon_name(APP_ID)" in src
# notify-send-portal uses replaceable kfl-status for status toasts and distinct hashes for urgent errors.
import importlib.machinery
ns_path = os.path.join(root, "packaging/flatpak/notify-send-portal")
ns_spec = importlib.util.spec_from_loader("kfl_ns", importlib.machinery.SourceFileLoader("kfl_ns", ns_path))
ns_mod = importlib.util.module_from_spec(ns_spec)
ns_spec.loader.exec_module(ns_mod)
assert ns_mod._notification_id("Starting Kindle…", "Cold start", "normal") == ns_mod.STATUS_ID
assert ns_mod._notification_id("Opening Amazon's sign-in page…", "", "normal") == ns_mod.STATUS_ID
urg1 = ns_mod._notification_id("Error A", "body", "urgent")
urg2 = ns_mod._notification_id("Error B", "body", "urgent")
assert urg1 != ns_mod.STATUS_ID and urg1 != urg2
print("  ok   Controller, scrcpy patches, scale cache, tray and notification checks passed")
PYFP
PASS=$((PASS + 1))

python3 -I "$ROOT/tests/preferences.py"
python3 -I "$ROOT/tests/emulator_test.py"
printf '\n%d passed, %d failed.\n' "$PASS" "$FAIL"
((FAIL == 0))
