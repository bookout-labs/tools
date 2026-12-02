"""Replay the suite's recorded gh fixtures at the HTTP boundary.

The captures contain gh's projected JSON and flattened command fields. Reconstruct
GitHub's response envelope while the caller exercises the same repository data.
New transport tests use native HTTP fixtures.
"""

import json
import re
import subprocess
from contextlib import contextmanager
from functools import wraps
from unittest.mock import Mock, patch
from urllib.parse import unquote

import httpx


def command_for(method, path, payload):
    if path == "graphql":
        query, variables = payload["query"], payload["variables"]
        name = query.split()[1].partition("(")[0]
        owner, repo = variables.get("owner"), variables.get("name")
        if name in ("pullRequestByNumber", "pullRequestForBranch"):
            fields = "number,state,headRefOid,headRefName,baseRefName,baseRefOid,isCrossRepository,autoMergeRequest"
            if name == "pullRequestForBranch" and " body" in query:
                fields += ",body"
            return [
                "gh",
                "pr",
                "view",
                "--repo",
                f"{owner}/{repo}",
                "--json",
                fields,
                "--",
                str(variables.get("number", variables.get("branch"))),
            ], ()
        mutations = {"enablePullRequestAutoMerge", "dequeuePullRequest"}
        if name in mutations:
            query = query.replace(f"mutation {name}", "mutation")
            query = " ".join(query.split())
            return [
                "gh",
                "api",
                path,
                "-f",
                f"query={query}",
                *(item for k, v in variables.items() for item in ("-f", f"{k}={v}")),
            ], ()
        projections = {
            "mergeQueueSnapshot": ("repository", "pullRequest"),
            "queuedPullRequest": ("repository", "pullRequest"),
            "smokePullRequests": ("repository", "pullRequests"),
            "smokeClosingIssues": (
                "repository",
                "pullRequest",
                "closingIssuesReferences",
            ),
        }
        projection = projections[name]
        if name == "mergeQueueSnapshot":
            args = ["-f", f"query={query}"]
        elif name == "queuedPullRequest":
            args = ["-f", f"query={query.replace('query queuedPullRequest', 'query')}"]
        else:
            args = [
                "-f",
                f"owner={owner}",
                "-f",
                f"name={repo}",
                "-f",
                f"query={query.replace(f'query {name}', 'query')}",
            ]
            variables = {
                k: v for k, v in variables.items() if k not in ("owner", "name")
            }
        cursor = variables.get("endCursor")
        args.extend(
            item
            for k, v in variables.items()
            if k != "endCursor"
            for item in ("-F" if isinstance(v, int) else "-f", f"{k}={v}")
        )
        args.extend(("--jq", ".data." + ".".join(projection)))
        if cursor:
            args.extend(("-f", f"endCursor={cursor}"))
        return ["gh", "api", path, *args], projection

    match = re.fullmatch(r"repos/([^/]+/[^/]+)(.*)", path)
    repo, endpoint = match.groups() if match else ("", "")
    if method == "GET" and endpoint.startswith("/actions/variables?"):
        return ["gh", "variable", "list", "--repo", repo, "--json", "name,value"], ()
    if method == "GET" and endpoint == "":
        if not repo:
            return ["gh", "api", path], ()
        return ["gh", "repo", "view", repo, "--json", "defaultBranchRef"], ()
    if method == "POST" and endpoint == "/pulls":
        return [
            "gh",
            "pr",
            "create",
            "--repo",
            repo,
            "--base",
            payload["base"],
            "--head",
            payload["head"],
            "--title",
            payload["title"],
            "--body",
            payload["body"],
        ], ()
    if re.match(r"/issues/\d+/labels", endpoint) and method in ("POST", "DELETE"):
        number = endpoint.split("/")[2]
        flag, names = (
            ("--add-label", ",".join(payload["labels"]))
            if method == "POST"
            else ("--remove-label", unquote(endpoint.split("/", 4)[4]))
        )
        return ["gh", "issue", "edit", number, "--repo", repo, flag, names], ()

    argv = ["gh", "api", path]
    if method == "GET":
        if any(
            segment in endpoint
            for segment in (
                "?per_page=",
                "?state=all",
                "/dependencies/",
                "/check-runs?",
                "/statuses?",
                "/reviews",
                "/sub_issues",
            )
        ) and (
            not endpoint.endswith("/parent")
            and not re.search(r"/reviews/\d+$", endpoint)
        ):
            argv.extend(("--paginate", "--slurp"))
    else:
        argv.extend(("--method", method))
        if "comments" in (payload or {}) and endpoint.endswith("/reviews"):
            argv.extend(("-H", "X-GitHub-Api-Version: 2022-11-28", "--input", "-"))
        else:
            for name, value in (payload or {}).items():
                if isinstance(value, list):
                    argv.extend(
                        item for entry in value for item in ("-f", f"{name}[]={entry}")
                    )
                else:
                    argv.extend(
                        ("-F" if isinstance(value, int) else "-f", f"{name}={value}")
                    )
    return argv, ()


