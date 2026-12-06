# Dependency and container audits

CI checks Python dependencies and both Dockerfile target images on dependency
or Dockerfile changes, and weekly on the default branch. Only public advisory
IDs are printed. No reports are uploaded, no images are published or run, and
no deployed configuration, finance data, or secrets are needed.

The Python audit currently resolves the checked-in requirements with Python
3.12. The container audit additionally scans what was actually installed in
each candidate image, including OS and Python library packages. This does not
make image builds reproducible: the base image tag and transitive dependency
versions are not locked. Pinning them with a reviewed update and regeneration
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
and run `pip-audit --strict -r requirements.txt`. To mirror the container check,
build each target, save the image, and run Trivy 0.77.0 with
`image --input <image.tar> --scanners vuln --pkg-types os,library --severity HIGH,CRITICAL`.
A local scan uses public advisory lookups; only run it on source/build artifacts
that contain no private data. See [pip-audit](https://github.com/pypa/pip-audit)
and [Trivy](https://trivy.dev/latest/docs/target/container_image/).
