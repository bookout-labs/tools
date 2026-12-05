"""Redaction behavior and the permitted output boundaries."""

import json
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from importlib.metadata import version
from io import StringIO
from re import Pattern
from unittest.mock import patch

from detect_secrets.core.scan import scan_line
from detect_secrets.settings import default_settings, get_plugins

from foreman.cli import main
from foreman.delivery import run_delivery
from foreman.github import LiveForge
from foreman.redaction import (
    redact,
    register_public_digests,
    register_public_run_ids,
    register_public_shas,
    register_test_values,
)
from foreman.stage_output import StoredSlice
from foreman.stage_output import load_stored_slice as _load_slice
from github_transport_fixture import patch_github
from tests import unittest

# Synthetic credential shapes assembled at runtime. None have been issued.
SYNTHETIC_GITHUB = "ghp_" + "a" * 36
SYNTHETIC_HEX = "08bf3e67af5d91cb" * 4
SYNTHETIC_SHA = SYNTHETIC_HEX[:40]
SYNTHETIC_JWT = (
    "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiJzeW50aGV0aWMifQ" + "." + "a" * 43
)

SYNTHETIC_CASES = {
    "Artifactory Credentials": ("AKC" + "a" * 12, '"{}"'),
    "AWS Access Key": ("AKIA" + "F" * 16, "{}"),
    "Azure Storage Account access key": ("AccountKey=" + "a" * 86 + "==", "{}"),
    "Base64 High Entropy String": ("AbCdEfGhIjKlMnOpQrStUvWxYz01234567-_", '"{}"'),
    "Basic Auth Credentials": ("synthetic-pass", "https://user:{}@example.invalid"),
    "Cloudant Credentials": ("a" * 24, 'cloudant_apikey="{}"'),
    "Discord Bot Token": ("M" + "a" * 23 + "." + "a" * 6 + "." + "a" * 27, "{}"),
    "GitHub Token": (SYNTHETIC_GITHUB, "{}"),
    "GitLab Token": ("glpat-" + "a" * 20, "{}"),
    "Hex High Entropy String": (SYNTHETIC_HEX, '"{}"'),
    "IBM COS HMAC Credentials": (SYNTHETIC_HEX[:48], 'cos_hmac_secret_access_key="{}"'),
    "IBM Cloud IAM Key": ("a" * 44, 'ibm_cloud_iam_api_key="{}"'),
    "JSON Web Token": (SYNTHETIC_JWT, "{}"),
    "Mailchimp Access Key": ("a" * 32 + "-us99", "{}"),
    "NPM tokens": ("npm_" + "a" * 36, "//example.invalid/:_authToken={}"),
    "OpenAI Token": ("sk-" + "a" * 20 + "T3BlbkFJ" + "a" * 20, "{}"),
    "Private Key": (
        "-----BEGIN "
        + "PRIVATE KEY-----\nsynthetic key material\n-----END "
        + "PRIVATE KEY-----",
        "{}",
    ),
    "Public IP (ipv4)": ("203.0.113.7", "{}"),
    "PyPI Token": ("pypi-" + "AgEIcHlwaS5vcmc" + "a" * 70, "{}"),
    "Secret Keyword": ("synthetic-pass", 'password = "{}"'),
    "SendGrid API Key": ("SG." + "a" * 22 + "." + "a" * 43, "{}"),
    "Slack Token": ("xoxb-" + "1234-5678-synthetic", "{}"),
    "SoftLayer Credentials": ("a" * 64, 'softlayer_api_key="{}"'),
    "Square OAuth Secret": ("sq0csp-" + "a" * 43, "{}"),
    "Stripe Access Key": ("sk_live_" + "a" * 24, "{}"),
    "Telegram Bot Token": ("123456789:" + "a" * 35, "{}"),
    "Twilio API Key": ("SK" + "a" * 32, "{}"),
}


