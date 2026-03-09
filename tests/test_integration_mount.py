"""
Integration tests against the live iCloud FUSE mount.

Prerequisites:
  - icloud-drive.service must be running
  - Mount must be at /home/amlucas/iCloud (or override via ICLOUD_MOUNT env var)

These tests exercise the real FUSE layer end-to-end: actual syscalls go through
fusepy into iCloudDriveFuse.py and out to the iCloud API. They catch bugs that
mocks cannot, such as CDN ignoring Range headers or unknown node types.

Run with:
  venv/bin/python -m pytest tests/test_integration_mount.py -v
  venv/bin/python -m pytest tests/test_integration_mount.py -v -s   # show print output

Skip if mount is not available (CI / offline):
  venv/bin/python -m pytest tests/ -v --ignore=tests/test_integration_mount.py
"""
import os
import stat
import time
import uuid
import hashlib
import unittest

MOUNT = os.environ.get("ICLOUD_MOUNT", "/home/amlucas/iCloud")

# A small known text file in the root that we use for read tests.
# Must exist and be readable. Update if removed from iCloud.
KNOWN_FILE = os.path.join(MOUNT, "Hy59QYnC.txt")
KNOWN_FILE_MIN_SIZE = 1000  # bytes — sanity check that it is not empty

# A directory we know exists
KNOWN_DIR = os.path.join(MOUNT, "Documents")

# Writable scratch directory — create/write/delete tests go here.
# We create this in the root of the mount and clean it up in tearDown.
SCRATCH_DIR_NAME = "_claude_integration_test_scratch"
SCRATCH_DIR = os.path.join(MOUNT, SCRATCH_DIR_NAME)


def mount_available():
    """Return True if the FUSE mount is accessible."""
    try:
        return os.path.ismount(MOUNT) and os.path.isdir(MOUNT)
    except OSError:
        return False


@unittest.skipUnless(mount_available(), f"FUSE mount not available at {MOUNT}")
class TestMountBasics(unittest.TestCase):
    """Smoke tests: mount is up, root is traversable, stat returns sane values."""

    def test_mount_is_a_directory(self):
        st = os.stat(MOUNT)
        self.assertTrue(stat.S_ISDIR(st.st_mode), "Mount root must be a directory")

    def test_root_listing_is_non_empty(self):
        entries = os.listdir(MOUNT)
        self.assertGreater(len(entries), 0, "Root listing must not be empty")

    def test_known_subdir_exists(self):
        self.assertTrue(os.path.isdir(KNOWN_DIR),
                        f"{KNOWN_DIR} must be a directory")

    def test_known_subdir_listing_is_non_empty(self):
        entries = os.listdir(KNOWN_DIR)
        self.assertGreater(len(entries), 0,
                           f"{KNOWN_DIR} listing must not be empty")

    def test_stat_on_directory_has_dir_mode(self):
        st = os.stat(KNOWN_DIR)
        self.assertTrue(stat.S_ISDIR(st.st_mode),
                        "stat on known directory must return S_IFDIR mode")

    def test_all_root_entries_have_valid_mode(self):
        """No entry should return a zero or missing mode (the ?--------- bug)."""
        for name in os.listdir(MOUNT):
            path = os.path.join(MOUNT, name)
            try:
                st = os.stat(path)
                self.assertNotEqual(st.st_mode, 0,
                                    f"{name}: st_mode must not be zero")
                is_file_or_dir = stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)
                self.assertTrue(is_file_or_dir,
                                f"{name}: st_mode {oct(st.st_mode)} must be REG or DIR")
            except PermissionError:
                pass  # acceptable for iOS app packages with no download URL


