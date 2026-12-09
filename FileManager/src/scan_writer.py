"""The one thread that writes a scan's rows, in batched transactions (#98).

Before #98 each file cost two connections: one for the skip check and one to
insert the row, commit and close. Measured on the root NVMe, that was 9.22 ms a
file, and commits do not run in parallel, so it added to the run: about 41
hours for 16.3 million rows, even on a rescan that hashed nothing. One
connection that commits 1000 rows at a time cost 0.012 ms a file.

The hashing workers put each result on a bounded queue. This thread takes
them, and commits a batch at WRITE_BATCH_ROWS rows or WRITE_BATCH_SECONDS
after the first row of the batch, whichever comes first. Each batch is one
`db.record_scan_batch` call, which goes through `with_connection` like every
other statement (#10).

A file is counted as hashed, or its row as removed, only after its batch
commits (#57). If a batch fails, every file in it is counted as failed, with
the error, and none of them is counted as recorded.

If the process dies, the rows of the batch that did not commit are lost. The
files keep their old rows, or have none, so the next scan hashes them again.
"""

import logging
import threading
import time
from queue import Empty, Queue
from typing import Any

from src.db import record_scan_batch

WRITE_BATCH_ROWS = 1000
WRITE_BATCH_SECONDS = 1.0

# Two batches: the workers can fill the next batch while one commits, and a
# worker waits when the writer falls behind, as the walk does (#67).
WRITE_QUEUE_MAXSIZE = 2 * WRITE_BATCH_ROWS

STORE = 'store'
REMOVE = 'remove'

_STOP = None


class RowWriter:
    """Write the rows of one scan from one thread.

    Use it as a context manager: leaving the block puts the sentinel, commits
    the last batch and joins the thread, also when the block raises.
    """

    def __init__(self, db_path, tally, batch_rows=None, batch_seconds=None):
        self._db_path = db_path
        self._tally = tally
        # Read when the writer is made, not when the module is: a test sets
        # the module values to make small batches in a scan.
        self._batch_rows = batch_rows or WRITE_BATCH_ROWS
        self._batch_seconds = (WRITE_BATCH_SECONDS if batch_seconds is None
                               else batch_seconds)
        self._queue: Queue[tuple[str, str, Any] | None] = Queue(
            maxsize=WRITE_QUEUE_MAXSIZE)
        self._thread = threading.Thread(target=self._run, name="row-writer")
        self.batches = 0

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._queue.put(_STOP)
        self._thread.join()
        return False

    def store(self, path, hashed):
        """Record `hashed` (a FileHash) as the row of `path`."""
        self._queue.put((STORE, path, hashed))

    def remove(self, path):
        """Delete the row of `path`, a file below `--min-size` (#105)."""
        self._queue.put((REMOVE, path, None))

    def _run(self):
        batch: list[tuple[str, str, Any]] = []
        deadline = 0.0
        while True:
            timeout = (None if not batch
                       else max(0.0, deadline - time.monotonic()))
            try:
                item = self._queue.get(timeout=timeout)
            except Empty:
                self._commit(batch)
                batch = []
                continue
            if item is _STOP:
                self._commit(batch)
                return
            if not batch:
                deadline = time.monotonic() + self._batch_seconds
            batch.append(item)
            if len(batch) >= self._batch_rows:
                self._commit(batch)
                batch = []

    def _commit(self, batch):
        if not batch:
            return
        stores = [(path, hashed) for kind, path, hashed in batch
                  if kind == STORE]
        removals = [path for kind, path, _ in batch if kind == REMOVE]
        try:
            record_scan_batch(self._db_path, stores, removals)
        except Exception as e:
            # Every file in the batch, by name: none of their rows is in the
            # database, and a count without the names cannot be acted on.
            logging.error(f"A batch of {len(batch)} row(s) was not recorded: "
                          f"{e}")
            for _, path, _ in batch:
                logging.error(f"Not recorded: {path}")
                self._tally.record_failure(
                    path, f"not recorded, its batch of {len(batch)} failed: "
                          f"{e}")
            return
        self.batches += 1
        for path, hashed in stores:
            logging.info(f"PROCESSED: {path}")
            self._tally.record_hashed()
            self._tally.record_bytes(hashed.size)
        for path in removals:
            logging.info(f"REMOVED, below min size: {path}")
            self._tally.record_removed_below_min_size()
