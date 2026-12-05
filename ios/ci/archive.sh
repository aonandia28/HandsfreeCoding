#!/usr/bin/env bash
# Release archive for a real iPhone, unsigned. Signing happens at export time
# (testflight.sh), so no development certificate or registered device is needed.
# The build job runs this too, so archive problems show up before TestFlight does.
# Optional env: ARCHIVE, TEAM_ID, BUNDLE_ID, BUILD_NUMBER.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
[ -d Bridge.xcodeproj ] || xcodegen generate || exit 1
ARCHIVE="${ARCHIVE:-${RUNNER_TEMP:-/tmp}/Bridge.xcarchive}"
LOG=archive.log

args=(CODE_SIGNING_ALLOWED=NO)
[ -n "${TEAM_ID:-}" ] && args+=("DEVELOPMENT_TEAM=$TEAM_ID")
[ -n "${BUNDLE_ID:-}" ] && args+=("PRODUCT_BUNDLE_IDENTIFIER=$BUNDLE_ID")
[ -n "${BUILD_NUMBER:-}" ] && args+=("CURRENT_PROJECT_VERSION=$BUILD_NUMBER")

rm -rf "$ARCHIVE"
xcodebuild -project Bridge.xcodeproj -scheme Bridge -configuration Release \
  -destination 'generic/platform=iOS' -archivePath "$ARCHIVE" archive "${args[@]}" > "$LOG" 2>&1
status=$?

encode() { local s="$1"; s="${s//'%'/'%25'}"; s="${s//$'\r'/'%0D'}"; s="${s//$'\n'/'%0A'}"; printf '%s' "$s"; }

if [ $status -ne 0 ] || [ ! -d "$ARCHIVE/Products/Applications/Bridge.app" ]; then
  errs=$(grep -E ": error: |error:|ARCHIVE FAILED" "$LOG" | sort -u | head -40)
  [ -z "$errs" ] && errs=$(tail -40 "$LOG")
  echo "::error title=Device archive failed::$(encode "$errs")"
  echo "---- last 60 log lines ----"; tail -60 "$LOG"
  exit 1
fi
plist="$ARCHIVE/Products/Applications/Bridge.app/Info.plist"
ver=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$plist" 2>/dev/null || echo '?')
build=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$plist" 2>/dev/null || echo '?')
bid=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$plist" 2>/dev/null || echo '?')
echo "ARCHIVE SUCCEEDED: $bid $ver ($build) at $ARCHIVE"
