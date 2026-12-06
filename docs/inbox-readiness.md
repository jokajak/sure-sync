# Shared inbox readiness

The OFX/QFX worker checks files found at startup, newly created files, and
the **destination** of a rename into its top-level inbox. It never
automatically imports temporary names, symlinks, or CSV files.

Configure the producer to write a temporary filename on the same share,
close the file, then rename it once to its final extension. Do not resume
editing the final file. Polls and the closing OFX marker can catch common
partial copies, but cannot prove completion if a writer resumes after the
quiet window, or if a mount hides changes in its metadata cache.

The guard requires three unchanged regular-file observations, one second
apart, within 30 seconds. The end of the OFX root must be visible in the
final 8 KiB; XML comments and processing instructions after the closing
tag are allowed. Older or truncated exports lacking a visible closing tag
are not passed to the parser.

A file that times out stays in the inbox and the worker emits a generic
`intake.deferred` status without its name. A later observed change to its
inode, size or timestamps triggers a new bounded attempt. Duplicate
notifications about an unchanged deferred or already attempted file do
not re-run it within the same worker process. If no change is observed, inspect the file locally and
re-export it with a complete OFX envelope, then publish it with a fresh
temporary-to-final rename. The time budget bounds polling, not a kernel
filesystem call blocked by an unresponsive share. No NAS was used in
the regression tests.
