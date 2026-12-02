"""The host-local profiles for fresh delivery admissions."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from foreman.config import Config, ConfigError, ModelSpec, ReviewFamily, load_config
from foreman.credentials import CredentialFailure
from foreman.doctor import (
    DEFAULT_BUDGET_USD,
    DEFAULT_TOKEN_CAP,
    MAX_BUDGET_USD,
    MAX_TOKENS,
    positive_budget,
    positive_tokens,
)
from foreman.github import Forge, ForgeError
from foreman.usd import usd_text

MAX_SETTINGS_BYTES = 64 * 1024
MODEL_STAGES = frozenset(
    ("triage", "research", "spec", "implement", "review", "verify")
)
_FILENAME = "settings.json"
_LOCK = "settings.lock"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK


class SettingsError(ConfigError):
    """A stored settings problem that needs operator repair."""


class InvalidSettings(ConfigError):
    """A proposed settings document failed validation."""


class StaleSettings(SettingsError):
    """The supplied revision no longer matches the stored document."""


class UncertainSettingsSave(SettingsError):
    """The replacement happened but syncing the directory failed."""


def _profile_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,47}", name) or name.endswith(" "):
        raise ValueError(
            "use 1–48 ASCII letters, digits, spaces, underscores or hyphens, starting with a letter or digit and without a trailing space"
        )
    return name


def _model_slug(slug: str) -> str:
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", slug)
        or not slug.partition("-")[2]
    ):
        raise ValueError(
            "use a model slug of up to 128 ASCII characters with a family prefix and nonempty suffix"
        )
    ModelSpec.parse(slug)
    return slug


ProfileName = Annotated[str, AfterValidator(_profile_name)]
ModelSlug = Annotated[str, AfterValidator(_model_slug)]


def _unique_order(models: list[str]) -> list[str]:
    if len(set(models)) != len(models):
        raise ValueError("model slugs must be unique within a stage")
    return models


ModelOrder = Annotated[
    list[ModelSlug], Field(min_length=1), AfterValidator(_unique_order)
]


class Profile(BaseModel, strict=True, extra="forbid", frozen=True):
    model_orders: dict[str, ModelOrder]
    review_family: ReviewFamily

    @field_validator("model_orders")
    @classmethod
    def _delivery_stages(cls, orders: dict[str, list[str]]) -> dict[str, list[str]]:
        if orders.keys() != MODEL_STAGES:
            raise ValueError(
                "supply exactly these stages: " + ", ".join(sorted(MODEL_STAGES))
            )
        return orders


class Settings(BaseModel, strict=True, extra="forbid", frozen=True):
    version: int = Field(ge=1, le=1)
    active_profile: ProfileName | None
    profiles: dict[ProfileName, Profile]

    @model_validator(mode="after")
    def _resolve_active(self) -> "Settings":
        if self.active_profile is not None and self.active_profile not in self.profiles:
            raise ValueError("active_profile must name a saved profile")
        return self


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidSettings(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def parse_settings(raw: bytes) -> Settings:
    if len(raw) > MAX_SETTINGS_BYTES:
        raise InvalidSettings("settings exceed 64 KiB")
    try:
        document: object = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object
        )
        return Settings.model_validate(document)
    except InvalidSettings:
        raise
    except ValidationError as exc:
        errors = exc.errors(
            include_url=False, include_context=False, include_input=False
        )
        detail = "\n".join(
            f"{'.'.join(map(str, error['loc'])) or 'settings'}: {error['msg']}"
            for error in errors
        )
        raise InvalidSettings(detail) from exc
    except (ValueError, RecursionError) as exc:
        raise InvalidSettings(f"invalid settings JSON: {exc}") from exc


@dataclass(frozen=True)
class StoredSettings:
    settings: Settings
    revision: str


@dataclass(frozen=True)
class EffectiveSettings:
    source: Literal["profile", "environment", "packaged"]
    config: Config


def resolve_settings(settings: Settings) -> EffectiveSettings:
    if settings.active_profile is None:
        source = "environment" if "FOREMAN_MODELS" in os.environ else "packaged"
        return EffectiveSettings(source, load_config())
    profile = settings.profiles[settings.active_profile]
    orders = {stage: tuple(models) for stage, models in profile.model_orders.items()}
    return EffectiveSettings(
        "profile", load_config(model_orders=orders, review_family=profile.review_family)
    )


@dataclass(frozen=True)
class BudgetCaps:
    source: Literal["defaults", "repository", "unavailable"]
    max_tokens: int | None
    max_budget_usd: str | None


@dataclass(frozen=True)
class SettingsCaps:
    max_review_rounds: int
    budget: BudgetCaps
    measure: None = None


def settings_caps(
    config: Config, *, repo: str | None = None, forge: Forge | None = None
) -> SettingsCaps:
    """Project owner caps using the same parsers and defaults as delivery."""
    budget = BudgetCaps("defaults", DEFAULT_TOKEN_CAP, usd_text(DEFAULT_BUDGET_USD))
    if repo is not None:
        owner, _, name = repo.partition("/")
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
            or name in (".", "..")
        ):
            raise ValueError("repo must be a literal GitHub OWNER/NAME")
        if forge is None:
            raise ValueError("repository caps require a Forge")
        try:
            variables = forge.variables(repo)
            tokens = (
                positive_tokens(variables[MAX_TOKENS])
                if MAX_TOKENS in variables
                else DEFAULT_TOKEN_CAP
            )
            dollars = (
                positive_budget(variables[MAX_BUDGET_USD])
                if MAX_BUDGET_USD in variables
                else DEFAULT_BUDGET_USD
            )
            budget = BudgetCaps("repository", tokens, usd_text(dollars))
        except (CredentialFailure, ForgeError, ValueError):
            budget = BudgetCaps("unavailable", None, None)
    return SettingsCaps(config.max_review_rounds, budget)


class SettingsStore:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = (
            directory
            if directory is not None
            else Path.home() / ".config" / "bookout-foreman"
        )
        self.path = self.directory / _FILENAME

    @contextmanager
    def _directory(self, *, create: bool = False) -> Generator[int]:
        parent = self.directory.parent
        if create:
            parent.mkdir(mode=0o700, exist_ok=True)
        parent_fd = os.open(parent, _DIRECTORY_FLAGS)
        try:
            if create:
                try:
                    os.mkdir(self.directory.name, mode=0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(parent_fd)
            fd = os.open(self.directory.name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
            try:
                if not create:
                    os.lstat(_FILENAME, dir_fd=fd)
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise PermissionError(
                        "settings directory must be owned by this account with mode 0700"
                    )
                yield fd
            finally:
                os.close(fd)
        finally:
            os.close(parent_fd)

    @staticmethod
    @contextmanager
    def _file(directory: int, name: str, flags: int) -> Generator[int]:
        flags |= _FILE_FLAGS
        if flags & os.O_CREAT and not flags & os.O_EXCL:
            # On macOS, concurrent O_CREAT | O_NOFOLLOW opens can lose the race with ENOENT.
            try:
                fd = os.open(name, flags | os.O_EXCL, 0o600, dir_fd=directory)
            except FileExistsError:
                fd = os.open(name, flags & ~os.O_CREAT, dir_fd=directory)
        else:
            fd = os.open(name, flags, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & ~0o600
                or info.st_nlink != 1
            ):
                raise PermissionError(
                    f"{name} must be a regular, private file owned by this account"
                )
            yield fd
        finally:
            os.close(fd)

    def _load(self, directory: int) -> StoredSettings:
        try:
            with (
                self._file(directory, _FILENAME, os.O_RDONLY) as fd,
                os.fdopen(fd, "rb", closefd=False) as handle,
            ):
                raw = handle.read(MAX_SETTINGS_BYTES + 1)
        except FileNotFoundError:
            return StoredSettings(
                Settings(version=1, active_profile=None, profiles={}), "missing"
            )
        return StoredSettings(parse_settings(raw), sha256(raw).hexdigest())

    def load(self) -> StoredSettings:
        try:
            with self._directory() as directory:
                return self._load(directory)
        except FileNotFoundError:
            return StoredSettings(
                Settings(version=1, active_profile=None, profiles={}), "missing"
            )
        except (OSError, InvalidSettings) as exc:
            raise SettingsError(
                f"Cannot read {self.path}. Repair the host settings file before retrying. {exc}"
            ) from exc

    def save(
        self, raw: bytes, *, revision: str
    ) -> tuple[StoredSettings, EffectiveSettings]:
        try:
            with (
                self._directory(create=True) as directory,
                self._file(directory, _LOCK, os.O_RDWR | os.O_CREAT) as lock,
            ):
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    current = self._load(directory)
                except (OSError, InvalidSettings) as exc:
                    raise SettingsError(
                        f"Cannot read {self.path}. Repair the host settings file before retrying. {exc}"
                    ) from exc
                if revision != current.revision:
                    raise StaleSettings(
                        f"{self.path} changed. Reload the settings before saving again."
                    )
                settings = parse_settings(raw)
                effective = resolve_settings(settings)
                self._replace(directory, raw)
                return StoredSettings(settings, sha256(raw).hexdigest()), effective
        except OSError as exc:
            raise SettingsError(f"Cannot save {self.path}. {exc}") from exc

    @staticmethod
    def _replace(directory: int, raw: bytes) -> None:
        temp = f".settings-{uuid4().hex}.tmp"
        with SettingsStore._file(
            directory, temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
        ) as fd:
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb", closefd=False) as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(fd)
                os.replace(temp, _FILENAME, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temp, dir_fd=directory)
                raise
        try:
            os.fsync(directory)
        except OSError as exc:
            raise UncertainSettingsSave(
                "Settings were replaced but the directory sync failed. Reload to confirm the revision."
            ) from exc
