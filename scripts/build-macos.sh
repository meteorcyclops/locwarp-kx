#!/bin/sh
set -eu

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
venv_dir="$repo_dir/.venv"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "This build script must run on macOS." >&2
  exit 1
fi

# Homebrew Node can temporarily become unloadable after a dependent library
# upgrade. Prefer it when healthy, otherwise fall back to the newest working
# NVM runtime so a local release build stays reproducible.
if ! node --version >/dev/null 2>&1; then
  nvm_node_dir=""
  for node_candidate in "${HOME}/.nvm/versions/node"/*/bin/node; do
    if [ -x "$node_candidate" ] && "$node_candidate" --version >/dev/null 2>&1; then
      nvm_node_dir=$(dirname "$node_candidate")
    fi
  done
  if [ -n "$nvm_node_dir" ]; then
    PATH="$nvm_node_dir:$PATH"
    export PATH
  fi
fi

# The frontend tests load TypeScript through node:module's "transform" mode,
# which Node 26 removed (2026-11-03: a Homebrew upgrade to 26.10 failed 41
# tests mid-build). Use Node 24: the one on PATH when it is 24, otherwise
# the newest NVM 24.x runtime.
node_major=$(node --version 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/')
if [ "$node_major" != "24" ]; then
  nvm_node_dir=""
  for node_candidate in "${HOME}/.nvm/versions/node"/v24.*/bin/node; do
    if [ -x "$node_candidate" ] && "$node_candidate" --version >/dev/null 2>&1; then
      nvm_node_dir=$(dirname "$node_candidate")
    fi
  done
  if [ -z "$nvm_node_dir" ]; then
    echo "Node 24 is required (found $(node --version 2>/dev/null || echo none)); run: nvm install 24" >&2
    exit 1
  fi
  PATH="$nvm_node_dir:$PATH"
  export PATH
  echo "Using Node $(node --version) from NVM (PATH had Node ${node_major:-none})"
fi

node --version >/dev/null
npm --version >/dev/null

# Stamp every package. The hand-edited version (frontend/package.json,
# backend/main.py) stays the same across many builds, so the status bar,
# diagnostics and CFBundleVersion carry the commit and build time instead.
# Taken before the build creates its (gitignored) outputs.
LOCWARP_BUILD_COMMIT=$(git -C "$repo_dir" rev-parse --short HEAD 2>/dev/null || echo unknown)
if [ -n "$(git -C "$repo_dir" status --porcelain 2>/dev/null)" ]; then
  LOCWARP_BUILD_DIRTY=1
else
  LOCWARP_BUILD_DIRTY=0
fi
LOCWARP_BUILD_TIME=$(date '+%Y-%m-%d %H:%M')
export LOCWARP_BUILD_COMMIT LOCWARP_BUILD_DIRTY LOCWARP_BUILD_TIME
build_number=$(date '+%Y%m%d.%H%M')
echo "Build stamp: $LOCWARP_BUILD_COMMIT dirty=$LOCWARP_BUILD_DIRTY $LOCWARP_BUILD_TIME (CFBundleVersion $build_number)"

# Screen Recording consent is tied to the app's designated code requirement.
# An ad-hoc signature reduces that requirement to the build-specific CDHash,
# which makes every rebuild look like a different app to macOS TCC. Require a
# stable Apple signing identity for local macOS builds so permission survives
# upgrades. Developers can select a different valid identity explicitly.
macos_signing_identity="${MACOS_SIGNING_IDENTITY:-}"
if [ -z "$macos_signing_identity" ]; then
  macos_signing_identity=$(
    security find-identity -v -p codesigning 2>/dev/null |
      awk -F '"' '/"Apple Development:/{ print $2; exit }'
  )
fi
if [ -z "$macos_signing_identity" ]; then
  echo "A stable Apple Development signing identity is required." >&2
  echo "Install one in Keychain or set MACOS_SIGNING_IDENTITY explicitly." >&2
  exit 1
fi
echo "Using macOS signing identity: $macos_signing_identity"

# Build the local-only ScreenCaptureKit + Vision OCR helper before invoking
# electron-builder. It is shipped as an extraResource so Electron can spawn it
# without putting capture code in the renderer or Node main process.
helper_source="$repo_dir/macos/locwarp-ocr-helper/main.swift"
helper_info_plist="$repo_dir/macos/locwarp-ocr-helper/Info.plist"
helper_output_dir="$repo_dir/dist-macos"
macos_arch="${MACOS_ARCH:-arm64}"

