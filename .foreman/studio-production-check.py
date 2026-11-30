"""Read the Studio's production receipt from the Foreman host, without credentials."""

import json
import re
import sys
from urllib.request import urlopen


def main(commit: str) -> int:
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        print("Expected a full commit SHA.", file=sys.stderr)
        return 3
    try:
        with urlopen(f"http://127.0.0.1:8790/production/{commit}", timeout=5) as answer:
            receipt = json.load(answer)
        status, sha = receipt["status"], receipt["sha"]
    except (OSError, ValueError, KeyError, TypeError):
        print("The Studio production receipt could not be read.")
        return 3
    if status == "deployed":
        print(f"The Studio runs verified receiver {sha}, which contains {commit}.")
        return 0
    print(f"The Studio reports {status} for {commit}.")
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
