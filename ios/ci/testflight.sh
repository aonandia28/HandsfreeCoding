#!/usr/bin/env bash
# Archive, sign and upload to TestFlight with no Mac, certificates or provisioning
# profiles of your own. Needs: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8, TEAM_ID,
# BUNDLE_ID, BUILD_NUMBER.
#
# Plan A: unsigned archive, then export with automatic signing. Xcode signs with
# Apple's cloud-managed distribution certificate and uploads. No registered device
# or development certificate needed.
# Plan B (if A's export fails): archive signed for development, then export.
# Needs at least one registered device in your developer account.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
xcodegen generate || exit 1

TMP="${RUNNER_TEMP:-/tmp}"
KEY_PATH="$TMP/AuthKey_${ASC_KEY_ID}.p8"
if [[ "$ASC_KEY_P8" == *"BEGIN PRIVATE KEY"* ]]; then
  printf '%s\n' "$ASC_KEY_P8" > "$KEY_PATH"
else
  printf '%s' "$ASC_KEY_P8" | base64 --decode > "$KEY_PATH" 2>/dev/null
fi
if ! grep -q "BEGIN PRIVATE KEY" "$KEY_PATH"; then
  echo "::error title=Bad ASC_KEY_P8::ASC_KEY_P8 must be the full contents of the AuthKey_XXXX.p8 file (or that file base64-encoded)."
  exit 1
fi
AUTH=(-allowProvisioningUpdates -authenticationKeyPath "$KEY_PATH"
      -authenticationKeyID "$ASC_KEY_ID" -authenticationKeyIssuerID "$ASC_ISSUER_ID")
export ARCHIVE="$TMP/Bridge.xcarchive"
EXPORT_OPTS="$TMP/ExportOptions.plist"
EXPORT_DIR="$TMP/export"

cat > "$EXPORT_OPTS" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>method</key><string>app-store-connect</string>
  <key>destination</key><string>upload</string>
  <key>teamID</key><string>${TEAM_ID}</string>
  <key>signingStyle</key><string>automatic</string>
  <key>uploadSymbols</key><true/>
  <key>manageAppVersionAndBuildNumber</key><false/>
</dict>
</plist>
PLIST

encode() { local s="$1"; s="${s//'%'/'%25'}"; s="${s//$'\r'/'%0D'}"; s="${s//$'\n'/'%0A'}"; printf '%s' "$s"; }
errors_in() { grep -E "error:|Error Domain|FAILED|ITMS-|not found|No profiles|No signing" "$1" | sort -u | head -25; }

export_upload() {  # $1 = log file
  rm -rf "$EXPORT_DIR"
  xcodebuild -exportArchive -archivePath "$ARCHIVE" -exportOptionsPlist "$EXPORT_OPTS" \
    -exportPath "$EXPORT_DIR" "${AUTH[@]}" > "$1" 2>&1
  local rc=$?
  cat "$1"
  [ $rc -eq 0 ] && ! grep -q "EXPORT FAILED" "$1"
}

done_ok() {
  echo "::notice title=Uploaded to TestFlight::Build $BUILD_NUMBER of $BUNDLE_ID is uploaded. It shows up in TestFlight after Apple finishes processing, usually 5 to 30 minutes."
  exit 0
}

echo "::group::Plan A: unsigned archive"
ci/archive.sh || exit 1
echo "::endgroup::"
echo "::group::Plan A: sign with the cloud-managed certificate and upload"
if export_upload export-a.log; then echo "::endgroup::"; done_ok; fi
echo "::endgroup::"
plan_a=$(errors_in export-a.log)
echo "::warning title=Plan A failed, trying plan B::$(encode "$plan_a")"

echo "::group::Plan B: archive signed for development"
rm -rf "$ARCHIVE"
xcodebuild -project Bridge.xcodeproj -scheme Bridge -configuration Release \
  -destination 'generic/platform=iOS' -archivePath "$ARCHIVE" archive \
  DEVELOPMENT_TEAM="$TEAM_ID" PRODUCT_BUNDLE_IDENTIFIER="$BUNDLE_ID" \
  CODE_SIGN_STYLE=Automatic CURRENT_PROJECT_VERSION="$BUILD_NUMBER" \
  "${AUTH[@]}" > archive-b.log 2>&1
archive_rc=$?
echo "::endgroup::"
if [ $archive_rc -eq 0 ]; then
  echo "::group::Plan B: export and upload"
  if export_upload export-b.log; then echo "::endgroup::"; done_ok; fi
  echo "::endgroup::"
  plan_b=$(errors_in export-b.log)
else
  tail -40 archive-b.log
  plan_b=$(errors_in archive-b.log)
fi

hint="Check: the API key has the Admin role; an app record with bundle id $BUNDLE_ID exists in App Store Connect; APPLE_TEAM_ID matches the key's team; build $BUILD_NUMBER is higher than any earlier upload."
if grep -qi "no devices" archive-b.log 2>/dev/null; then
  hint="$hint Plan B needs one registered device: add your iPhone's UDID under Certificates, Identifiers and Profiles, Devices."
fi
echo "::error title=TestFlight upload failed::$(encode "Plan A (cloud signing): $plan_a

Plan B (development-signed archive): $plan_b

$hint")"
exit 1