case "$macos_arch" in
  arm64|x86_64)
    helper_target="${macos_arch}-apple-macosx12.3"
    mkdir -p "$helper_output_dir"
    xcrun swiftc "$helper_source" -O -whole-module-optimization \
      -target "$helper_target" \
      -framework AppKit \
      -framework CoreGraphics \
      -framework CoreMedia \
      -framework ImageIO \
      -framework ScreenCaptureKit \
      -framework Vision \
      -Xlinker -sectcreate \
      -Xlinker __TEXT \
      -Xlinker __info_plist \
      -Xlinker "$helper_info_plist" \
      -o "$helper_output_dir/locwarp-ocr-helper"
    chmod 755 "$helper_output_dir/locwarp-ocr-helper"
    ;;
  universal)
    mkdir -p "$helper_output_dir"
    for helper_arch in arm64 x86_64; do
      xcrun swiftc "$helper_source" -O -whole-module-optimization \
        -target "${helper_arch}-apple-macosx12.3" \
        -framework AppKit \
        -framework CoreGraphics \
        -framework CoreMedia \
        -framework ImageIO \
        -framework ScreenCaptureKit \
        -framework Vision \
        -Xlinker -sectcreate \
        -Xlinker __TEXT \
        -Xlinker __info_plist \
        -Xlinker "$helper_info_plist" \
        -o "$helper_output_dir/locwarp-ocr-helper-$helper_arch"
    done
    lipo -create \
      "$helper_output_dir/locwarp-ocr-helper-arm64" \
      "$helper_output_dir/locwarp-ocr-helper-x86_64" \
      -output "$helper_output_dir/locwarp-ocr-helper"
    chmod 755 "$helper_output_dir/locwarp-ocr-helper"
    ;;
  *)
    echo "MACOS_ARCH must be arm64, x86_64, or universal (got $macos_arch)." >&2
    exit 1
    ;;
esac

# Sign the standalone capture helper before it is copied into the app. Giving
# it a stable identifier and the same Team ID as the outer app avoids a second
# build-specific identity at the actual ScreenCaptureKit call site.
codesign --force \
  --options runtime \
  --timestamp=none \
  --identifier com.locwarp.ocr-helper \
  --sign "$macos_signing_identity" \
  "$helper_output_dir/locwarp-ocr-helper"
codesign --verify --strict "$helper_output_dir/locwarp-ocr-helper"

# Independent local phone-screenshot OCR; no screen-recording API, no GPS.
case "$macos_arch" in
  arm64|x86_64)
    xcrun swiftc "$repo_dir/macos/petal-ocr/main.swift" -O -warnings-as-errors \
      -target "$helper_target" -o "$helper_output_dir/locwarp-petal-ocr"
    ;;
  universal)
    for helper_arch in arm64 x86_64; do
      xcrun swiftc "$repo_dir/macos/petal-ocr/main.swift" -O -warnings-as-errors \
        -target "${helper_arch}-apple-macosx12.3" -o "$helper_output_dir/locwarp-petal-ocr-$helper_arch"
    done
    lipo -create "$helper_output_dir/locwarp-petal-ocr-arm64" \
      "$helper_output_dir/locwarp-petal-ocr-x86_64" -output "$helper_output_dir/locwarp-petal-ocr"
    ;;
esac
chmod 755 "$helper_output_dir/locwarp-petal-ocr"
codesign --force --options runtime --timestamp=none \
  --identifier com.locwarp.petal-ocr --sign "$macos_signing_identity" \
  "$helper_output_dir/locwarp-petal-ocr"
codesign --verify --strict "$helper_output_dir/locwarp-petal-ocr"

# The Wi-Fi tunnel needs TLS-PSK, which Python only exposes from 3.13
# (ssl.SSLContext.set_psk_client_callback). A 3.12 build passes every test
# and self-test, then fails on the phone with
# "SSLError: [SSL: NO_CIPHERS_AVAILABLE]" (2026-10-09, pyenv 3.12.13 on PATH).
python_supports_psk() {
  "$1" -c 'import ssl, sys; sys.exit(0 if sys.version_info >= (3, 13) and hasattr(ssl.SSLContext, "set_psk_client_callback") else 1)' \
    >/dev/null 2>&1
}
build_python="${LOCWARP_BUILD_PYTHON:-python3}"
if ! python_supports_psk "$build_python"; then
  framework_python=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3
  if [ -z "${LOCWARP_BUILD_PYTHON:-}" ] && python_supports_psk "$framework_python"; then
    echo "python3 on PATH lacks TLS-PSK; using $framework_python"
    build_python="$framework_python"
  else
    echo "Build Python $build_python lacks TLS-PSK (needs Python >= 3.13); the Wi-Fi tunnel would fail." >&2
    echo "Set LOCWARP_BUILD_PYTHON to a Python 3.13+ interpreter." >&2
    exit 1
  fi
fi
echo "Using build Python: $("$build_python" -c 'import sys, ssl; print(sys.executable, sys.version.split()[0], ssl.OPENSSL_VERSION)')"

# Recreate the build environment from the bounded requirements on every
# package build. Reusing an old .venv can leave removed pymobiledevice3
# transitive packages behind and make the frozen backend non-reproducible.
"$build_python" -m venv --clear "$venv_dir"
"$venv_dir/bin/python" -m pip install -r "$repo_dir/backend/requirements.txt" "pyinstaller==6.21.0"

