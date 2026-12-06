# Dependency and container audits

CI checks Python dependencies and both Dockerfile target images on dependency
or Dockerfile changes, and weekly on the default branch. Only public advisory
IDs are printed. No reports are uploaded, no images are published or run, and
no deployed configuration, finance data, or secrets are needed.

The Python audit checks the exact versions in the hash-pinned locks
(`requirements.lock` and `requirements-postgres.lock`) that the image and CI
install. The container audit additionally scans what was actually installed in
each candidate image, including OS and Python library packages. The base image
is pinned by digest; see [dependencies.md](dependencies.md) for how locks and
digests are regenerated and updated by Renovate.

Findings are initially **report-only**: a scanner failure, invalid result or
failed image build fails the check, but an advisory does not. Triage any Python
finding and HIGH/CRITICAL container findings: confirm the affected package and
version in the stage, favor a supported fixed package/base image, and verify
the next scan. If a fix must wait, record the advisory ID, affected stage,
justification, mitigation, owner, and expiry in a tracked maintenance issue.
Retest at expiry; do not add blanket ignores. Once an initial baseline has been
reviewed, add a gate for new actionable findings separately.

For local testing use an isolated virtual environment for `pip-audit==2.10.1`
and run
`pip-audit --strict --disable-pip --require-hashes -r requirements.lock -r requirements-postgres.lock`. To mirror the container check,
build each target, save the image, and run Trivy 0.77.0 with
`image --input <image.tar> --scanners vuln --pkg-types os,library --severity HIGH,CRITICAL`.
A local scan uses public advisory lookups; only run it on source/build artifacts
that contain no private data. See [pip-audit](https://github.com/pypa/pip-audit)
and [Trivy](https://trivy.dev/latest/docs/target/container_image/).
