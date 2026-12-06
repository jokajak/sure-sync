# Dependency and container audits

CI checks both the base and optional PostgreSQL Python dependencies and scans
the worker and web images in each build variant. It runs when either
requirements file, the Dockerfile, or the audit workflow changes, and weekly
on the default branch. The reports print only public advisory IDs. No reports are uploaded, no images are published or run, and
no deployed configuration, finance data, or secrets are needed.

The Python audit resolves the checked-in requirements with Python 3.12. The
PostgreSQL variant resolves both requirements files together and confirms that
psycopg was included. The container audit scans OS and Python library packages
installed in the default images and in images built with
`--build-arg INSTALL_POSTGRES=true`. The base image tag and transitive
dependencies are not locked, so builds are not yet reproducible. Pinning them with a reviewed update and regeneration
process remains follow-up work.

Findings are initially **report-only**: a scanner failure, invalid result or
failed image build fails the check, but an advisory does not. Triage any Python
finding and HIGH/CRITICAL container findings: confirm the affected package and
version in the stage, favor a supported fixed package/base image, and verify
the next scan. If a fix must wait, record the advisory ID, affected stage,
justification, mitigation, owner, and expiry in a tracked maintenance issue.
Retest at expiry; do not add blanket ignores. Once an initial baseline has been
reviewed, add a gate for new actionable findings separately.

For local testing use an isolated virtual environment for `pip-audit==2.10.1`
and run `pip-audit --strict -r requirements.txt` and
`pip-audit --strict -r requirements.txt -r requirements-postgres.txt`. To mirror
the container check, build each target once with defaults and once with
`--build-arg INSTALL_POSTGRES=true`, save the images, and run Trivy 0.77.0 with
`image --input <image.tar> --scanners vuln --pkg-types os,library --severity HIGH,CRITICAL`.
A local scan uses public advisory lookups; only run it on source/build artifacts
that contain no private data. See [pip-audit](https://github.com/pypa/pip-audit)
and [Trivy](https://trivy.dev/latest/docs/target/container_image/).
