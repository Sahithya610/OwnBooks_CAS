# Phase 3 image security review

## Upstream remediation verification on 2027-01-01

The official Pillow fix is merged in
[Pillow pull request 10641](https://github.com/python-pillow/Pillow/pull/10641)
at commit `f1d7ae17507a9131ee5f7599dd045a6ef4d40e08`. PyPI still exposes
13.0.0 as the newest release and does not publish a fixed release. The image
therefore applies that exact upstream patch to the hash-verified
13.0.0 source archive and installs the resulting local distribution as
`Pillow 13.0.0.post1`. The source archive SHA-256 is
`cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510` and the
patch SHA-256 is
`53975af1d4e10057ac91a745343b91dc259d60ce4ee101f68459c107fedce035`.
The build dependency `pybind11 3.1.0` is also hash locked.

Two clean no-cache builds produced the same wheel SHA-256
`19900bd6201f08ac9340cdd6707f7301b7f67d5083f518b171ea23ac719bccef`.
`SOURCE_DATE_EPOCH=0` normalizes wheel timestamps. The official regression
test for ImageMath division and modulo passes, and pdfplumber imports against
the patched distribution. This is a source backport, not a falsified upstream
release version. The custom inventory is recorded separately so pip-audit
cannot mistake it for a PyPI release.

Fresh pip-audit scans report zero findings for all public distributions in
both images. Trivy reports no language-package finding for the patched Pillow
wheel. The Debian findings remain and continue to block the gate.

The selected runtime remains the digest-pinned official Python 3.11 slim
Trixie image. Alpine passed native smoke checks but would change the libc
runtime, UBI is a separate distribution family, and distroless cannot run the
current migration and provisioning entry points. Bookworm produced more
findings, including two critical matches. Trixie signed indexes offered zero
upgrades and util-linux `2.41.5-0+deb13u1` remains the candidate version.

The fresh scan found 55 HIGH records in each image, all without a Trivy fixed
version. The checked-in exception registry contains 110 exact development
records: one for every HIGH package finding in each image. They expire on
2027-01-14 and use the independent reviewer role
`independent-security-reviewer`; a maintainer must verify the reviewer and
approve the exact file hash before setting the repository variable. No
production approval is granted by this file.

## Fresh scan results on 2027-01-01

Each image was scanned with Trivy 0.77.0 using the current downloaded
database. Runtime image libraries required by the patched Pillow build add OS
package inventory, so the total OS matches are higher than the prior scan.
This is not a Debian vulnerability reduction.

| Image | Critical | High | Medium | Low | Unknown | Total | Distinct advisories |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| production | 0 | 55 | 129 | 100 | 24 | 308 | 185 |
| test | 0 | 55 | 129 | 100 | 24 | 308 | 185 |

The security gate blocks the 55 HIGH records for each image and reports the
remaining 253 records. The 17 distinct High severity Debian advisories remain
open in the Debian tracker with no fixed Trixie version. They are inventory
findings and are not treated as resolved.

## Security checks and approval procedure

The checked-in [exception list](../.github/security/exceptions.json) contains
only the 110 exact, unfixed HIGH records from the fresh scans. pip-audit
findings always block. In development and staging, only an exact approved
non-CRITICAL Trivy record with no fixed version may become an exception.
Trivy reports every severity; Critical, fixed-version, and unapproved HIGH
findings block. Production ignores the exception registry and blocks all
findings.

| Trigger | Policy |
| --- | --- |
| Pull requests to main, pushes or manual runs on deployment-hardening and the three member development branches | Development |
| Pushes or manual runs on staging | Staging |
| Main, tags, published releases and other refs | Production, no exceptions |

The matrix targets `production` and `test` describe Docker images. The event
and ref determine the policy independently. A development pass for the
production image cannot authorize release. Require both strict matrix checks
on the exact release commit before promotion. Protect the workflow, gate,
approval file, repository variable and release refs with maintainer review.
The repository contains no deployment job. A check triggered after GitHub
release publication cannot prevent publication by itself.

1. Review the two raw reports in the `security-<target>-<attempt>` artifact.
   Each artifact also contains the package inventory, pip exit status and
   decisions when evaluation completes. Missing or incomplete scans fail CI.
   The gate verifies inventory coverage and checks pip-audit exit 1 against
   actual findings. Both scanners still run when the other reports findings.
2. For a demonstrated upstream blocker, submit a separate review with a
   named owner and independent reviewer. Record the upstream evidence,
   practical exposure and compensating controls. Use synthetic data only
   in development and staging. Never approve a production deployment.
3. Each JSON array entry needs all of the following string fields. Copy
   exact identifiers from the corresponding decision. No wildcards apply.

   | Fields | Required values |
   | --- | --- |
   | `environment`, `target` | development or staging, and production or test image |
   | `scanner`, `advisory`, `package`, `version`, `severity` | Exact scanner record. pip-audit uses UNRATED. Each scanner needs its own review |
   | `owner`, `reviewer`, `review_url` | Distinct accounts and the OwnBooks_CAS review PR URL |
   | `reason`, `mitigation` | Upstream status, justification and enforced safeguards |
   | `reviewed`, `expires` | UTC dates in YYYY-MM-DD format, at most 14 days apart. The expiry date itself is blocked |

4. Only after verifying actual sign-off, a maintainer authorizes the exact
   reviewed file bytes via the Actions repository variable
   `UPSTREAM_EXCEPTIONS_SHA256`. Compute the digest from the reviewed Git
   blob, avoiding local line ending conversion. For example, in Bash run
   `git show HEAD:.github/security/exceptions.json | sha256sum`.
   The gate checks the digest and review fields. It cannot independently
   verify the identities behind a PR. Restrict variable administration.
   An edited file alone grants no approvals. The maintainer must set the
   variable only after independently reviewing the 110 entries.
5. Recheck upstream at least weekly. Remove obsolete entries and repeat
   review for every renewal or change. Clear the variable to revoke all
   nonempty approvals. Expired or future-dated records invalidate the list.
   Rerun checks before promotion. A previous green run does not re-evaluate
   itself on expiry.

Run `python -I -m unittest discover -s .github/security` to exercise the
policy using synthetic records. The original scan details follow.

## CI remediation on 2026-12-31

[Run 52953984606](https://github.com/Sahithya610/OwnBooks_CAS/actions/runs/52953984606)
at `b1bc891` passed Python and Docker verification. The production and test
security jobs both failed. The table compares those logs with local clean
builds. Counts apply to each image separately and include repeated advisories
on different packages. PostgreSQL images are outside these two jobs.

| Trivy package findings | Critical | High | Medium | Low | Unknown | Total | Distinct advisories |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Before | 0 | 55 | 109 | 72 | 23 | 259 | 150 |
| After | 0 | 54 | 108 | 71 | 23 | 256 | 147 |

Trivy 0.77.0 used database schema 2 updated at 07:08 UTC and downloaded at
11:17 UTC on December 31. Its next update was due January 1 at 07:08 UTC.
pip-audit 2.10.1 still reports one Pillow advisory per image. Both gates
remain blocking. No exclusions or threshold changes were applied.

## Python findings

The hash-verified pip 26.3.1 wheel contains a setuptools 70.3.0 inventory entry
for its vendored `pkg_resources` subset. The three affected implementations
are absent from that subset. The installed setuptools distribution is 84.2.1.

| Inventory finding | Trivy severity | Affected operation | First fixed |
| --- | --- | --- | --- |
| [CVE-2025-47273](https://github.com/advisories/GHSA-5rjg-fvgr-3xxf) | High | PackageIndex download | 78.1.1 |
| [CVE-2026-59890](https://github.com/advisories/GHSA-h35f-9h28-mq5c) | Medium | macOS source manifest handling | 83.0.0 |
| [GHSA-xmj3-9gf7-h52w](https://github.com/advisories/GHSA-xmj3-9gf7-h52w) | Low | Windows legacy wheel installation | 84.1.0 |

Both targets install hashed wheels, run `pip check` and uninstall pip.
The final images do not support in-place pip installs. Rebuild to change
dependencies. CI enumerates installed distributions with `importlib.metadata`
and audits all 48 production and 55 test distributions. Regenerating the
two Python 3.11 locks with uv left all versions and hashes unchanged.

[Pillow CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
is medium severity. The affected range includes every release through 13.0.0,
which remains the latest PyPI release. pdfplumber 0.11.11 requires Pillow
>=13.0.0. The runtime now uses the reproducible 13.0.0.post1 wheel built from
the official merged patch described above. The ImageMath division and modulo
regression tests pass. Keep the local backport until Pillow publishes a
release containing the same fix, then replace it with the official release
after repeating the scans.

## Debian 13.8

The official Python 3.11 slim digest still matches the Dockerfile. After a
fresh signed index update, APT offered zero upgrades. The Bookworm alternative
(`python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254`)
had 88 high and two critical OS findings with the same scanner database.

The [Debian tracker](https://security-tracker.debian.org/tracker/) lists all
17 high advisories below as open for Trixie. Trivy provided no Debian fixed
versions. These are installed package matches. Exploitability through the
application has not been established. APT marks util-linux 2.41.5-0+deb13u1,
bsdutils, dpkg, ncurses-base, ncurses-bin and perl-base essential.
Python's SQLite extension links to libsqlite3-0. Keep the non-root user,
restrict access to untrusted input and avoid privileged containers. Recheck
security updates, pin the patched base and rescan before release.

Releasing with any remaining blockers requires an explicit maintainer risk
decision. No exception has been granted or configured.

## High findings grouped by advisory

| Advisory | Packages |
| --- | --- |
| CVE-2025-69720 | libncursesw6, libtinfo6, ncurses-base, ncurses-bin |
| CVE-2026-119373 | libsqlite3-0 |
| CVE-2026-119374 | libsqlite3-0 |
| CVE-2026-119379 | libsqlite3-0 |
| CVE-2026-119586 | libsqlite3-0 |
| CVE-2026-146838 | libc-bin, libc6 |
| CVE-2026-154739 | libsqlite3-0 |
| CVE-2026-154740 | libsqlite3-0 |
| CVE-2026-159452 | libsqlite3-0 |
| CVE-2026-16742 | libsystemd0, libudev1 |
| CVE-2026-54369 | libacl1 |
| CVE-2026-76642 | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux |
| CVE-2026-78408 | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux |
| CVE-2026-78409 | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux |
| CVE-2026-78410 | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux |
| CVE-2026-91094 | dpkg |
| CVE-2026-9538 | perl-base |

## Other open Debian findings

The same base-image mitigation applies to these package groups.

| Severity | Packages | Advisories |
| --- | --- | --- |
| Medium | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux | CVE-2026-3184 |
| Medium | gcc-14-base, libgcc-s1, libstdc++6 | CVE-2026-102010, CVE-2026-114690, CVE-2026-114691, CVE-2026-115455, CVE-2026-125709, CVE-2026-95619 |
| Medium | libacl1 | CVE-2026-54370 |
| Medium | libattr1 | CVE-2026-54371 |
| Medium | libbz2-1.0 | CVE-2026-42250 |
| Medium | libc-bin, libc6 | CVE-2026-145112, CVE-2026-146837, CVE-2026-148716 |
| Medium | libpam-modules, libpam-modules-bin, libpam-runtime, libpam0g | CVE-2026-54411 |
| Medium | libsqlite3-0 | CVE-2026-119371, CVE-2026-119372, CVE-2026-119375, CVE-2026-119376, CVE-2026-119378, CVE-2026-119591, CVE-2026-145576, CVE-2026-145577, CVE-2026-152923, CVE-2026-154741, CVE-2026-154742, CVE-2026-156327, CVE-2026-156328, CVE-2026-156329, CVE-2026-156330, CVE-2026-156331, CVE-2026-156332, CVE-2026-156333, CVE-2026-156334, CVE-2026-156335, CVE-2026-159445, CVE-2026-159446, CVE-2026-159447, CVE-2026-159448, CVE-2026-159449, CVE-2026-159450, CVE-2026-159451, CVE-2026-159453, CVE-2026-159454, CVE-2026-159455, CVE-2026-159456, CVE-2026-159457, CVE-2026-159458, CVE-2026-159459, CVE-2026-159460, CVE-2026-50812, CVE-2026-50813 |
| Medium | libssl3t64, openssl, openssl-provider-legacy | CVE-2026-107495, CVE-2026-133887, CVE-2026-136763, CVE-2026-72896, CVE-2026-95690 |
| Medium | libsystemd0, libudev1 | CVE-2026-15059 |
| Medium | perl-base | CVE-2026-139841, CVE-2026-139842, CVE-2026-139843, CVE-2026-139845, CVE-2026-148636, CVE-2026-151128, CVE-2026-151129, CVE-2026-15534, CVE-2026-40558, CVE-2026-82560 |
| Medium | tar | CVE-2026-18477, CVE-2026-18508, CVE-2026-5704 |
| Low | apt, libapt-pkg7.0 | CVE-2011-3374 |
| Low | bash | TEMP-0841856-B18BAF |
| Low | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login, mount, util-linux | CVE-2022-0563 |
| Low | coreutils | CVE-2017-18018, CVE-2025-5278, CVE-2026-56391, CVE-2026-56392 |
| Low | dash | CVE-2026-102473, CVE-2026-102474 |
| Low | diffutils | CVE-2026-53910 |
| Low | gcc-14-base, libgcc-s1, libstdc++6 | CVE-2026-115456 |
| Low | libc-bin, libc6 | CVE-2010-4756, CVE-2018-20796, CVE-2019-1010022, CVE-2019-1010023, CVE-2019-1010024, CVE-2019-1010025, CVE-2019-9192 |
| Low | libncursesw6, libtinfo6, ncurses-base, ncurses-bin | CVE-2025-6141 |
| Low | libpam-modules, libpam-modules-bin, libpam-runtime, libpam0g | CVE-2026-137898 |
| Low | libsqlite3-0 | CVE-2021-45346, CVE-2025-70873, CVE-2026-119377 |
| Low | libssl3t64, openssl, openssl-provider-legacy | CVE-2026-120664, CVE-2026-121481 |
| Low | libsystemd0, libudev1 | CVE-2013-4392, CVE-2023-31437, CVE-2023-31438, CVE-2023-31439 |
| Low | login.defs, passwd | CVE-2007-5686, CVE-2024-56433, TEMP-0628843-DBAD28 |
| Low | perl-base | CVE-2011-4116 |
| Low | sysvinit-utils | TEMP-0517018-A83CE6 |
| Low | tar | CVE-2005-2541, TEMP-0290435-0B57B5 |
| Unknown | liblzma5 | TEMP-0000000-071C74, TEMP-0000000-6EAC3E, TEMP-0000000-BA0480 |
| Unknown | libseccomp2 | TEMP-0000000-402D17, TEMP-0000000-414660, TEMP-0000000-43231F, TEMP-0000000-AE2C66, TEMP-0000000-ED49F3, TEMP-0000000-F88C7E, TEMP-0000000-FCA4C0 |
| Unknown | libsqlite3-0 | CVE-2026-159502, CVE-2026-159503, CVE-2026-159504, CVE-2026-161338, CVE-2026-161339, CVE-2026-162305, CVE-2026-162306, CVE-2026-162307, CVE-2026-162312, CVE-2026-162442, CVE-2026-162672 |
| Unknown | perl-base | CVE-2026-147836, CVE-2026-147837 |
