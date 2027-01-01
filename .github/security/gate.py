"""Evaluate complete scan reports. No approval can authorize a production release."""
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path


def environment(event, ref):
    if event == "pull_request":
        return "development"
    if event in {"push", "workflow_dispatch"}:
        if ref == "refs/heads/staging":
            return "staging"
        if ref in {"refs/heads/deployment-hardening", "refs/heads/member1-development",
                   "refs/heads/member2-development", "refs/heads/member3-development"}:
            return "development"
    return "production"


def approvals(raw, digest, today):
    entries = json.loads(raw)
    if not isinstance(entries, list):
        raise ValueError("Expected a list of exceptions")
    if entries and hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Exception file lacks maintainer authorization")
    approved = set()
    for item in entries:
        fields = {"environment", "target", "scanner", "advisory", "package", "version",
                  "severity", "owner", "reviewer", "review_url", "reason", "mitigation",
                  "reviewed", "expires"}
        if set(item) != fields or not all(isinstance(v, str) and v.strip() for v in item.values()):
            raise ValueError("Incomplete exception")
        reviewed, expires = date.fromisoformat(item["reviewed"]), date.fromisoformat(item["expires"])
        if not reviewed <= today < expires or (expires - reviewed).days > 14:
            raise ValueError("Exception expired, future-dated or longer than 14 days")
        if (item["environment"] not in {"development", "staging"}
                or item["target"] not in {"production", "test"}
                or item["scanner"] not in {"pip-audit", "trivy"}
                or item["severity"] not in {"HIGH", "MEDIUM", "LOW", "UNKNOWN", "UNRATED"}
                or item["owner"].strip().lstrip("@").casefold() == item["reviewer"].strip().lstrip("@").casefold()
                or not re.fullmatch(r"https://github.com/Sahithya610/OwnBooks_CAS/pull/[1-9][0-9]*",
                                    item["review_url"])):
            raise ValueError("Invalid exception scope or review")
        approved.add(tuple(item[k] for k in ("environment", "target", "scanner", "advisory",
                                              "package", "version", "severity")))
    return approved


def _json_report(folder, filename, key, expected_type):
    path = folder / filename
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"Blocking security error: missing {filename}: {exc}") from exc
    try:
        report = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Blocking security error: invalid {filename}: malformed JSON") from exc
    if (not isinstance(report, dict) or key not in report
            or not isinstance(report[key], expected_type)):
        typename = expected_type.__name__
        raise ValueError(
            f"Blocking security error: invalid {filename}: expected JSON object with "
            f"a {typename} field named {key}")
    return report[key]


def _required_text(folder, filename):
    path = folder / filename
    try:
        return path.read_text().strip()
    except OSError as exc:
        raise ValueError(f"Blocking security error: missing {filename}: {exc}") from exc


