"""Runs the YAML scenarios in tests/scenarios/<filter>/*.yml against the filters.

Scenario format:
  description: what is being tested
  input: {named arguments of the filter}
  expect:
    <result key>: exact expected value
    errors_contain: [text that must appear in errors]
    warnings_contain: [text that must appear in warnings]
    no_errors: true

Usage: python3 -I tests/test_scenarios.py
"""

import glob
import importlib.util
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.abspath(__file__))
PLUGINS = os.path.join(ROOT, "..", "filter_plugins")

FILTERS = {
    "prune": ("k0s_prune.py", "k0s_prune_plan"),
    "mesh_leave": ("k0s_mesh.py", "k0s_mesh_leave"),
    "mesh_enter": ("k0s_mesh.py", "k0s_mesh_enter"),
}


def load(module_file, name):
    spec = importlib.util.spec_from_file_location(module_file[:-3], os.path.join(PLUGINS, module_file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, name)


def check(result, expect):
    problems = []
    for key, want in expect.items():
        if key in ("errors_contain", "warnings_contain"):
            field = key.split("_")[0]
            text = "\n".join(result.get(field, []))
            problems += ["%s without the text %r: %r" % (field, w, text) for w in want if w not in text]
        elif key == "no_errors":
            if want and result.get("errors"):
                problems.append("unexpected errors: %r" % result["errors"])
        elif result.get(key) != want:
            problems.append("%s: expected %r, got %r" % (key, want, result.get(key)))
    return problems


def main():
    failures = 0
    total = 0
    for directory, (module_file, name) in sorted(FILTERS.items()):
        func = load(module_file, name)
        for path in sorted(glob.glob(os.path.join(ROOT, "scenarios", directory, "*.yml"))):
            total += 1
            with open(path) as fh:
                case = yaml.safe_load(fh)
            label = "%s/%s" % (directory, os.path.basename(path)[:-4])
            problems = check(func(**case["input"]), case["expect"])
            if problems:
                failures += 1
                print("FAIL  %s: %s" % (label, case.get("description", "")))
                for p in problems:
                    print("      " + p)
            else:
                print("ok    %s" % label)
    print("\n%d ok, %d failed" % (total - failures, failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