class RedactionTest(unittest.TestCase):
    def test_github_permalinks_survive_entropy_redaction(self):
        sha = "026d3808650e38b4dd32cf068b552b6f68dd163d"
        for path in (
            f"blob/{sha}/engine/marketing/routes.ts#L6-L9",
            f"tree/{sha}/engine/marketing",
            f"commit/{sha}",
            f"commits/{sha}/engine/marketing/routes.ts",
            f"compare/main...{sha}",
            "pull/42/files",
            "issues/42#issuecomment-42",
        ):
            permalink = f"[Neighboring route](https://github.com/Acme/App/{path})"
            with self.subTest(path=path):
                self.assertEqual(redact(permalink), permalink)

    @patch("foreman.redaction._TEST_VALUES", new_callable=set)
    def test_github_permalinks_still_redact_secrets(self, _test_values):
        root = "https://github.com/Acme/App/blob"
        base64 = "AbCdEfGhIjKlMnOpQrStUvWxYz01234567"
        register_test_values(["registeredcanary"])
        cases = (
            (
                f"{root}/{SYNTHETIC_SHA}/file.ts?token={base64}",
                base64,
                "Base64 High Entropy String",
            ),
            (
                f"{root}/{SYNTHETIC_SHA}/file.ts?token={SYNTHETIC_HEX}",
                SYNTHETIC_HEX,
                "Hex High Entropy String",
            ),
            (
                "https://user:synthetic-pass@github.com/Acme/App/pull/42",
                "synthetic-pass",
                "Basic Auth Credentials",
            ),
            (f"{root}/{SYNTHETIC_GITHUB}/file.ts", SYNTHETIC_GITHUB, "GitHub Token"),
            (f"{root}/ghs_123_synthetic/file.ts", "ghs_123_synthetic", "GitHub Token"),
            (f"{root}/{SYNTHETIC_JWT}/file.ts", SYNTHETIC_JWT, "JSON Web Token"),
            (f"{root}/main/registeredcanary.ts", "registeredcanary", "Test Value"),
            (base64, base64, "Base64 High Entropy String"),
            (SYNTHETIC_HEX, SYNTHETIC_HEX, "Hex High Entropy String"),
        )
        for value, secret, kind in cases:
            with self.subTest(kind=kind, value=value):
                clean = redact(value)
                self.assertIn(f"[redacted:{kind}]", clean)
                self.assertNotIn(secret, clean)

    @patch("foreman.redaction._PUBLIC_DIGESTS", new_callable=set)
    @patch("foreman.redaction._TEST_VALUES", new_callable=set)
    def test_only_registered_lowercase_replay_seals_escape_hex_entropy(
        self, _test_values, _public_digests
    ):
        seal, test_value = SYNTHETIC_HEX, SYNTHETIC_HEX[::-1]
        invalid = (seal.upper(), seal[:-1], seal + "a")
        register_public_digests((seal, test_value, *invalid))
        register_test_values((test_value,))

        self.assertEqual(redact(f"Replay seal: `{seal}`."), f"Replay seal: `{seal}`.")
        self.assertEqual(redact(test_value), "[redacted:Test Value]")
        self.assertEqual(redact(f"ghp_{seal}"), "[redacted:GitHub Token]")
        self.assertEqual(
            redact(f'password="{seal}"'), 'password="[redacted:Secret Keyword]"'
        )
        for value in (*invalid, "a" + seal[1:]):
            with self.subTest(value=value):
                self.assertEqual(redact(value), "[redacted:Hex High Entropy String]")

    @patch("foreman.redaction._PUBLIC_SHAS", new_callable=set)
    @patch("foreman.redaction._TEST_VALUES", new_callable=set)
    def test_only_exact_public_shas_escape_hex_entropy_redaction(
        self, _test_values, _public_shas
    ):
        public, allowed, test_value = (
            SYNTHETIC_HEX[offset : offset + 40] for offset in (0, 1, 2)
        )
        unknown = SYNTHETIC_HEX[3:43]
        invalid = (public.upper(), public[:-1], public + "a")
        register_public_shas([public, test_value, *invalid])
        register_test_values([test_value])

        self.assertEqual(
            redact(f"git diff {public} {allowed}", allow_shas=[allowed]),
            f"git diff {public} {allowed}",
        )
        self.assertEqual(redact(allowed), "[redacted:Hex High Entropy String]")
        self.assertEqual(redact(unknown), "[redacted:Hex High Entropy String]")
        self.assertEqual(
            redact(test_value, allow_shas=[test_value]), "[redacted:Test Value]"
        )
        for value in invalid:
            with self.subTest(value=value):
                self.assertEqual(
                    redact(value, allow_shas=[value]),
                    "[redacted:Hex High Entropy String]",
                )

    @patch("foreman.redaction._PUBLIC_SHAS", new_callable=set)
    def test_allowing_a_sha_does_not_bypass_other_detectors(self, _public_shas):
        register_public_shas([SYNTHETIC_SHA, SYNTHETIC_GITHUB])
        self.assertEqual(
            redact(f'password="{SYNTHETIC_SHA}"'),
            'password="[redacted:Secret Keyword]"',
        )
        token = f"ghp_{SYNTHETIC_SHA}"
        self.assertEqual(
            redact(token, allow_shas=[SYNTHETIC_SHA, token]), "[redacted:GitHub Token]"
        )
        block = (
            f"-----BEGIN PRIVATE KEY-----\n{SYNTHETIC_SHA}\n-----END PRIVATE KEY-----"
        )
        self.assertEqual(
            redact(block, allow_shas=[SYNTHETIC_SHA, block]), "[redacted:Private Key]"
        )

    @patch("foreman.redaction._PUBLIC_RUN_IDS", new_callable=set)
    @patch("foreman.redaction._TEST_VALUES", new_callable=set)
    def test_only_exact_public_run_ids_escape_hex_entropy_redaction(
        self, _test_values, _public_run_ids
    ):
        public, unknown = SYNTHETIC_HEX[:32], SYNTHETIC_HEX[1:33]
        test_value = "9e5c8b12a790dbef1c637e0b58d746ad"
        invalid = (public.upper(), public[:-1], public + "a", SYNTHETIC_SHA)
        entropy_marker = "[redacted:Hex High Entropy String]"
        self.assertEqual(redact(public, allow_shas=[public]), entropy_marker)

        register_public_run_ids((public, test_value, *invalid))
        register_test_values((test_value,))
        markers = f"Foreman-Integration: {public}\n<!-- foreman-verify:{public}:7 -->"
        self.assertEqual(redact(markers), markers)
        self.assertEqual(redact(test_value), "[redacted:Test Value]")
        self.assertEqual(
            redact(f'password="{public}"'), 'password="[redacted:Secret Keyword]"'
        )
        self.assertEqual(redact(f"ghp_{public}"), "[redacted:GitHub Token]")
        for value in (*invalid, unknown):
            with self.subTest(value=value):
                self.assertEqual(redact(value), entropy_marker)

    def test_a_registered_test_value_is_removed_exactly_from_every_later_text_line_by_line(
        self,
    ):
        """DQ4: each test value the run supplied, matched as written, which no pattern would find, and each line of one that
        spans lines, because check output is redacted as it streams, one line at a time."""
        single, multiline = "plainvalue-7d41", "first-line-90a2\nsecond-line-55c3\n"
        self.assertEqual(redact(f"token {single}"), f"token {single}")
        register_test_values([single, multiline, "   "])
        self.assertEqual(
            redact(f"token {single} and {single}."),
            "token [redacted:Test Value] and [redacted:Test Value].",
        )
        self.assertEqual(
            redact("a second-line-55c3 b\n"), "a [redacted:Test Value] b\n"
        )
        self.assertEqual(
            redact(f"x={single}", credentials_only=True), "x=[redacted:Test Value]"
        )
        # A blank value registers nothing, so text stays as written.
        self.assertEqual(redact("a   b"), "a   b")

    def test_pinned_plugins_expose_the_pattern_data_foreman_uses(self):
        self.assertEqual(version("detect-secrets"), "1.5.0")
        without_denylist = {
            "Base64 High Entropy String",
            "Hex High Entropy String",
            "Secret Keyword",
        }
        with default_settings():
            self.assertEqual(
                {plugin.secret_type for plugin in get_plugins()}, SYNTHETIC_CASES.keys()
            )
            for plugin in get_plugins():
                if plugin.secret_type in without_denylist:
                    continue
                with self.subTest(kind=plugin.secret_type):
                    patterns = getattr(plugin, "denylist", ())
                    self.assertTrue(
                        patterns, "The pinned detector no longer exposes its denylist."
                    )
                    self.assertTrue(
                        all(isinstance(pattern, Pattern) for pattern in patterns)
                    )

    @patch_github()
    def test_issue_write_redacts_every_plugin_kind_inside_a_slice_field(self, gh):
        gh.return_value = subprocess.CompletedProcess([], 0, '{"number":42}', "")
        for kind, (secret, surrounding) in SYNTHETIC_CASES.items():
            with self.subTest(kind=kind):
                text = f'Before \\ "{surrounding.format(secret)}"\nAfter'
                child = StoredSlice.model_validate(
                    {
                        "title": "Child issue",
                        "depends_on": [],
                        "criteria": [
                            {
                                "text": text,
                                "proof": {"kind": "drive", "not_drivable": text},
                            }
                        ],
                        "non_goals": [text],
                        "removed_tests": [{"test": text, "reason": text}],
                        "settled_rulings": [{"id": "spec:1", "text": text}],
                    }
                )
                title = f"Synthetic case {SYNTHETIC_GITHUB}"
                self.assertEqual(
                    LiveForge().create_issue(
                        "Example/Target", title, "", ["slice"], child=child, marker=""
                    ),
                    42,
                )
                argv = gh.call_args.args[0]
                self.assertIn("title=Synthetic case [redacted:GitHub Token]", argv)
                body = next(
                    arg.removeprefix("body=") for arg in argv if arg.startswith("body=")
                )
                stored = _load_slice(body)
                criterion, removed = stored.criteria[0], stored.removed_tests[0]
                assert (
                    criterion.proof.kind == "drive"
                    and criterion.proof.not_drivable is not None
                )
                for written in (
                    criterion.text,
                    criterion.proof.not_drivable,
                    stored.non_goals[0],
                    removed.test,
                    removed.reason,
                    stored.settled_rulings[0].text,
                ):
                    self.assertIn(f"[redacted:{kind}]", written)
                    self.assertNotIn(secret, written)
                self.assertNotIn(secret, "\n".join(argv))

    @patch_github()
    def test_write_redacts_labels_and_ignores_source_allowlist_comments(self, gh):
        gh.return_value = subprocess.CompletedProcess([], 0, '{"number":42}', "")
        body = f"{SYNTHETIC_GITHUB} # pragma: allowlist secret"
        forge = LiveForge()
        forge.create_issue(
            "Example/Target", "Synthetic fixture", body, [SYNTHETIC_GITHUB], marker=""
        )
        self.assertIn(
            "body=[redacted:GitHub Token] # pragma: allowlist secret",
            gh.call_args.args[0],
        )
        self.assertIn("labels[]=[redacted:GitHub Token]", gh.call_args.args[0])
        forge.edit_labels("Example/Target", 42, [SYNTHETIC_GITHUB], [])
        self.assertEqual(gh.call_args.args[0][-1], "[redacted:GitHub Token]")

    def test_keyword_redacts_only_the_assigned_synthetic_value(self):
        self.assertEqual(
            redact('Synthetic abc before password="abc" and abc after'),
            'Synthetic abc before password="[redacted:Secret Keyword]" and abc after',
        )

    @patch_github()
    def test_issue_write_redacts_repeated_keyword_matches_on_one_line(self, gh):
        gh.return_value = subprocess.CompletedProcess([], 0, '{"number":42}', "")
        body = 'password="synthetic-aaaa" password="synthetic-bbbb"'
        LiveForge().create_issue(
            "Example/Target", "Synthetic fixture", body, [], marker=""
        )
        self.assertIn(
            'body=password="[redacted:Secret Keyword]" password="[redacted:Secret Keyword]"',
            gh.call_args.args[0],
        )

    @patch_github()
    def test_redaction_preserves_the_slice_json_delimiters(self, gh):
        gh.return_value = subprocess.CompletedProcess([], 0, '{"number":42}', "")
        token = "npm_" + "a" * 36
        child = StoredSlice.model_validate(
            {
                "title": f"Explain BEGIN PRIVATE KEY in the docs {SYNTHETIC_GITHUB}",
                "criteria": [
                    {
                        "text": f"//example.invalid/:_authToken={token}",
                        "proof": {"kind": "test"},
                    }
                ],
                "non_goals": [],
                "removed_tests": [],
                "files": [f"src/{SYNTHETIC_GITHUB}.py"],
                "depends_on": [f"Setup {SYNTHETIC_GITHUB}"],
            }
        )
        LiveForge().create_issue(
            "Example/Target",
            child.title,
            f"Excerpt {SYNTHETIC_GITHUB}",
            ["slice"],
            child=child,
            marker="",
        )
        written = next(arg for arg in gh.call_args.args[0] if arg.startswith("body="))
        self.assertIn("body=Excerpt [redacted:GitHub Token]\n", written)
        self.assertEqual(
            _load_slice(written.removeprefix("body=")).model_dump(exclude_unset=True),
            {
                "title": "Explain [redacted:Private Key] in the docs [redacted:GitHub Token]",
                "criteria": [
                    {"text": "[redacted:NPM tokens]", "proof": {"kind": "test"}}
                ],
                "non_goals": [],
                "removed_tests": [],
                "files": ["src/[redacted:GitHub Token].py"],
                "depends_on": ["Setup [redacted:GitHub Token]"],
            },
        )

    def test_upstream_jwt_plugin_omits_the_synthetic_signature(self):
        with default_settings():
            values = {
                hit.secret_value
                for hit in scan_line(SYNTHETIC_JWT)
                if hit.type == "JSON Web Token"
            }
        self.assertTrue(values)
        self.assertNotIn(
            SYNTHETIC_JWT,
            values,
            "Delete the JWT extension now that detect-secrets reports the signature.",
        )
        self.assertEqual(redact(SYNTHETIC_JWT), "[redacted:JSON Web Token]")

    def test_upstream_private_key_plugin_omits_the_synthetic_block(self):
        block, _ = SYNTHETIC_CASES["Private Key"]
        with default_settings():
            values = {
                hit.secret_value
                for hit in scan_line(block)
                if hit.type == "Private Key"
            }
        self.assertTrue(values)
        self.assertNotIn(
            block,
            values,
            "Delete the private-key extension now that detect-secrets reports the block.",
        )
        self.assertEqual(redact(block), "[redacted:Private Key]")

    def test_unterminated_private_key_stops_at_the_first_blank_line(self):
        block = "-----BEGIN " + "PRIVATE KEY-----\nx\n\nDependencies:\nNone"
        self.assertEqual(redact(block), "[redacted:Private Key]\n\nDependencies:\nNone")

    @patch_github()
    def test_commit_sha_is_preserved_in_live_and_dry_merge_arguments(self, gh):
        from test_merge_receipt import BRANCH, OBSERVATION, QUEUED, REPO, SNAPSHOT

        observation = OBSERVATION.model_copy(deep=True)
        observation.pr.head.sha = SYNTHETIC_SHA
        before = {**SNAPSHOT, "headRefOid": SYNTHETIC_SHA}
        after = {
            **QUEUED,
            "headRefOid": SYNTHETIC_SHA,
            "mergeQueueEntry": QUEUED["mergeQueueEntry"],
        }
        gh.side_effect = [
            subprocess.CompletedProcess([], 0, json.dumps(before), ""),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, json.dumps(after), ""),
        ]
        LiveForge().arm_auto_merge(REPO, 82, BRANCH, SYNTHETIC_SHA, observation)
        live = next(
            call.args[0]
            for call in gh.call_args_list
            if "enablePullRequestAutoMerge" in call.args[0][4]
        )
        self.assertEqual(live[-2:], ["-f", f"head={SYNTHETIC_SHA}"])
        gh.side_effect = None
        gh.return_value = subprocess.CompletedProcess([], 0, '{"number":42}', "")
        LiveForge().create_issue(
            "Example/Target", "Synthetic fixture", SYNTHETIC_SHA, [], marker=""
        )
        self.assertIn("body=[redacted:Hex High Entropy String]", gh.call_args.args[0])

    def test_run_log_redacts_dry_run_check_and_live_error(self):
        base = ["run", "delivery", "--repo", "Example/Target"]
        # The dry run's contract fixture names a check that prints a token.
        contract = (
            f"check: echo {SYNTHETIC_GITHUB}\nverify_skill: .claude/skills/verify-web/SKILL.md\ntest_report: junit.xml\nimage: node:22\n"
            "setup: []\nsecrets: []\n"
            "start: {command: 'true', health: 'true', timeout_seconds: 60}\n"
            "production_check: {command: 'true', not_deployed_exit: 3, timeout_seconds: 60}\n"
            "mutation: {command: npx stryker run, sample_cap: 20}\n"
        ).encode()
        with (
            redirect_stdout(StringIO()) as stdout,
            patch(
                "foreman.delivery.run_delivery",
                partial(run_delivery, contract=contract),
            ),
        ):
            code = main([*base, "--dry-run", "--request", "Add a field"])
        self.assertEqual(code, 0)
        self.assertIn("check echo [redacted:GitHub Token]\n", stdout.getvalue())
        self.assertIn("done merge_pending\n", stdout.getvalue())
        self.assertNotIn(SYNTHETIC_GITHUB, stdout.getvalue())

        with (
            patch(
                "foreman.runner.run_live_delivery",
                side_effect=ValueError(f"Worker error {SYNTHETIC_GITHUB}"),
            ),
            redirect_stderr(StringIO()) as stderr,
        ):
            code = main([*base, "--issue", "8"])
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue(), "Worker error [redacted:GitHub Token]\n")
