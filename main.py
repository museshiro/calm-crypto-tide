# SPDX-License-Identifier: MIT
"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json.

Runs offline with no secrets. The live bot is bot.py and runs outside
the sandbox on the entrant's own machine.
"""

import shutil
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    source = here / "PREDICTED.json"
    if not source.exists():
        source = Path("/bot/PREDICTED.json")
    output_dir = Path("/output")
    if not output_dir.is_dir():
        # Local dry run outside the sandbox: nothing to copy into.
        print("no /output directory; skipping copy")
        return 0
    shutil.copyfile(source, output_dir / "PREDICTED.json")
    print("copied PREDICTED.json to /output/PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
