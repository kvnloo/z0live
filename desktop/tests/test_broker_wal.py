"""broker.db must keep one -wal/-shm pair for the life of a Store.

Closing the last SQLite connection checkpoints and deletes -wal/-shm; the next
connect() re-creates them. With one short-lived connection per call that churn
cost the live core ~2 GB/h of SSD writes (tek t_49328b40, z0 t_3558bc60).
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop.core import Store


def generation(path):
    """(dev, inode) of the file, or None when it is absent."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)


class BrokerWalTests(unittest.TestCase):
    def setUp(self):
        selected = patch("z0live_desktop.voice_runtime.load_plan", return_value=None)
        selected.start()
        self.addCleanup(selected.stop)
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        self.device = self.store.authenticate(self.store.pair("wal device"))

    def test_thousand_calls_keep_one_wal_and_shm(self):
        wal = Path(str(self.store.path) + "-wal")
        shm = Path(str(self.store.path) + "-shm")
        seen = {"wal": set(), "shm": set()}
        absent = {"wal": 0, "shm": 0}
        for i in range(1000):
            if i % 10 == 0:  # mix in writes; the live SSE loop is mostly reads
                self.store.publish(f"note {i}", source=f"wal-test-{i}")
            self.store.inbox(self.device, 0)
            for name, path in (("wal", wal), ("shm", shm)):
                gen = generation(path)
                if gen is None:
                    absent[name] += 1
                else:
                    seen[name].add(gen)
        self.assertEqual(absent, {"wal": 0, "shm": 0}, "-wal/-shm were unlinked between calls")
        self.assertEqual(len(seen["wal"]), 1, "-wal was re-created")
        self.assertEqual(len(seen["shm"]), 1, "-shm was re-created")

    def test_close_releases_files(self):
        self.store.inbox(self.device, 0)
        self.store.close()
        self.store.close()  # idempotent
        self.assertIsNone(generation(str(self.store.path) + "-wal"))
        self.assertIsNone(generation(str(self.store.path) + "-shm"))


if __name__ == "__main__":
    unittest.main()