class GitHubFixture:
    def __init__(self, fake):
        self.fake = fake
        self.pages = {}

    def send(self, method, path, *, json=None, headers=None):
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        request = httpx.Request(
            method,
            "https://api.github.com/" + path.lstrip("/"),
            json=json,
            headers=headers,
        )
        if path in self.pages:
            return self.pages.pop(path)(request)

        argv, projection = command_for(method, path, json)
        try:
            result = self.fake(
                argv,
                env={"GH_TOKEN": token} if token else None,
                timeout=30,
                input=encode(json) if "--input" in argv else None,
            )
        except subprocess.TimeoutExpired:
            raise httpx.ReadTimeout("fixture timeout", request=request) from None
        except OSError:
            raise httpx.ConnectError("fixture offline", request=request) from None

        if result.returncode:
            detail = result.stderr.strip()
            if "timed out" in detail.lower():
                raise httpx.ReadTimeout("fixture timeout", request=request)
            if "no pull requests found for branch" in detail:
                return httpx.Response(
                    200,
                    request=request,
                    json={"data": {"repository": {"pullRequests": {"nodes": []}}}},
                )
            match = re.search(r"(?:HTTP |status code: )(\d{3})", detail)
            status = (
                int(match[1])
                if match
                else result.returncode
                if result.returncode >= 400
                else 400
            )
            headers = {"Content-Type": "text/html"} if "<html" in detail.lower() else {}
            if "rate limit" in detail.lower():
                headers["X-RateLimit-Remaining"] = "0"
                status = 403
            return httpx.Response(
                status,
                request=request,
                text=detail or "Fixture request failed.",
                headers=headers,
            )

        try:
            body = decode(result.stdout)
        except ValueError:
            if result.stdout or not (
                path == "graphql" and json["query"].startswith("mutation")
            ):
                return httpx.Response(200, request=request, text=result.stdout)
            body = {}
        if path == "graphql":
            if argv[1:3] == ["pr", "view"] and (body is None or isinstance(body, dict)):
                variables = json["variables"]
                if "branch" in variables:
                    nodes = (
                        []
                        if body is None
                        else [
                            {
                                **body,
                                "body": body.get("body", ""),
                                "headRepositoryOwner": {"login": variables["owner"]},
                            }
                        ]
                    )
                    body = {"repository": {"pullRequests": {"nodes": nodes}}}
                else:
                    body = {"repository": {"pullRequest": body}}
            for key in reversed(projection):
                body = {key: body}
            return httpx.Response(200, request=request, json={"data": body})

        if argv[1:3] == ["variable", "list"]:
            body = {"variables": body}
        elif argv[1:3] == ["repo", "view"] and "defaultBranchRef" in body:
            body = {"default_branch": body["defaultBranchRef"]["name"]}
        if "--slurp" in argv and isinstance(body, list):
            pages = iter(body or [[]])
            return self.page(request, next(pages), pages, path, 2)
        return httpx.Response(200, request=request, json=body)

    def page(self, request, body, pages, path, number):
        headers = {}
        if (next_body := next(pages, None)) is not None:
            target = f"{path}{'&' if '?' in path else '?'}page={number}"
            self.pages[target] = lambda req: self.page(
                req, next_body, pages, path, number + 1
            )
            headers["Link"] = f'<https://api.github.com/{target}>; rel="next"'
        return httpx.Response(200, request=request, headers=headers, json=body)


encode, decode = json.dumps, json.loads


class patch_github:
    def __init__(self, **options):
        self.fake = Mock(**options)

    def __enter__(self):
        self.controls = self.transport(self.fake)
        self.controls.__enter__()
        return self.fake

    def __exit__(self, *args):
        return self.controls.__exit__(*args)

    def __call__(self, test):
        @wraps(test)
        def tested(*args, **kwargs):
            with patch_github() as fake:
                return test(*args, fake, **kwargs)

        return tested

    @staticmethod
    @contextmanager
    def transport(fake):
        fixture = GitHubFixture(fake)
        with (
            patch("foreman.github_http.client.request", side_effect=fixture.send),
            patch("foreman.github_http.sleep"),
        ):
            yield


@contextmanager
def projected_github(repo, **options):
    """Replay tests that supplied gh's output after projection."""
    reply = Mock(**options)

    def run(argv, **kwargs):
        result = reply(repo, argv)
        return subprocess.CompletedProcess(argv, 0, result, "")

    with (
        patch_github.transport(run),
        patch("foreman.github.credentials.token", return_value="fixture"),
    ):
        yield reply
