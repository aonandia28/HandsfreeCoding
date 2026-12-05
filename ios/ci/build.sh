#!/usr/bin/env bash
# Build for the iOS Simulator without signing. Compiler errors become GitHub
# annotations so they show on the commit's checks.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
xcodegen generate || exit 1
LOG=build.log
xcodebuild -project Bridge.xcodeproj -scheme Bridge -configuration Debug \
  -sdk iphonesimulator -destination 'generic/platform=iOS Simulator' \
  CODE_SIGNING_ALLOWED=NO build > "$LOG" 2>&1
status=$?
root="${GITHUB_WORKSPACE:-$(git rev-parse --show-toplevel)}/"
grep -E "^/[^:]+:[0-9]+(:[0-9]+)?: (error|warning): " "$LOG" | sed "s#^$root##" | sort -u > diagnostics.txt || true

encode() { local s="$1"; s="${s//'%'/'%25'}"; s="${s//$'\r'/'%0D'}"; s="${s//$'\n'/'%0A'}"; printf '%s' "$s"; }

grep ": error: " diagnostics.txt | head -40 | while IFS= read -r line; do
  file=${line%%:*}; rest=${line#*:}; ln=${rest%%:*}
  msg=${line#*: error: }
  echo "::error file=ios/${file#ios/},line=$ln::$(encode "$msg")"
done

warnings=$(grep ": warning: " diagnostics.txt | grep -v "deprecated" | head -40)
if [ -n "$warnings" ]; then
  echo "::notice title=Swift warnings::$(encode "$warnings")"
fi

if [ $status -ne 0 ]; then
  errs=$(grep ": error: " diagnostics.txt | head -80)
  [ -z "$errs" ] && errs=$(grep -E "error|failed|FAILED" "$LOG" | tail -40)
  [ -z "$errs" ] && errs=$(tail -40 "$LOG")
  echo "::error title=xcodebuild failed::$(encode "$errs")"
  echo "---- last 60 log lines ----"; tail -60 "$LOG"
else
  echo "BUILD SUCCEEDED ($(grep -c ': warning: ' diagnostics.txt || true) warnings)"
fi
exit $status