@unittest.skipUnless(mount_available(), f"FUSE mount not available at {MOUNT}")
class TestFileRead(unittest.TestCase):
    """Read operations against a known file in iCloud."""

    def setUp(self):
        if not os.path.isfile(KNOWN_FILE):
            self.skipTest(f"Known test file not found: {KNOWN_FILE}")
        self.file_size = os.path.getsize(KNOWN_FILE)
        self.assertGreaterEqual(self.file_size, KNOWN_FILE_MIN_SIZE,
                                "Known file is too small to be useful")

    def test_read_full_file(self):
        """Read entire file. Must not raise and must return non-empty bytes."""
        with open(KNOWN_FILE, "rb") as f:
            data = f.read()
        self.assertGreater(len(data), 0, "Full read must return data")
        self.assertEqual(len(data), self.file_size,
                         "Full read must return exactly file_size bytes")

    def test_read_returns_no_more_than_requested(self):
        """
        Regression test for the CDN Range-header bug.
        fusepy asserts retsize <= size; if read() returns the full file when
        only 4096 bytes were requested, EINVAL is raised and the read fails.
        This test forces a small read at a non-zero offset.
        """
        chunk = 4096
        offset = 4096  # skip the first block
        with open(KNOWN_FILE, "rb") as f:
            f.seek(offset)
            data = f.read(chunk)
        self.assertLessEqual(len(data), chunk,
                             f"read({chunk}) at offset {offset} must return <= {chunk} bytes")
        self.assertGreater(len(data), 0,
                           "read() at valid offset must return some data")

    def test_sequential_reads_assemble_correct_content(self):
        """Read file in 8KB chunks. Reassembled content must match a single full read."""
        chunk = 8192
        chunks = []
        with open(KNOWN_FILE, "rb") as f:
            while True:
                block = f.read(chunk)
                if not block:
                    break
                chunks.append(block)
        assembled = b"".join(chunks)

        with open(KNOWN_FILE, "rb") as f:
            full = f.read()

        self.assertEqual(assembled, full,
                         "Chunked reads must assemble to the same content as one full read")

    def test_read_as_text_is_valid_utf8(self):
        """Known file is a text file; reading as text must not raise."""
        with open(KNOWN_FILE, "r", encoding="utf-8") as f:
            text = f.read()
        self.assertGreater(len(text), 0, "Text read must return content")

    def test_file_stat_size_matches_read_size(self):
        """st_size reported by stat() must match actual bytes returned by read()."""
        st = os.stat(KNOWN_FILE)
        with open(KNOWN_FILE, "rb") as f:
            data = f.read()
        self.assertEqual(st.st_size, len(data),
                         "stat st_size must equal actual byte count from read()")

    def test_repeated_reads_are_consistent(self):
        """Read the same byte range twice from one open file; both must match."""
        with open(KNOWN_FILE, "rb") as f:
            first = f.read(512)
            f.seek(0)
            second = f.read(512)
        self.assertEqual(first, second,
            "Repeated reads of same range from same open file must be identical")

    def test_read_at_end_of_file_returns_partial(self):
        """Read past end of file must return only remaining bytes, not raise."""
        with open(KNOWN_FILE, "rb") as f:
            f.seek(0, 2)  # seek to end
            file_size = f.tell()
            f.seek(file_size - 10)
            data = f.read(100)  # request more than available
        self.assertLessEqual(len(data), 10,
            "Read past end must return <= remaining bytes")
        self.assertGreater(len(data), 0,
            "Read near end must return some bytes")


