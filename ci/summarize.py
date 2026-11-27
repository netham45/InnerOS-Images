#!/usr/bin/env python3
"""Write an Actions summary even when provisioning failed before reporting."""

import json
import sys
from pathlib import Path


def main():
    path = Path(sys.argv[1])
    if not path.is_file():
        print("### VM test did not produce a report\n")
        print("Inspect the job steps and available serial logs for the failure.")
        return
    report = json.loads(path.read_text())
    print(f"### {report['profile']}: {report['status']}\n")
    print(f"Acceleration: `{report.get('accelerator', 'not started')}`. "
          f"Guest memory: {report.get('memory_mib', '?')} MiB.\n")
    print("| Stage | Result | Seconds |")
    print("| --- | --- | ---: |")
    for stage in report.get("stages", []):
        print(f"| {stage['name']} | {stage['status']} | {stage['seconds']:.1f} |")
    if report.get("error"):
        print("\n```text")
        print(report["error"].replace("```", "'''"))
        print("```")
    print("\nThe test boots the three-drive provisioner, inspects the resulting "
          "filesystem, then boots the installed system to a systemd target. "
          "It does not validate PS5 hardware or graphical acceleration.")


if __name__ == "__main__":
    main()
