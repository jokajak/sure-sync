# Shared inbox readiness

The standalone readiness helper is preparation for #16. It is not yet wired
into the live watcher while #26 is changing the accepted file formats. Its
tests use synthetic local files and Watchdog event objects, not a NAS.

The existing worker should use the same guard on startup, creation events,
and the **destination** of rename events. Configure the producer to write a
temporary name on the same share, close the file, then rename it once to
its final extension. Do not resume editing the final file. Polls and the
closing OFX marker can catch common partial copies, but cannot prove
completion if a writer resumes after the quiet window, or if a mount
hides changes in its metadata cache. Do not claim readiness on a timeout.

By default the guard requires three unchanged regular-file observations, one
second apart, within 30 seconds, and a closing OFX tag at the end of the
file. It ignores temporary names and symlinks, and takes an explicit known
format list. A deferred file stays in the inbox for retry/review; integration
must schedule rechecks or give the operator a clear deferred status rather
than importing or archiving it as failed. The time budget bounds polling,
not a kernel filesystem call blocked by an unresponsive shared mount.
