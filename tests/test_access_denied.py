"""macOS refusing WhatsApp Desktop's database ("authorization denied") must give a clear error,
and fall back to the linked device when it already holds messages.
Run: python3 -m unittest tests.test_access_denied
"""
import sqlite3, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wa_source  # noqa: E402


def refuse(*a, **k):
    raise sqlite3.DatabaseError("authorization denied")


class AccessDenied(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        wa_source._readable.update(at=0, v=None, t=None)
        wa_source._present.update(at=0, v=None)
        self.addCleanup(self.tmp.cleanup)

    def test_clear_error(self):
        with mock.patch.object(wa_source.sqlite3, "connect", refuse):
            with self.assertRaises(wa_source.AccessDeniedError) as c:
                wa_source.connect("desktop", self.data)
        self.assertIn("Full Disk Access", str(c.exception))
        self.assertIn("מכשיר מקושר", str(c.exception))

    def test_other_errors_pass_through(self):
        def broken(*a, **k):
            raise sqlite3.DatabaseError("file is not a database")
        with mock.patch.object(wa_source.sqlite3, "connect", broken):
            with self.assertRaises(sqlite3.DatabaseError) as c:
                wa_source.connect("desktop", self.data)
        self.assertNotIsInstance(c.exception, wa_source.AccessDeniedError)

    def test_falls_back_to_linked_store(self):
        (self.data / "linked").mkdir()
        (self.data / "linked" / "store.db").write_bytes(b"")
        with mock.patch.object(wa_source, "desktop_present", lambda: True), \
             mock.patch.object(wa_source.sqlite3, "connect", refuse), \
             mock.patch.dict("os.environ", {"CRM_SOURCE": ""}):
            self.assertEqual(wa_source.active(self.data), "linked")

    def test_no_store_keeps_desktop_so_the_error_shows(self):
        with mock.patch.object(wa_source, "desktop_present", lambda: True), \
             mock.patch.object(wa_source.sqlite3, "connect", refuse), \
             mock.patch.dict("os.environ", {"CRM_SOURCE": ""}):
            self.assertEqual(wa_source.active(self.data), "desktop")

    def test_readable_desktop_stays_primary(self):
        (self.data / "linked").mkdir()
        (self.data / "linked" / "store.db").write_bytes(b"")
        db = self.data / "desk.sqlite"
        con = sqlite3.connect(db); con.execute("CREATE TABLE ZWACHATSESSION (Z_PK)"); con.commit(); con.close()
        with mock.patch.object(wa_source, "desktop_present", lambda: True), \
             mock.patch.object(wa_source, "DESKTOP_DB", db), \
             mock.patch.dict("os.environ", {"CRM_SOURCE": ""}):
            self.assertEqual(wa_source.active(self.data), "desktop")


if __name__ == "__main__":
    unittest.main()