"$venv_dir/bin/python" - <<'PY'
import importlib.metadata
import importlib.util
from packaging.version import Version

pmd_version = Version(importlib.metadata.version("pymobiledevice3"))
if pmd_version != Version("11.2.4"):
    raise SystemExit(
        "expected pymobiledevice3 11.2.4 for the kx.18 "
        f"userspace API, got {pmd_version}"
    )

for module_name in (
    "pymobiledevice3.remote.userspace_tunnel",
    "pmd_pytcp",
):
    if importlib.util.find_spec(module_name) is None:
        raise SystemExit(f"required userspace tunnel module is missing: {module_name}")

pytcp_version = Version(importlib.metadata.version("pmd-pytcp"))
if pytcp_version < Version("0.3.7"):
    raise SystemExit(f"expected pmd-pytcp >=0.3.7, got {pytcp_version}")

print(
    "Using pymobiledevice3 "
    f"{pmd_version} with pmd-pytcp {pytcp_version} userspace tunnel support"
)
PY

(
  cd "$repo_dir/backend"
  # Keep synthetic devices and failures out of the running app's log/data.
  locwarp_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/locwarp-tests.XXXXXX")
  LOCWARP_DATA_DIR="$locwarp_test_dir/data" LOCWARP_LOG_DIR="$locwarp_test_dir/logs" \
    "$venv_dir/bin/python" -m unittest discover -s tests -v
  "$venv_dir/bin/python" -m PyInstaller locwarp-backend.spec \
    --noconfirm --distpath ../dist-py --workpath ../build-py
)

worker_self_test_output=$("$repo_dir/dist-py/locwarp-backend/locwarp-backend" --wifi-worker --self-test || true)
case "$worker_self_test_output" in
  *'"ok":true'*'"mode":"wifi-worker"'*'"protocol":1'*'"tls_psk":true'*) ;;
  *)
    echo "Frozen WiFi worker self-test returned an unexpected payload: $worker_self_test_output" >&2
    exit 1
    ;;
esac

"$repo_dir/dist-py/locwarp-backend/locwarp-backend" --petal-watch-worker --self-test

(
  cd "$repo_dir/frontend"
  npm ci
  npm test
  npm run build
  case "$macos_arch" in
    # These are local development builds, not notarized distribution builds.
    # Match the helper's signing policy so an unavailable timestamp service
    # cannot strand an otherwise valid local upgrade. The stable certificate
    # and designated requirement are still verified below.
    arm64) npx electron-builder --mac dir --arm64 -c.buildVersion="$build_number" -c.mac.type=development -c.mac.timestamp=none -c.mac.identity="$macos_signing_identity" ;;
    x86_64) npx electron-builder --mac dir --x64 -c.buildVersion="$build_number" -c.mac.type=development -c.mac.timestamp=none -c.mac.identity="$macos_signing_identity" ;;
    universal) npx electron-builder --mac dir --universal -c.buildVersion="$build_number" -c.mac.type=development -c.mac.timestamp=none -c.mac.identity="$macos_signing_identity" ;;
  esac
)

case "$macos_arch" in
  arm64) release_dir="mac-arm64" ;;
  x86_64) release_dir="mac" ;;
  universal) release_dir="mac" ;;
esac
app_path="$repo_dir/frontend/release/$release_dir/LocWarp.app"
packaged_helper_path="$app_path/Contents/Resources/locwarp-ocr-helper"
codesign --verify --deep --strict "$app_path"

app_team_id=$(codesign -dvv "$app_path" 2>&1 | awk -F= '/^TeamIdentifier=/{ print $2; exit }')
helper_team_id=$(codesign -dvv "$packaged_helper_path" 2>&1 | awk -F= '/^TeamIdentifier=/{ print $2; exit }')
app_requirement=$(codesign -dr - "$app_path" 2>&1 | sed -n 's/^designated => //p')
helper_requirement=$(codesign -dr - "$packaged_helper_path" 2>&1 | sed -n 's/^designated => //p')

if [ -z "$app_team_id" ] || [ "$app_team_id" = "not set" ]; then
  echo "Packaged app does not have a stable TeamIdentifier." >&2
  exit 1
fi
if [ "$helper_team_id" != "$app_team_id" ]; then
  echo "OCR helper TeamIdentifier ($helper_team_id) does not match app ($app_team_id)." >&2
  exit 1
fi
case "$app_requirement" in
  *cdhash*)
    echo "Packaged app still has a CDHash-only designated requirement." >&2
    exit 1
    ;;
esac
case "$helper_requirement" in
  *cdhash*)
    echo "OCR helper still has a CDHash-only designated requirement." >&2
    exit 1
    ;;
esac

echo "Built with stable TeamIdentifier $app_team_id: $app_path"
