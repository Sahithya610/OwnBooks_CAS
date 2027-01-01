"""Only synthetic approval records are used in these tests."""
import hashlib
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from gate import approvals, environment, evaluate, findings


TODAY = date(2026, 12, 31)
ROW = ("trivy", "TEST-1", "sample", "1.0", "HIGH", False)
ENTRY = dict(environment="development", target="production", scanner="trivy",
             advisory="TEST-1", package="sample", version="1.0", severity="HIGH",
             owner="example-owner", reviewer="example-reviewer",
             review_url="https://github.com/Sahithya610/OwnBooks_CAS/pull/1",
             reason="Synthetic test only", mitigation="Isolated test",
             reviewed="2026-12-30", expires="2027-01-13")


def reviewed(**overrides):
    raw = json.dumps([ENTRY | overrides]).encode()
    return approvals(raw, hashlib.sha256(raw).hexdigest(), TODAY)


class PolicyTests(unittest.TestCase):
    def test_empty_list_blocks_pip_and_high_critical_trivy(self):
        for severity in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN", "UNRATED"):
            rows = [(*ROW[:4], severity, False)]
            result = list(evaluate(rows, approvals(b"[]", None, TODAY), "development", "test"))
            self.assertEqual(result[0]["decision"], "block" if severity in {"HIGH", "CRITICAL"} else "report")
        pip_row = ("pip-audit", "TEST-1", "sample", "1.0", "UNRATED", False)
        self.assertEqual(next(evaluate([pip_row], set(), "development", "test"))["decision"], "block")
        fixed_low = ("trivy", "TEST-3", "sample", "1.0", "LOW", True)
        self.assertEqual(next(evaluate([fixed_low], set(), "development", "test"))["decision"], "block")

    def test_approval_does_not_hide_findings(self):
        for mode in ("development", "staging"):
            rows = [("trivy", "TEST-1", "sample", "1.0", "MEDIUM", False),
                    ("trivy", "TEST-2", *ROW[2:])]
            result = evaluate(rows, reviewed(environment=mode, severity="MEDIUM"), mode, "production")
            self.assertEqual([x["decision"] for x in result], ["exception", "block"])

    def test_exact_scope_and_fix_availability(self):
        for i, value in enumerate(("pip-audit", "other", "another", "1.1", "CRITICAL", True)):
            row = list(ROW)
            row[i] = value
            self.assertEqual(next(evaluate([row], reviewed(), "development", "production"))["decision"], "block")
        for mode, target in [("development", "test"), ("staging", "production"), ("production", "production")]:
            self.assertEqual(next(evaluate([ROW], reviewed(), mode, target))["decision"], "block")

    def test_production_never_uses_approvals(self):
        forged = {("production", "production", *ROW[:-1])}
        self.assertEqual(next(evaluate([ROW], forged, "production", "production"))["decision"], "block")
        with self.assertRaises(ValueError):
            reviewed(environment="production")

    def test_missing_or_mismatched_digest(self):
        for digest in (None, "wrong"):
            with self.assertRaises(ValueError):
                approvals(json.dumps([ENTRY]).encode(), digest, TODAY)

    def test_invalid_review_or_expiry(self):
        for fields in [dict(expires="2026-12-31"), dict(expires="2027-01-14"),
                       dict(reviewed="2027-01-01"), dict(reviewer="EXAMPLE-OWNER"),
                       dict(severity="CRITICAL"), dict(reason=""), dict(review_url="invalid")]:
            with self.assertRaises(ValueError):
                reviewed(**fields)

    def test_routing(self):
        for event, ref in [("push", "refs/heads/main"), ("push", "refs/tags/v1"),
                           ("workflow_dispatch", "refs/heads/other"), ("release", "refs/heads/staging")]:
            self.assertEqual(environment(event, ref), "production")
        self.assertEqual(environment("pull_request", "refs/pull/1/merge"), "development")
        self.assertEqual(environment("push", "refs/heads/staging"), "staging")


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        (self.folder / "packages.txt").write_text("sample_lib==1\nPillow==13.0.0.post1\n")
        (self.folder / "custom-packages.json").write_text(json.dumps([{
            "name": "Pillow", "version": "13.0.0.post1",
            "upstream_commit": "f1d7ae17507a9131ee5f7599dd045a6ef4d40e08",
            "source_sha256": "c" * 64, "patch_sha256": "d" * 64,
        }]))
        (self.folder / "pip.exit").write_text("0")
        self.package = {"name": "sample-lib", "version": "1", "vulns": []}
        self.results = [{"Class": "os-pkgs"}, {"Class": "lang-pkgs"}]

    def read(self):
        (self.folder / "pip-audit.json").write_text(json.dumps({"dependencies": [self.package]}))
        (self.folder / "trivy.json").write_text(json.dumps({"Results": self.results}))
        return findings(self.folder)

    def test_clean(self):
        self.assertEqual(self.read(), [])

    def test_invalid_inventory(self):
        self.package["version"] = "2"
        with self.assertRaises(ValueError):
            self.read()

    def test_incomplete_scans(self):
        self.package["skip_reason"] = "lookup failed"
        with self.assertRaises(ValueError):
            self.read()
        del self.package["skip_reason"]
        self.results.pop()
        with self.assertRaises(ValueError):
            self.read()

    def test_malformed_trivy_result(self):
        self.results[0]["Vulnerabilities"] = {}
        with self.assertRaises(ValueError):
            self.read()

    def test_missing_scanner_reports_are_blocking_errors(self):
        self.read()
        self.folder.joinpath("trivy.json").unlink()
        with self.assertRaisesRegex(ValueError, r"Blocking security error: missing trivy\.json"):
            findings(self.folder)
        self.folder.joinpath("trivy.json").write_text("not-json")
        self.folder.joinpath("pip-audit.json").unlink()
        with self.assertRaisesRegex(ValueError, r"Blocking security error: missing pip-audit\.json"):
            findings(self.folder)

    def test_invalid_scanner_reports_are_blocking_errors(self):
        self.read()
        self.folder.joinpath("pip-audit.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, r"Blocking security error: invalid pip-audit\.json"):
            findings(self.folder)
        self.folder.joinpath("pip-audit.json").write_text(json.dumps({"dependencies": [self.package]}))
        self.folder.joinpath("trivy.json").write_text(json.dumps({"Results": {}}))
        with self.assertRaisesRegex(ValueError, r"Blocking security error: invalid trivy\.json"):
            findings(self.folder)

    def test_custom_pillow_metadata_name_is_case_insensitive(self):
        custom = json.loads(self.folder.joinpath("custom-packages.json").read_text())
        custom[0]["name"] = "pIlLoW"
        self.folder.joinpath("custom-packages.json").write_text(json.dumps(custom))
        self.assertEqual(self.read(), [])

    def test_pip_exit_must_match(self):
        self.package["vulns"] = [{"id": "TEST-1", "fix_versions": []}]
        with self.assertRaises(ValueError):
            self.read()
        (self.folder / "pip.exit").write_text("1")
        self.assertEqual(self.read(), [("pip-audit", "TEST-1", "sample-lib", "1", "UNRATED", False)])
