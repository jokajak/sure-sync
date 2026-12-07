# Dependency and container audits

CI checks both the base and optional PostgreSQL Python dependencies and scans
the worker and web images in each build variant. It runs when a
`pyproject.toml` or a runtime lock, the Dockerfile, or the audit workflow changes, and weekly
on the default branch. The reports print only public advisory IDs. No reports are uploaded, no images are published or run, and
no deployed configuration, finance data, or secrets are needed.

The Python audit checks the exact versions in the hash-pinned lock each
variant installs: `requirements.lock` for the default images and
`requirements-postgres.lock` (base requirements plus the driver) for the
PostgreSQL variant, where it also confirms that psycopg was included. The
container audit scans OS and Python library packages installed in the default
images and in images built with `--build-arg INSTALL_POSTGRES=true`. The base
image is pinned by digest; see [dependencies.md](dependencies.md) for how
locks and digests are regenerated and updated.

Findings are initially **report-only**: a scanner failure, invalid result or
failed image build fails the check, but an advisory does not. Triage any Python
finding and HIGH/CRITICAL container findings: confirm the affected package and
version in the stage, favor a supported fixed package/base image, and verify
the next scan. If a fix must wait, record the advisory ID, affected stage,
justification, mitigation, owner, and expiry in a tracked maintenance issue.
Retest at expiry; do not add blanket ignores. Once an initial baseline has been
reviewed, add a gate for new actionable findings separately.

For local testing, install the audit tools in a virtual environment with
`python -m pip install --group audit`. Then run `pip-audit --strict --disable-pip --require-hashes -r requirements.lock`
and the same with `-r requirements-postgres.lock`. To mirror
the container check, build each target once with defaults and once with
`--build-arg INSTALL_POSTGRES=true`, save the images, and run Trivy 0.77.0 with
`image --input <image.tar> --scanners vuln --pkg-types os,library --severity HIGH,CRITICAL`.
A local scan uses public advisory lookups; only run it on source/build artifacts
that contain no private data. See [pip-audit](https://github.com/pypa/pip-audit)
and [Trivy](https://trivy.dev/latest/docs/target/container_image/).
