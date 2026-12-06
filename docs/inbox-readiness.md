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

A file that times out stays in the inbox and the worker logs
`intake.deferred file=<label> reason=not_ready retry=on_change_or_rename`,
where `<label>` is the opaque per-run file label also used by the processor
and the dashboard (for example `ofx#3f9a-2c1b`); the real name only appears
in `LOG_SENSITIVE` output. A later observed change to its inode, size or
timestamps triggers a new bounded attempt. Duplicate notifications about an
unchanged deferred or already attempted file do not re-run it within the
same worker process. The time budget bounds polling, not a kernel
filesystem call blocked by an unresponsive share. No NAS was used in the
regression tests.

## Quarantine of statements that never become ready

A deferred file that stays unchanged (same inode, size and timestamps) for
`INTAKE_QUARANTINE_SECONDS` (default `600`) is moved to `failed/`, the same
folder and `Failed <timestamp> <name>` naming the processor uses for parse
errors, with a random suffix if that name is taken. Typical causes are a
truncated download that stopped changing, or junk or NUL bytes after
`</OFX>`. The worker logs `intake.quarantined file=<label>
error=intake_incomplete` and the dashboard counts it as a failed file with
that error code. A quarantined file is never parsed and nothing is sent to
Sure. Set `INTAKE_QUARANTINE_SECONDS=0` (or a negative value) to keep such
files in the inbox indefinitely.

The move reuses the archive helper: it opens the file without following
symlinks, copies it into a private staging file next to the destination and
publishes it with a no-replace hard link before removing the input. It
also refuses to move anything but the exact object (device, inode, size,
timestamps) whose unchanged state started the quiet period. If the file was
changed or swapped just before the move, it is not quarantined: it is
observed again and its quiet period restarts.

A stuck file produces no filesystem events, so the worker's main loop calls
a sweep of deferred files about every `INTAKE_QUARANTINE_SECONDS / 10`
seconds (at least 1, at most 30). For an unchanged file a sweep costs one
`lstat`; only a file whose signature changed is observed again with the
full stability policy, like a modify event.

The dashboard shows the number of currently deferred statements
(`deferred` in `/api/stats`). It describes the running worker and is reset
when the worker starts.

To recover a quarantined statement, inspect it locally and re-export it
with a complete OFX envelope, then publish it into the inbox with a fresh
temporary-to-final rename.

## Restarts

The startup scan takes a single quick look at each existing statement:
three samples one second apart, without waiting up to the 30 s timeout.
Complete files are processed as before; files that are not ready yet are
left deferred for change events and the sweep. A restart therefore costs
about two seconds per inbox statement, however many are stuck. Quarantine
timing is kept in memory, so a restart starts each file's quiet period
again.
