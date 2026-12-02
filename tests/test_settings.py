"""Host settings are validated before an atomic, revision-checked replacement."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from foreman.config import DEFAULT_PATH, load_config
from foreman.github import ForgeError
from foreman.settings import (
    MAX_SETTINGS_BYTES,
    MODEL_STAGES,
    BudgetCaps,
    InvalidSettings,
    Settings,
    SettingsError,
    SettingsStore,
    StaleSettings,
    StoredSettings,
    UncertainSettingsSave,
    parse_settings,
    resolve_settings,
    settings_caps,
)


def document(active="Codex-first"):
    orders = {
        stage: ["gpt-6.2-sol-high", "claude-opus-5-5-high"]
        for stage in sorted(MODEL_STAGES)
    }
    orders["implement"] = ["gpt-implement"]
    neon = {stage: ["gemini-4-neon-high", "gpt-6.2-sol-high"] for stage in orders}
    neon["review"] = ["grok-review", "gemini-4-neon-high"]
    return {
        "version": 1,
        "active_profile": active,
        "profiles": {
            "Codex-first": {
                "model_orders": orders,
                "review_family": "configured_order",
            },
            "Neon-first": {"model_orders": neon, "review_family": "prefer_different"},
        },
    }


def encode(document):
    return json.dumps(document, ensure_ascii=False).encode()


class SettingsStoreTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = SettingsStore(self.root / ".config" / "bookout-foreman")
        self.enterContext(patch.dict(os.environ, {"FOREMAN_MODELS": "grok-inherited"}))

    def test_round_trip_profile_selection_and_inheritance(self):
        self.assertEqual(self.store.load().revision, "missing")
        self.assertIsNone(self.store.load().settings.active_profile)
        self.assertFalse(self.store.directory.exists())
        raw = encode(document())
        saved, effective = self.store.save(raw, revision="missing")
        self.assertEqual(saved.revision, sha256(raw).hexdigest())
        self.assertEqual(self.store.path.read_bytes(), raw)
        self.assertEqual(self.store.load(), saved)
        self.assertEqual(
            (effective.source, effective.config.review_family),
            ("profile", "configured_order"),
        )
        self.assertEqual(
            [m.name for m in effective.config.nodes["implement"].models],
            ["gpt-implement"],
        )
        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE((self.store.directory / "settings.lock").stat().st_mode), 0o600
        )
        self.assertEqual(stat.S_IMODE(self.store.directory.stat().st_mode), 0o700)

        switched, effective = self.store.save(
            encode(document("Neon-first")), revision=saved.revision
        )
        self.assertEqual(effective.config.review_family, "prefer_different")
        self.assertEqual(
            effective.config.nodes["triage"].models[0].name, "gemini-4-neon-high"
        )
        self.assertEqual(effective.config.nodes["review"].models[0].name, "grok-review")
        custom = document("Custom 1")
        custom["profiles"]["Custom 1"] = custom["profiles"]["Neon-first"]
        selected, _ = self.store.save(encode(custom), revision=switched.revision)
        self.assertEqual(self.store.load().settings.active_profile, "Custom 1")
        inherited, effective = self.store.save(
            encode(document(None)), revision=selected.revision
        )
        self.assertEqual(
            (effective.source, effective.config.review_family),
            ("environment", "prefer_different"),
        )
        self.assertEqual(
            {n.models[0].name for n in effective.config.nodes.values()},
            {"grok-inherited"},
        )
        with patch.dict(os.environ):
            del os.environ["FOREMAN_MODELS"]
            self.assertEqual(
                resolve_settings(inherited.settings).config, load_config(DEFAULT_PATH)
            )

    def test_missing_settings_in_mode_0755_directory_inherit_orders(self):
        self.store.directory.mkdir(parents=True)
        self.store.directory.chmod(0o755)

        stored = self.store.load()

        self.assertEqual(
            stored,
            StoredSettings(
                Settings(version=1, active_profile=None, profiles={}), "missing"
            ),
        )
        effective = resolve_settings(stored.settings)
        self.assertEqual(effective.source, "environment")
        self.assertEqual(
            {n.models[0].name for n in effective.config.nodes.values()},
            {"grok-inherited"},
        )

        with self.assertRaisesRegex(SettingsError, "mode 0700") as error:
            self.store.save(encode(document()), revision=stored.revision)
        self.assertIsInstance(error.exception.__cause__, PermissionError)
        self.assertFalse(self.store.path.exists())

    def test_invalid_documents_leave_prior_bytes_intact(self):
        raw = encode(document())
        saved, _ = self.store.save(raw, revision="missing")
        bad = [
            b"",
            b"\xff",
            b" " * (MAX_SETTINGS_BYTES + 1),
            raw.replace(b'"version": 1', b'"version": 1, "version": 1'),
            raw.replace(
                b'"review_family":',
                b'"review_family": "prefer_different", "review_family":',
                1,
            ),
        ]
        field_edits = [
            ((), "version", True),
            ((), "version", "1"),
            ((), "version", 2),
            ((), "active_profile", "absent"),
            ((), "active_profile", 3),
            ((), "profiles", []),
            (("profiles",), "bad\nname", {}),
            (("profiles",), "Bad ", {}),
            (("profiles",), "", {}),
            (("profiles",), "Ü", {}),
            (("profiles", "Codex-first"), "review_family", True),
            (("profiles", "Codex-first"), "max_review_rounds", 10),
            (("profiles", "Codex-first", "model_orders"), "spec_check", ["gpt-test"]),
        ]
        for path, key, value in field_edits:
            candidate = document()
            target = candidate
            for segment in path:
                target = target[segment]
            target[key] = value
            bad.append(encode(candidate))
        for order in (
            "gpt-test",
            [],
            ["gpt-test", "gpt-test"],
            [1],
            ["unsupported-test"],
            ["gpt-"],
            ["gpt"],
            ["gpt-\na"],
            ["gpt-á"],
            ["gpt-" + "a" * 125],
        ):
            candidate = document()
            candidate["profiles"]["Codex-first"]["model_orders"]["spec"] = order
            bad.append(encode(candidate))
        candidate = document()
        del candidate["profiles"]["Codex-first"]["model_orders"]["verify"]
        bad.append(encode(candidate))

        for index, candidate in enumerate(bad):
            with self.subTest(candidate=index), self.assertRaises(InvalidSettings):
                self.store.save(candidate, revision=saved.revision)
        self.assertEqual(self.store.path.read_bytes(), raw)
        self.assertEqual(self.store.load(), saved)

    def test_corrupt_stored_file_requires_repair(self):
        saved, _ = self.store.save(encode(document()), revision="missing")
        self.store.path.write_bytes(b'{"active_profile":')
        with self.assertRaisesRegex(SettingsError, f"Cannot read {self.store.path}"):
            self.store.load()
        with self.assertRaisesRegex(SettingsError, "Repair the host settings file"):
            self.store.save(encode(document()), revision=saved.revision)
        self.assertEqual(self.store.path.read_bytes(), b'{"active_profile":')

    def test_privacy_and_symlinks(self):
        saved, _ = self.store.save(encode(document()), revision="missing")
        self.store.directory.chmod(0o755)
        with self.assertRaisesRegex(SettingsError, "mode 0700") as error:
            self.store.load()
        self.assertIsInstance(error.exception.__cause__, PermissionError)
        self.store.directory.chmod(0o700)
        self.store.path.chmod(0o640)
        with self.assertRaisesRegex(SettingsError, "regular, private file"):
            self.store.load()
        self.store.path.chmod(0o600)
        real = self.store.path.rename(self.store.directory / "other.json")
        self.store.path.symlink_to(real)
        with self.assertRaises(SettingsError):
            self.store.load()
        with self.assertRaises(SettingsError):
            self.store.save(encode(document()), revision=saved.revision)
        self.assertEqual(real.read_bytes(), encode(document()))
        self.store.path.unlink()
        self.store.path.symlink_to(self.root / "absent")
        with self.assertRaises(SettingsError):
            self.store.load()
        linked = self.root / ".config" / "linked"
        linked.symlink_to(self.store.directory)
        with self.assertRaises(SettingsError):
            SettingsStore(linked).load()

    def test_failures_before_and_after_replace(self):
        previous = encode(document())
        saved, _ = self.store.save(previous, revision="missing")
        changed = encode(document("Neon-first"))

        with (
            patch("foreman.settings.os.replace", side_effect=OSError("pre-replace")),
            self.assertRaisesRegex(SettingsError, "pre-replace"),
        ):
            self.store.save(changed, revision=saved.revision)
        self.assertEqual(self.store.path.read_bytes(), previous)
        self.assertEqual(list(self.store.directory.glob(".settings-*.tmp")), [])

        with (
            patch(
                "foreman.settings.os.fsync",
                side_effect=[None, OSError("directory sync")],
            ),
            self.assertRaisesRegex(UncertainSettingsSave, "Reload"),
        ):
            self.store.save(changed, revision=saved.revision)
        self.assertEqual(self.store.load().revision, sha256(changed).hexdigest())
        with self.assertRaises(StaleSettings):
            self.store.save(changed, revision=saved.revision)

    def test_concurrent_saves_only_one_wins(self):
        saved, _ = self.store.save(encode(document()), revision="missing")
        candidates = [encode(document("Neon-first")), encode(document(None))]

        def save(raw):
            try:
                return self.store.save(raw, revision=saved.revision)[0].revision
            except StaleSettings:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            revisions = list(executor.map(save, candidates))
        self.assertCountEqual(revisions, [None, self.store.load().revision])
        self.assertIn(self.store.path.read_bytes(), candidates)

    def test_resolve_failure_preserves_previous_revision(self):
        saved, _ = self.store.save(encode(document()), revision="missing")
        with patch.dict(os.environ, {"FOREMAN_MODELS": "unsupported-test"}):
            with self.assertRaisesRegex(ValueError, "unknown model family"):
                self.store.save(encode(document(None)), revision=saved.revision)
        self.assertEqual(self.store.load(), saved)


class SettingsCapsTest(unittest.TestCase):
    def test_projection_uses_active_config_and_read_only_budget_inputs(self):
        forge = Mock()
        config = resolve_settings(parse_settings(encode(document()))).config
        caps = settings_caps(config)
        self.assertEqual(
            caps.max_review_rounds, load_config(DEFAULT_PATH).max_review_rounds
        )
        self.assertEqual(caps.budget, BudgetCaps("defaults", 20_000_000, "3"))
        self.assertIsNone(caps.measure)
        with self.assertRaises(FrozenInstanceError):
            caps.max_review_rounds = 10
        with self.assertRaises(FrozenInstanceError):
            caps.budget.max_tokens = 10
        forge.variables.return_value = {
            "FOREMAN_MAX_TOKENS": "12000",
            "FOREMAN_MAX_BUDGET_USD": "4.50",
        }
        self.assertEqual(
            settings_caps(config, repo="Owner/repo.name", forge=forge).budget,
            BudgetCaps("repository", 12000, "4.5"),
        )
        forge.variables.assert_called_once_with("Owner/repo.name")
        forge.variables.reset_mock()
        for repo in (
            "../repo",
            "owner/.",
            "owner/..",
            "owner/repo/path",
            "owner/%2e",
            "owner/répo",
            "owner/",
        ):
            with (
                self.subTest(repo=repo),
                self.assertRaisesRegex(ValueError, "OWNER/NAME"),
            ):
                settings_caps(config, repo=repo, forge=forge)
        forge.variables.assert_not_called()
        for variables in (
            {"FOREMAN_MAX_TOKENS": "0"},
            {"FOREMAN_MAX_BUDGET_USD": "NaN"},
            ForgeError("offline"),
        ):
            forge.variables.side_effect = [variables]
            self.assertEqual(
                settings_caps(config, repo="Owner/repo", forge=forge).budget,
                BudgetCaps("unavailable", None, None),
            )

    def test_document_cannot_set_caps_at_any_saved_level(self):
        for field, value in (
            ("caps", {}),
            ("max_review_rounds", 12),
            ("max_tokens", 5),
            ("max_budget_usd", "9"),
            ("budget", {}),
            ("measure", None),
        ):
            for location in (
                lambda body: body,
                lambda body: body["profiles"]["Codex-first"],
            ):
                body = document()
                location(body)[field] = value
                with (
                    self.subTest(field=field),
                    self.assertRaisesRegex(InvalidSettings, field),
                ):
                    parse_settings(encode(body))
