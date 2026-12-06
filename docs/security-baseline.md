# Sure Sync security baseline

This is a **proposed release checklist**, not an audit result or a claim of
[OWASP ASVS 5.0.0](https://asvs.owasp.org/) compliance. The controls below
apply to the existing dashboard and future browser uploads unless marked
otherwise. Check off an item only when the relevant change and evidence have
been reviewed. Keep the worker-only deployment available without a dashboard.

## Trust boundaries

- **Browser → private ingress → dashboard/API.** Users and browsers are
  untrusted until authenticated and authorized. An identity provider or proxy
  may authenticate users; the application still needs to enforce who can
  read financial data or change state. Status pages, background API requests
  and polling share the same boundary as normal page loads.
- **Browser, CLI or shared disk → import worker.** Bank statements, filenames,
  account identifiers, CSV profiles and file metadata are untrusted input,
  even when the source is a trusted person or a local share. Browser uploads
  are future work. Parsing and preview should not grant permission to deliver.
- **Dashboard and worker → database and archives.** Source files, logs,
  database records, temporary files and backups can contain sensitive
  financial data. Treat them as private even when they don't contain a secret.
  The database and private file store are not browser-facing services.
- **Worker → configured Sure API.** Treat the endpoint and any redirects as
  a separate trust boundary. Put credentials only on the component that
  requires them. No bank aggregation, telemetry, remote parsing, or automatic
  third-party egress is required for imports.
- **Deployment and maintenance.** Operators who control the host or database
  can access that environment's data. Review access to backups and diagnostics
  separately. This baseline does not make a compromised host trustworthy.

## Controls and evidence

The section numbers refer to the
[OWASP ASVS 5.0.x index](https://cheatsheetseries.owasp.org/IndexASVS.html).
Test using disposable fixtures, a local mock Sure server, and synthetic
identity and account records.

| Area | Control to verify | Evidence and owner |
| --- | --- | --- |
| Private deployment (V12.2–V12.3, V13.2) | Default to loopback-only host publishing for local use. For a LAN or cluster, use authenticated HTTPS ingress and keep the dashboard backend private. If it accepts proxy identity, accept it only through explicitly trusted proxies and have ingress replace any client-provided identity headers. Keep database access private and constrain worker egress to the configured Sure API and other necessary local services; validate HTTPS certificates and don't forward credentials across origins. | Deployment review [#20](https://github.com/jokajak/sure-sync/issues/20): confirm the intended ingress works and that an untrusted client cannot reach the backend directly or assume a proxy identity. Confirm a mock approved destination receives the request and other origins don't get credentials. |
| Authentication and authorization (V6.3, V6.8, V7.2, V8.2–V8.3) | Deny by default across page routes and API reads and writes, including account mappings, transaction or reconciliation data, logs, and stats. Require a server-verified identity and explicit permission for sensitive operations, not just a hidden button. Keep any unauthenticated health response minimal and free of data. | Dashboard maintainers [#25](https://github.com/jokajak/sure-sync/issues/25): maintain a route/method authorization matrix. Check that no session, expired session, and an unauthorized identity get no protected data or state change. Check the authorized path too, including object ownership where applicable. |
| Browser request and content safety (V1.2, V3.2–V3.5, V4.1) | Keep reads free of side effects. For cookie-authenticated writes, require CSRF protection on all state-changing endpoints, including background requests and uploads. Use secure, HTTP-only session cookies with an appropriate SameSite policy; don't rely on SameSite or CORS alone. Preserve contextual template escaping, render untrusted labels as text, and opt out of browser/proxy caching for sensitive responses. | Dashboard maintainers [#25](https://github.com/jokajak/sure-sync/issues/25): test rejection of unauthorized-origin or invalid-token writes and confirm no state changes; check that authorized writes succeed. Review response headers and that imported descriptions display as text. |
| File intake and staged delivery (V2.2, V5.2–V5.4) | Apply bounded request, file, row, and parser resource limits. Allow only supported, validated content; don't trust extension or claimed MIME by itself. Store with server-managed names outside web/public paths, without overwriting originals or serving them directly. Use the same parser rules for CLI, share and browser intake. Stage imports until authorization and validation succeed; preview must not write to Sure. | Upload owner [#17](https://github.com/jokajak/sure-sync/issues/17) and intake owner [#16](https://github.com/jokajak/sure-sync/issues/16): exercise valid formats, mismatched/unsupported files, malformed or oversized inputs, replay, and confirmation. Assert denied input leaves no unwanted file, delivery or data mutation. |
| Least privilege and secrets (V13.3–V13.4, V14.2) | Use separate permissions for the runtime role and database migrations when practical. Keep Sure credentials out of the browser/dashboard if it does not need them. Use the narrowest practical Sure key and volume/database grants. Keep secrets out of images, environment examples, frontend assets, process logs, and diagnostics. Run containers as non-root with only required writable mounts and no host admin socket. | Deployment owner [#20](https://github.com/jokajak/sure-sync/issues/20) and privacy owner [#15](https://github.com/jokajak/sure-sync/issues/15): inspect manifests and run with a restricted test identity. Verify privileges suffice for intended work and do not permit unrelated access. |
| Privacy, retention, and recovery (V14.1–V14.3, V16.2–V16.5) | Inventory originals, staging, failed files, archives, database, caches, logs and backups. Retain each only as long as needed for the chosen policy. Restrict permissions and protect backups at rest. Record operations using safe identifiers and status, not API keys, raw bank content, balances, or account details. Use redacted client errors. Document expiration and restore procedures, including what deletion does not remove from backups. | Privacy owner [#15](https://github.com/jokajak/sure-sync/issues/15) and deployment owner [#20](https://github.com/jokajak/sure-sync/issues/20): review error and logging outputs using synthetic records; exercise expiry and private backup restoration in an isolated environment. |

## Contributor review checklist

- [ ] Inventory any newly exposed page, API route, background request,
  filesystem path or outbound request; update the boundary and its owner.
- [ ] Record how the expected success and denial outcomes were verified.
  Confirm denied requests cannot read protected data or change state.
- [ ] Review data handling for each new field, including telemetry, error
  responses, logs, storage permissions and retention. Add synthetic
  regression coverage in the corresponding implementation issue.
- [ ] Before deploying outside the operator's machine, review the resolved
  ingress, authorization, credentials, volume access and backup evidence for
  the actual deployment. Don't treat a private subnet as an auth control.
- [ ] Keep public issues and fixtures free of real exports, credentials,
  sensitive findings and exploit reproductions. Report sensitive findings
  privately to the maintainer through a verified private channel.

Related guidance: [OWASP file upload](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html),
[authorization](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html),
[CSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html),
and [logging](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html).
