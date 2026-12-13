#!/usr/bin/env bash
# Runs the preflight against each inventory in tests/cases and checks the result.
#
# Header of each case (comments at the top of the file):
#   # expect: pass                     must finish without error and with changed=0 in the recap
#   # expect: fail <text>              must fail with <text> in the output
#   # expect-output: <text>            the output must contain <text>
#   # tags: <tags>                     default: preflight_inventory (touches no host)
#   # extra: <args>                    extra ansible-playbook arguments (no quoting)
#   # extra-json: <json>               extra variables as JSON, passed in a single -e
#   # local-os: true                   accept this machine's OS as supported
# A <case>.state.yml file next to it becomes the mesh state file.
#
# Before the inventories, it runs the filters' YAML scenarios (tests/scenarios)
# and the unit tests (tests/test_mesh_filters.py).
#
# Usage: tests/run.sh [name-filter]
set -uo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
export ANSIBLE_CONFIG="$repo/ansible.cfg"
export ANSIBLE_NOCOLOR=1
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

empty_state="$tmp/empty-state.yml"
echo 'mesh_peers: {}' > "$empty_state"

local_os_json=""
local_os() {
  if [[ -z "$local_os_json" ]]; then
    local facts
    facts="$(ansible localhost -c local -m ansible.builtin.setup -a 'gather_subset=min' -o 2>/dev/null)"
    local_os_json="$(python3 -c '
import json, sys
raw = sys.stdin.read()
f = json.loads(raw[raw.index("{"):])["ansible_facts"]
print(json.dumps({
    "k0s_supported_distributions": [f["ansible_distribution"]],
    "k0s_supported_releases": [f["ansible_distribution_version"]],
}, separators=(",", ":")))' <<<"$facts")"
  fi
  echo "$local_os_json"
}

# Python filters: YAML scenarios (tests/scenarios) and unit tests.
py_fail=0
echo "== filter YAML scenarios"
python3 -I "$repo/tests/test_scenarios.py" | grep -E '^(FAIL|      |[0-9]+ ok)' || true
python3 -I "$repo/tests/test_scenarios.py" >/dev/null || py_fail=1
echo "== mesh filter unit tests"
python3 -I "$repo/tests/test_mesh_filters.py" >/dev/null 2>&1 || { py_fail=1; echo "FAIL  test_mesh_filters.py"; }
echo "== inventories (tests/cases)"

pass=0
fail=0
for case in "$repo"/tests/cases/*.yml; do
  [[ "$case" == *.state.yml ]] && continue
  name="$(basename "$case" .yml)"
  [[ -n "${1:-}" && "$name" != *"$1"* ]] && continue

  header() { sed -n "s/^# $1: //p" "$case" | head -1; }
  expect="$(header expect)"
  expect_output="$(header expect-output)"
  tags="$(header tags)"; tags="${tags:-preflight_inventory}"
  read -ra extra <<<"$(header extra)"
  state="${case%.yml}.state.yml"; [[ -f "$state" ]] || state="$empty_state"

  inv="$tmp/$name"
  mkdir -p "$inv"
  cp -r "$repo/inventory/group_vars" "$inv/"
  cp "$case" "$inv/hosts.yml"

  args=(-i "$inv/hosts.yml" "$repo/playbooks/site.yml" --tags "$tags" -e "mesh_state_file=$state")
  [[ "$(header local-os)" == "true" ]] && args+=(-e "$(local_os)")
  extra_json="$(header extra-json)"
  [[ -n "$extra_json" ]] && args+=(-e "$extra_json")
  output="$(ansible-playbook "${args[@]}" "${extra[@]}" 2>&1)"
  rc=$?

  ok=true
  reason=""
  if [[ "$expect" == pass ]]; then
    if [[ $rc -ne 0 ]]; then
      ok=false; reason="expected success, rc=$rc"
    elif grep -qE 'changed=[1-9]' <<<"$output"; then
      # The preflight changes nothing: changed > 0 would break the rule that a
      # second run changes nothing.
      ok=false; reason="recap with changed > 0: $(grep -E 'changed=[1-9]' <<<"$output" | tr -s ' ' | tr '\n' ';')"
    fi
  else
    want="${expect#fail }"
    if [[ $rc -eq 0 ]]; then
      ok=false; reason="expected a failure"
    elif [[ "$output" != *"$want"* ]]; then
      ok=false; reason="failed, but without the text: $want"
    fi
  fi
  if $ok && [[ -n "$expect_output" && "$output" != *"$expect_output"* ]]; then
    ok=false; reason="output without the text: $expect_output"
  fi

  if $ok; then
    pass=$((pass + 1)); echo "ok    $name"
  else
    fail=$((fail + 1)); echo "FAIL  $name: $reason"
    echo "$output" | tail -25 | sed 's/^/      /'
  fi
done

echo
echo "$pass ok, $fail failed"
[[ $fail -eq 0 && $py_fail -eq 0 ]]
