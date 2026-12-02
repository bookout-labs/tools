"""Studio-owned, repository-scoped GitHub App credentials."""

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from threading import Lock
import time
from typing import TypeVar

import jwt
from pydantic import BaseModel, SecretStr, ValidationError

from foreman.github_http import COMMAND_TIMEOUT as COMMAND_TIMEOUT
from foreman.github_http import CommandFailed, request, retry_read


class CredentialFailure(RuntimeError):
    """Authentication stopped before any personal-account fallback, with the HTTP status GitHub answered, if any."""

    def __init__(
        self, message: str, status: int | None = None, *, rate_limited: bool = False
    ):
        super().__init__(message)
        self.status, self.rate_limited = status, rate_limited


class NotInstalled(CredentialFailure):
    """GitHub reports no installation of the App on the repository."""


class Unanswered(CredentialFailure):
    """GitHub gave no usable answer to the App's token request. The host's key and settings may be fine."""


TOKEN_MARGIN = COMMAND_TIMEOUT + 30
_WAKE_TOKEN = "FOREMAN_WAKE_TOKEN"
UNAVAILABLE = "App credential unavailable. Check Studio connectivity and key configuration, then resume."


def failure(status: int, rate_limited: bool = False) -> str:
    kinds = {
        401: "unauthorized",
        403: "permission denied",
        404: "installation or repository scope denied",
        422: "installation or repository scope denied",
        429: "rate limit",
    }
    kind = "rate limit" if rate_limited and status in {403, 429} else kinds.get(status)
    return (
        UNAVAILABLE
        if kind is None
        else f"App credentials: {kind}. Restore App access, then resume the same run."
    )


class Subscription(BaseModel):
    """The events the App's installation on a repository is subscribed to and the level of each permission it grants, as
    GitHub reports them."""

    events: frozenset[str] = frozenset()
    permissions: dict[str, str] = {}


class _Installation(Subscription):
    id: int


class _Token(BaseModel):
    token: SecretStr
    expires_at: datetime


class _WakeToken(_Token):
    repo: str


@dataclass
class _Entry:
    lock: Lock = field(default_factory=Lock)
    token: _Token | None = None


class AppCredentials:
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[tuple[str, str, str], _Entry] = {}

    @property
    def configured(self) -> bool:
        return bool(os.environ.get("FOREMAN_APP_ID"))

    def known_values(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(
                entry.token.token.get_secret_value()
                for entry in self._entries.values()
                if entry.token
            )

    def invalidate(self) -> None:
        with self._lock:
            self._entries.clear()

    def environment(self, repo: str) -> dict[str, str] | None:
        token = self.token(repo)
        return command_environment(token) if token is not None else None

    def token(self, repo: str) -> str | None:
        token = self._token(repo)
        return token.token.get_secret_value() if token is not None else None

    def wake_environment(self, repo: str) -> dict[str, str]:
        token = self._token(repo)
        if token is None:
            return {}
        return {
            _WAKE_TOKEN: json.dumps(
                {
                    "repo": repo,
                    "token": token.token.get_secret_value(),
                    "expires_at": token.expires_at.isoformat(),
                }
            )
        }

    def take_wake_token(self, repo: str) -> None:
        """Move the receiver's credential into the wake's cache before any child can inherit it."""
        raw = os.environ.pop(_WAKE_TOKEN, None)
        if raw is None:
            return
        try:
            token = _WakeToken.model_validate_json(raw)
        except ValidationError:
            return
        if token.repo.lower() == repo.lower() and (app := self._app(repo)) is not None:
            entry = self._entry(app, repo)
            with entry.lock:
                entry.token = token

    def _entry(self, app: tuple[str, str], repo: str) -> _Entry:
        with self._lock:
            return self._entries.setdefault((*app, repo.lower()), _Entry())

    def _token(self, repo: str) -> _Token | None:
        if (app := self._app(repo)) is None:
            return None
        entry = self._entry(app, repo)
        with entry.lock:
            token = entry.token
            if (
                token is None
                or token.expires_at.timestamp() <= time.time() + TOKEN_MARGIN
            ):
                signed = _signed(*app)
                path = (
                    f"app/installations/{_installation(repo, signed).id}/access_tokens"
                )
                token = _authenticated(
                    _Token, "POST", path, signed, {"repositories": [repo.split("/")[1]]}
                )
                if token.expires_at.timestamp() <= time.time() + TOKEN_MARGIN:
                    raise CredentialFailure(
                        "App returned an expired credential. Restore App access and resume."
                    )
                entry.token = token
        return token

    def subscription(self, repo: str) -> Subscription | None:
        """The App's installation on the repository as GitHub reports it now, or None on a host that has no App."""
        if (app := self._app(repo)) is None:
            return None
        installation = _installation(repo, _signed(*app))
        return Subscription(
            events=installation.events, permissions=installation.permissions
        )

    def _app(self, repo: str) -> tuple[str, str] | None:
        """The App's id and key path, or None on a host that has no App."""
        if not self.configured:
            return None
        if not (app := os.environ.get("FOREMAN_APP_ID", "")).isdecimal():
            raise CredentialFailure("Configure FOREMAN_APP_ID, then resume.")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise CredentialFailure(
                "App credentials require an authorized OWNER/NAME repository."
            )
        return app, os.environ.get(
            "FOREMAN_APP_KEY_PATH", "~/.config/bookout-foreman/app.pem"
        )


def _signed(app: str, key_path: str) -> str:
    """A JWT for the App itself, signed with its private key."""
    try:
        key = Path(key_path).expanduser()
        if key.stat().st_mode & 0o077:
            raise CredentialFailure(
                "App key must have owner-only permissions. Repair and resume."
            )
        now = int(time.time())
        signed = jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": app},
            key.read_bytes(),
            algorithm="RS256",
        )
    except CredentialFailure:
        raise
    except Exception:
        raise CredentialFailure(UNAVAILABLE) from None
    return signed