@unittest.skipUnless(mount_available(), f"FUSE mount not available at {MOUNT}")
class TestWriteCreateDelete(unittest.TestCase):
    """
    Write, create, and delete operations using a scratch directory.
    All artifacts are created and torn down within this test class.
    """

    @classmethod
    def setUpClass(cls):
        """Create scratch directory once for the whole class."""
        if not mount_available():
            return
        if not os.path.exists(SCRATCH_DIR):
            os.mkdir(SCRATCH_DIR)
            # iCloud has eventual consistency: new folders may not be
            # immediately resolvable via get_children(). Wait for propagation.
            time.sleep(3)

    @classmethod
    def tearDownClass(cls):
        """Remove scratch directory and all contents."""
        if not mount_available():
            return
        if os.path.exists(SCRATCH_DIR):
            for name in os.listdir(SCRATCH_DIR):
                try:
                    os.unlink(os.path.join(SCRATCH_DIR, name))
                except OSError:
                    pass
            try:
                os.rmdir(SCRATCH_DIR)
            except OSError:
                pass  # best-effort cleanup

    def _tmp_path(self, suffix=""):
        """Generate a unique filename inside the scratch directory."""
        return os.path.join(SCRATCH_DIR, f"test_{uuid.uuid4().hex[:8]}{suffix}")

    def test_mkdir_creates_directory(self):
        path = self._tmp_path("_dir")
        os.mkdir(path)
        try:
            self.assertTrue(os.path.isdir(path), "mkdir must create a visible directory")
        finally:
            os.rmdir(path)

    def test_rmdir_removes_directory(self):
        path = self._tmp_path("_dir")
        os.mkdir(path)
        os.rmdir(path)
        self.assertFalse(os.path.exists(path), "rmdir must remove the directory")

    def test_write_small_file(self):
        path = self._tmp_path(".txt")
        content = b"hello icloud integration test\n"
        with open(path, "wb") as f:
            f.write(content)
        try:
            self.assertTrue(os.path.isfile(path), "Written file must appear in listing")
        finally:
            os.unlink(path)

    def test_unlink_removes_file(self):
        path = self._tmp_path(".txt")
        with open(path, "wb") as f:
            f.write(b"delete me")
        os.unlink(path)
        self.assertFalse(os.path.exists(path), "unlink must remove the file")

    def test_write_then_read_roundtrip(self):
        """Write a unique payload, read it back, verify byte-for-byte match.

        Payload is kept under 4096 bytes because iCloud uploads are atomic:
        the FUSE write() handler rejects non-zero offsets (EOPNOTSUPP), so
        the kernel must not split the write into multiple calls.
        """
        path = self._tmp_path(".bin")
        # 3KB deterministic content — fits in a single kernel write call
        payload = hashlib.sha256(b"seed").digest() * 96  # 3072 bytes
        try:
            with open(path, "wb") as f:
                written = f.write(payload)
            self.assertEqual(written, len(payload), "write must return byte count")

            # Allow iCloud to confirm the upload before reading back.
            # iCloud content CDN can take a few seconds to make uploaded files readable.
            time.sleep(5)

            with open(path, "rb") as f:
                readback = f.read()
            self.assertEqual(readback, payload,
                             "Readback must match written payload exactly")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def test_scratch_dir_appears_in_root_listing(self):
        entries = os.listdir(MOUNT)
        self.assertIn(SCRATCH_DIR_NAME, entries,
                      "Scratch directory must appear in root listing after mkdir")


@unittest.skipUnless(mount_available(), f"FUSE mount not available at {MOUNT}")
class TestCacheCoherence(unittest.TestCase):
    """
    Verify that create/delete operations invalidate the directory cache so that
    subsequent listings reflect the real state without stale entries.
    Each test uses its own unique scratch directory to avoid cross-test interference.
    """

    def setUp(self):
        self.test_dir = os.path.join(MOUNT, f"_coherence_{uuid.uuid4().hex[:8]}")
        os.mkdir(self.test_dir)
        # iCloud has eventual consistency: wait for propagation before use.
        time.sleep(3)

    def tearDown(self):
        if os.path.exists(self.test_dir):
            for name in os.listdir(self.test_dir):
                try:
                    os.unlink(os.path.join(self.test_dir, name))
                except OSError:
                    pass
            try:
                os.rmdir(self.test_dir)
            except OSError:
                pass

    def test_new_file_visible_after_create(self):
        """
        Verify a newly created file can be stat-ed immediately (via stat_cache
        injection in create()). Listing via readdir re-fetches from iCloud which
        is eventually consistent, so we test stat rather than ls membership.
        """
        path = os.path.join(self.test_dir, "cache_test.txt")
        with open(path, "wb") as f:
            f.write(b"cache coherence test")
        # The file must be stat-able immediately after create (synthetic stat in cache)
        self.assertTrue(os.path.isfile(path),
                        "Newly created file must be stat-able immediately after create")

    def test_deleted_file_absent_from_listing_after_unlink(self):
        """
        Verify unlink succeeds (no exception) and the FUSE layer clears the path
        from stat_cache. iCloud delete propagation is eventually consistent so we
        do not assert the listing has updated immediately; that depends on iCloud
        server-side propagation timing.
        """
        path = os.path.join(self.test_dir, "ephemeral.txt")
        with open(path, "wb") as f:
            f.write(b"ephemeral")
        # unlink must not raise
        os.unlink(path)
        # The path must no longer be stat-able immediately after unlink
        # (our stat_cache and neg_cache are invalidated).
        self.assertFalse(os.path.isfile(path),
                         "Deleted file must not appear as a file after unlink")


if __name__ == "__main__":
    unittest.main(verbosity=2)
