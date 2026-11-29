"""CLI: python -m cgroup_reconciler snapshot.json"""
from __future__ import annotations

import json
import sys

from . import reconcile_snapshot


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        sys.stderr.write("usage: python -m cgroup_reconciler <snapshot.json>\n")
        return 2
    with open(argv[0], "r", encoding="utf-8") as handle:
        snapshot = json.load(handle)
    report = reconcile_snapshot(snapshot)
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