def findings(folder):
    def normalized(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    try:
        package_lines = _required_text(folder, "packages.txt").splitlines()
        expected = sorted((normalized(name), version) for name, version in
                          (line.split("==", 1) for line in package_lines))
    except (ValueError, IndexError) as exc:
        raise ValueError(f"Blocking security error: invalid packages.txt: expected name==version lines") from exc
    packages = _json_report(folder, "pip-audit.json", "dependencies", list)
    try:
        custom = json.loads((folder / "custom-packages.json").read_bytes())
    except OSError as exc:
        raise ValueError(f"Blocking security error: missing custom-packages.json: {exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Blocking security error: invalid custom-packages.json: malformed JSON") from exc
    if not isinstance(custom, list):
        raise ValueError("Blocking security error: invalid custom-packages.json: expected a JSON list")
    if any(not isinstance(package, dict)
           or not isinstance(package.get("name"), str)
           or not isinstance(package.get("version"), str)
           or not isinstance(package.get("vulns"), list)
           for package in packages):
        raise ValueError("Blocking security error: invalid pip-audit.json: malformed dependency record")
    audited = [(normalized(p["name"]), p["version"]) for p in packages]
    custom_inventory = [(normalized(p["name"]), p["version"]) for p in custom]
    if (not expected or sorted(audited + custom_inventory) != expected
            or custom_inventory != [("pillow", "13.0.0.post1")]
            or any(set(p) != {"name", "version", "upstream_commit", "source_sha256", "patch_sha256"}
                   for p in custom)
            or any(p["upstream_commit"] != "f1d7ae17507a9131ee5f7599dd045a6ef4d40e08"
                   or not re.fullmatch(r"[0-9a-f]{64}", p["source_sha256"])
                   or not re.fullmatch(r"[0-9a-f]{64}", p["patch_sha256"])
                   for p in custom)):
        raise ValueError("Incomplete Python inventory")
    rows = []
    for package in packages:
        if "skip_reason" in package:
            raise ValueError("Unaudited Python package")
        for vuln in package["vulns"]:
            if (not isinstance(vuln, dict) or not isinstance(vuln.get("id"), str)
                    or not isinstance(vuln.get("fix_versions"), list)):
                raise ValueError("Blocking security error: invalid pip-audit.json: malformed vulnerability record")
            rows.append(("pip-audit", vuln["id"], normalized(package["name"]),
                         package["version"], "UNRATED", bool(vuln["fix_versions"])))
    if _required_text(folder, "pip.exit") != str(int(bool(rows))):
        raise ValueError("pip-audit exit status disagrees with report")
    results = _json_report(folder, "trivy.json", "Results", list)
    if any(not isinstance(result, dict) or not isinstance(result.get("Class"), str)
           for result in results):
        raise ValueError("Blocking security error: invalid trivy.json: malformed result record")
    if not {"os-pkgs", "lang-pkgs"} <= {r["Class"] for r in results}:
        raise ValueError("Trivy did not report both OS and language packages")
    for result in results:
        vulnerabilities = result.get("Vulnerabilities", [])
        if not isinstance(vulnerabilities, list):
            raise ValueError("Invalid Trivy result")
        for vuln in vulnerabilities:
            if (not isinstance(vuln, dict)
                    or not all(isinstance(vuln.get(field), str)
                               for field in ("VulnerabilityID", "PkgName", "InstalledVersion", "Severity"))):
                raise ValueError("Blocking security error: invalid trivy.json: malformed vulnerability record")
            rows.append(("trivy", vuln["VulnerabilityID"], vuln["PkgName"],
                         vuln["InstalledVersion"], vuln["Severity"], bool(vuln.get("FixedVersion"))))
    return rows


def evaluate(rows, approved, mode, target):
    for scanner, advisory, package, version, severity, fixed in rows:
        key = (mode, target, scanner, advisory, package, version, severity)
        trivy_blocking = scanner == "trivy" and severity in {"HIGH", "CRITICAL"}
        pip_blocking = scanner == "pip-audit"
        allowed = (scanner == "trivy" and mode in {"development", "staging"}
                   and not fixed and severity != "CRITICAL" and key in approved)
        yield {"scanner": scanner, "advisory": advisory, "package": package, "version": version,
               "severity": severity, "fix_available": fixed,
               "decision": "exception" if allowed else (
                   "block" if pip_blocking or trivy_blocking or fixed else "report")}


def main(folder, target):
    mode = environment(os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"])
    rows = findings(folder)
    approved = set()
    if mode != "production":
        approved = approvals(Path(__file__).with_name("exceptions.json").read_bytes(),
                             os.getenv("APPROVED_SHA256"), datetime.now(timezone.utc).date())
    decisions = list(evaluate(rows, approved, mode, target))
    blocked = sum(x["decision"] == "block" for x in decisions)
    report = {"environment": mode, "target": target, "blocked": blocked,
              "production_blocked": bool(blocked), "findings": decisions}
    (folder / "decisions.json").write_text(json.dumps(report, indent=2))
    print(f"{mode} / {target} - {len(rows)} findings, {blocked} blocked, "
          f"{len(rows) - blocked} non-blocking findings. Production blocked = {bool(blocked)}")
    for row in decisions:
        print(json.dumps(row))
    return int(bool(blocked))


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1]), sys.argv[2]))
    except ValueError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        sys.exit(1)
