#!/usr/bin/env python3
"""Create the read-only input drive without root, loop devices, or mount privileges."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "provisioner/runtime"))
from config import ConfigError, load_config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="provision.json")
    parser.add_argument("output", type=Path, help="new config.img (must not exist)")
    parser.add_argument("--size-mib", type=int, default=32)
    args = parser.parse_args()
    if not 16 <= args.size_mib <= 1024:
        parser.error("--size-mib must be between 16 and 1024")
    try:
        config = load_config(args.config.read_bytes())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="inneros-config-") as directory:
            path = Path(directory) / "provision.json"
            path.write_text(json.dumps(config, indent=2) + "\n")
            path.chmod(0o600)
            with args.output.open("xb") as output:
                output.truncate(args.size_mib * 1024 * 1024)
            args.output.chmod(0o600)
            try:
                subprocess.run([
                    "mkfs.ext4", "-q", "-F", "-L", "INNEROS_CONFIG", "-m", "0",
                    "-d", directory, str(args.output.resolve()),
                ], check=True)
            except BaseException:
                args.output.unlink(missing_ok=True)
                raise
        print(f"Created {args.output} for {config['profile']}; attach read-only.")
        return 0
    except (ConfigError, OSError, subprocess.CalledProcessError) as exc:
        print(f"make-config: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
