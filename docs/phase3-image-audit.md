# Phase 3 local image audit

Docker Desktop reported 729,984,547 bytes for the Phase 2 application image
and 403,732,961 bytes for production after locking and patching the packaging
tools. The test image measured 451,926,466 bytes. These are local image sizes,
not registry transfer sizes.

## Open findings on 2026-12-31

Trivy 0.77.0 scanned exported production and test images with the same
downloaded vulnerability database. Both returned the same package findings.
This inventory covers the two application targets. PostgreSQL is a separate image.

| Source | Critical | High | Medium | Low | Unknown |
| --- | ---: | ---: | ---: | ---: | ---: |
| Debian 13.8 | 0 | 54 | 107 | 71 | 23 |
| Python | 0 | 1 | 2 | 1 | 0 |

Trivy reported no fixed Debian versions in this scan. Recheck the official
base digest and rebuild as fixes land. Investigate high findings before release.
Trivy flagged third-party software inventory data as potentially inaccurate.
It identified setuptools 70.3.0 in the packaged inventory. pip's vendor list
and CycloneDX file reference that version. The active setuptools distribution
is 84.2.1. Track the bundled component separately. The three setuptools
findings are CVE-2025-47273, CVE-2026-59890 and GHSA-xmj3-9gf7-h52w.

pip-audit 2.10.1 checked 49 installed distributions in production and 56
in test. Both retained CVE-2026-137940 in Pillow 13.0.0, also reported by
Trivy. No fixed version was listed. No direct application use of ImageMath
was found. Recheck upstream and rebuild when patched. Both security gates
would fail with these results.

## High findings grouped by advisory

| Advisory | Packages |
| --- | --- |
| CVE-2025-47273 | setuptools |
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