def _installation(repo: str, signed: str) -> _Installation:
    """The installation that covers this repository, on an organization or a personal account."""
    try:
        return _authenticated(
            _Installation, "GET", f"repos/{repo}/installation", signed
        )
    except CredentialFailure as exc:
        if exc.status == 404:
            raise NotInstalled(
                f"{exc} The App is not installed on {repo}. Install it on that account, then resume.",
                404,
            ) from None
        raise


Model = TypeVar("Model", bound=BaseModel)


def _authenticated(
    model: type[Model], method: str, path: str, signed: str, payload: object = None
) -> Model:
    def send():
        return request(method, path, token=signed, payload=payload)

    try:
        response = retry_read(send) if method == "GET" else send()
    except CommandFailed as exc:
        if exc.status is None and exc.unanswered:
            raise Unanswered(str(exc)) from None
        detail = (
            f" {failure(exc.status, exc.rate_limited)}"
            if exc.status is not None
            else ""
        )
        raise CredentialFailure(
            f"{exc}{detail}", exc.status, rate_limited=exc.rate_limited
        ) from None
    try:
        return model.model_validate_json(response.content)
    except ValidationError:
        raise CredentialFailure(
            f"{method} /{path} (HTTP {response.status_code}). Invalid App credential response.",
            response.status_code,
        ) from None


credentials = AppCredentials()


GIT_AUTH = (
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "credential.helper=",
    "-c",
    'credential.https://github.com.helper=!f() { if [ "$1" = get ]; then printf "username=x-access-token\\npassword=%s\\n" "$GH_TOKEN"; fi; }; f',
    "-c",
    "http.extraHeader=",
    "-c",
    "http.https://github.com/.extraHeader=",
    "-c",
    "http.followRedirects=false",
    "-c",
    "core.askPass=",
)


def command_environment(token: str | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "LANG", "TMPDIR"} or k.startswith("LC_")
    }
    env.update(
        GH_HOST="github.com",
        GH_PROMPT_DISABLED="1",
        GH_PAGER="cat",
        PAGER="cat",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https",
        GIT_ATTR_NOSYSTEM="1",
    )
    if token is not None:
        env["GH_TOKEN"] = token
    return env


def normalize_remote_url(url: str) -> str:
    return url.removesuffix(".git")


def validate_remote(
    repo: str,
    cwd: Path | None = None,
    *,
    app: bool = True,
    urls: list[str] | None = None,
) -> list[str]:
    env = command_environment() if app else None
    expected = {f"https://github.com/{repo}"}
    if not app:
        expected.update({f"git@github.com:{repo}", f"ssh://git@github.com/{repo}"})
    if urls is None:
        urls = []
        for options in ([], ["--push"]):
            result = subprocess.run(
                ["git", "remote", "get-url", *options, "--all", "origin"],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            candidates = os.fsdecode(result.stdout).splitlines()
            if result.returncode or not candidates:
                raise CredentialFailure(
                    "Cannot inspect origin. Configure the allowed GitHub repository."
                )
            urls.extend(candidates)
    for candidate in urls:
        resolved = subprocess.run(
            ["git", "ls-remote", "--get-url", candidate],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if (
            resolved.returncode
            or normalize_remote_url(os.fsdecode(resolved.stdout).strip())
            not in expected
        ):
            raise CredentialFailure(
                "Transport requires the selected token-free GitHub repository."
            )
    return urls


def git_auth(urls: list[str]) -> tuple[str, ...]:
    return (
        *GIT_AUTH,
        *(
            part
            for url in sorted(set(urls))
            for part in ("-c", f"http.{url}.extraHeader=")
        ),
    )
