"""Confirm ancestry using the public GitHub API from the Foreman host."""

import json
import re
import sys
from time import sleep
from urllib.error import URLError
from urllib.request import urlopen


def main(commit: str) -> int:
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        print("Expected a full commit SHA", file=sys.stderr)
        return 3

    url = f"https://api.github.com/repos/bookout-labs/tools/compare/{commit}...main"
    for attempt in range(3):
        try:
            with urlopen(url, timeout=15) as response:
                status = json.load(response)["status"]
            print(f"GitHub reports main as {status} relative to {commit}")
            if status in ("ahead", "identical"):
                return 0
        except (URLError, OSError, ValueError, TypeError, KeyError) as error:
            print(f"Could not confirm {commit} on main: {error}", file=sys.stderr)
        if attempt < 2:
            sleep(2 * (attempt + 1))
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
