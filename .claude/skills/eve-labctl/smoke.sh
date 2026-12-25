#!/usr/bin/env bash
# Check labctl without changing anything on EVE-NG.
#   default:       tests, then `scenario plan --offline` for every scenario. No network.
#   --live [LAB]:  also read-only EVE calls: doctor, lab list, live plans, and node/network lists for LAB.
set -u
cd "$(dirname "$0")/../../.."
VENV=${LABCTL_VENV:-$HOME/.venvs/labctl}
L="$VENV/bin/labctl"
fail=0
step() { printf '\n== %s\n' "$*"; }
run()  { "$@"; rc=$?; [ $rc -eq 0 ] || { echo "FAILED ($rc): $*"; fail=1; }; }

step "tests"
run "$VENV/bin/python" -m pytest -q

# Offline plans use the example site, so they work before this machine is set up.
for f in scenarios/*.yaml; do
  step "plan --offline $f"
  run env LABCTL_SITE="$PWD/sites/example.yaml" "$L" scenario plan "$f" --offline
done

if [ "${1:-}" = "--live" ]; then
  step "doctor";   run "$L" doctor
  step "lab list"; run "$L" lab list
  for f in scenarios/*.yaml; do step "plan $f"; run "$L" scenario plan "$f"; done
  if [ -n "${2:-}" ]; then
    step "node list $2";    run "$L" node list --lab "$2"
    step "network list $2"; run "$L" network list --lab "$2"
  fi
fi

step "result"
[ $fail -eq 0 ] && echo "SMOKE OK" || echo "SMOKE FAILED"
exit $fail
