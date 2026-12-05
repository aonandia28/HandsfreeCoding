#!/usr/bin/env bash
# Unit tests + an end-to-end UI test in the iOS Simulator against the real Python
# daemon running on this runner. Failures become GitHub annotations.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$(cd .. && pwd)"
TMP="${RUNNER_TEMP:-/tmp}"

encode() { local s="$1"; s="${s//'%'/'%25'}"; s="${s//$'\r'/'%0D'}"; s="${s//$'\n'/'%0A'}"; printf '%s' "$s"; }

xcodegen generate || exit 1

# --- start the real daemon on localhost:8765 with a known token
python3 -m venv "$TMP/ccvb-venv" && "$TMP/ccvb-venv/bin/pip" install -q "$ROOT/bridge" || exit 1
export CCVB_CONFIG_DIR="$TMP/ccvb-config" CCVB_STATE_DIR="$TMP/ccvb-state" CCVB_SOCKET="$TMP/ccvb.sock"
mkdir -p "$CCVB_CONFIG_DIR"
printf '[server]\ntoken = "ci-token"\nport = 8765\n' > "$CCVB_CONFIG_DIR/config.toml"
"$TMP/ccvb-venv/bin/ccvb" run > daemon.log 2>&1 &
DAEMON=$!
trap 'kill $DAEMON 2>/dev/null' EXIT
for _ in $(seq 1 40); do curl -sf http://127.0.0.1:8765/v1/health >/dev/null && break; sleep 0.5; done
if ! "$TMP/ccvb-venv/bin/ccvb" ping "hello from ci"; then
  echo "::error title=daemon didn't start::$(encode "$(tail -30 daemon.log)")"
  exit 1
fi

# --- pick an available iPhone simulator
DEST=$(xcrun simctl list devices available -j | python3 -c '
import json, sys
devs = json.load(sys.stdin)["devices"]
best = None
for runtime, items in devs.items():
    if "iOS" not in runtime:
        continue
    for d in items:
        if d.get("isAvailable") and d["name"].startswith("iPhone"):
            best = d["udid"]
print(best or "")')
if [ -z "$DEST" ]; then echo "::error::No iPhone simulator available"; exit 1; fi
echo "Simulator: $DEST"

xcodebuild test -project Bridge.xcodeproj -scheme Bridge -destination "id=$DEST" \
  CODE_SIGNING_ALLOWED=NO > test.log 2>&1
status=$?

results=$(grep -E "Test Case '.*' (passed|failed)" test.log | sed -E "s/^.*Test Case '-\[([^]]+)\]' (passed|failed).*/\2 \1/" | sort -u)
echo "$results"
[ -n "$results" ] && echo "::notice title=iOS tests::$(encode "$results")"

root="${GITHUB_WORKSPACE:-$ROOT}/"
grep -E "^/[^:]+:[0-9]+: error: " test.log | sed "s#^$root##" | sort -u | head -20 | while IFS= read -r line; do
  file=${line%%:*}; rest=${line#*:}; ln=${rest%%:*}; msg=${line#*: error: }
  echo "::error file=$file,line=$ln::$(encode "$msg")"
done
if [ $status -ne 0 ]; then
  errs=$(grep -E "error:|Failing tests|failed|Testing cancelled|xcodebuild: error" test.log | sort -u | head -60)
  [ -z "$errs" ] && errs=$(tail -40 test.log)
  echo "::error title=xcodebuild test failed::$(encode "$errs")"
  echo "---- daemon log ----"; tail -30 daemon.log
  echo "---- last 80 test log lines ----"; tail -80 test.log
fi
exit $status
