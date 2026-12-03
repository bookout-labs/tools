"""Confirm ancestry using the public GitHub API from the Foreman host."""

import json
import os
import re
import sys
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def main(commit: str) -> int:
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        print("Expected a full commit SHA", file=sys.stderr)
        return 3

    url = f"https://api.github.com/repos/bookout-labs/tools/compare/{commit}...main"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if token:
        if not (token.isascii() and token.isprintable()):
            print("Invalid GitHub token in the environment", file=sys.stderr)
            return 3
        if token := token.strip():
            headers["Authorization"] = f"Bearer {token}"
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers=headers), timeout=15) as response:
                status = json.load(response)["status"]
            print(f"GitHub reports main as {status} relative to {commit}")
            if status in ("ahead", "identical"):
                return 0
        except HTTPError as error:
            if error.code in (403, 429) and (
                error.headers.get("X-RateLimit-Remaining") == "0" or error.code == 429
            ):
                print(
                    f"GitHub API rate limit hit while confirming {commit}: HTTP {error.code}",
                    file=sys.stderr,
                )
            else:
                print(f"Could not confirm {commit} on main: {error}", file=sys.stderr)
        except (URLError, OSError, ValueError, TypeError, KeyError) as error:
            print(f"Could not confirm {commit} on main: {error}", file=sys.stderr)
        if attempt < 2:
            sleep(2 * (attempt + 1))
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
