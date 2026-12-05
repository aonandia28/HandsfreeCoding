#!/usr/bin/env bash
# Archive, sign (Xcode cloud-managed signing via an App Store Connect API key) and
# upload to TestFlight. Needs: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8, TEAM_ID,
# BUNDLE_ID, BUILD_NUMBER. No Mac, certificates or provisioning profiles required.
set -euo pipefail
cd "$(dirname "$0")/.."
xcodegen generate

KEY_PATH="${RUNNER_TEMP:-/tmp}/AuthKey_${ASC_KEY_ID}.p8"
if [[ "$ASC_KEY_P8" == *"BEGIN PRIVATE KEY"* ]]; then
  printf '%s\n' "$ASC_KEY_P8" > "$KEY_PATH"
else
  printf '%s' "$ASC_KEY_P8" | base64 --decode > "$KEY_PATH"
fi
AUTH=(-allowProvisioningUpdates -authenticationKeyPath "$KEY_PATH"
      -authenticationKeyID "$ASC_KEY_ID" -authenticationKeyIssuerID "$ASC_ISSUER_ID")
ARCHIVE="${RUNNER_TEMP:-/tmp}/Bridge.xcarchive"
EXPORT_OPTS="${RUNNER_TEMP:-/tmp}/ExportOptions.plist"

xcodebuild -project Bridge.xcodeproj -scheme Bridge -configuration Release \
  -destination 'generic/platform=iOS' -archivePath "$ARCHIVE" archive \
  DEVELOPMENT_TEAM="$TEAM_ID" PRODUCT_BUNDLE_IDENTIFIER="$BUNDLE_ID" \
  CODE_SIGN_STYLE=Automatic CURRENT_PROJECT_VERSION="$BUILD_NUMBER" \
  "${AUTH[@]}"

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

xcodebuild -exportArchive -archivePath "$ARCHIVE" -exportOptionsPlist "$EXPORT_OPTS" \
  -exportPath "${RUNNER_TEMP:-/tmp}/export" "${AUTH[@]}"
echo "Uploaded build $BUILD_NUMBER. It shows up in TestFlight after Apple finishes processing (5 to 30 minutes)."
