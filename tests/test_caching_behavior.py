"""
Behavioral tests for caching in ICloudDrive FUSE operations.

These tests use mocks to avoid real iCloud API calls and verify:
- Which operations trigger pyicloud API calls on repeated invocations
- Which operations are cached (return same object without API call)

Run with: venv/bin/python -m pytest tests/test_caching_behavior.py -v
"""
import io
import sys
import os
import stat
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from iCloudDriveFuse import ICloudDrive


def make_mock_drive_node(name="testdir", node_type="folder", size=0):
    """Create a mock pyicloud DriveNode."""
    node = MagicMock()
    node.type = node_type
    node.size = size
    node.name = name
    node.data = {"directChildrenCount": 2, "docwsid": "fake-id"}
    node.date_last_open = None
    node.date_changed = None
    node.date_modified = None
    node.dir.return_value = ["file1.txt", "file2.txt"]
    return node


def make_mock_drive_node_with_children(name="parent", children_names=None):
    """Create a parent folder node whose get_children() returns real child nodes."""
    if children_names is None:
        children_names = ["file1.txt", "file2.txt"]
    parent = make_mock_drive_node(name, "folder")
    children = [make_mock_drive_node(n, "file", size=100) for n in children_names]
    parent.get_children.return_value = children
    return parent


def make_driver():
    """Create ICloudDrive with all iCloud API calls mocked out."""
    with patch("iCloudDriveFuse.netrc") as mock_netrc, \
         patch("iCloudDriveFuse.PyiCloudService") as mock_api_cls:

        mock_netrc.netrc.return_value.authenticators.return_value = (
            "test@example.com", None, "password"
        )
        mock_api = MagicMock()
        mock_api_cls.return_value = mock_api

        driver = ICloudDrive()
        driver._api = mock_api
        driver.drive = mock_api.drive
        return driver, mock_api


class TestReaddirCachingBehavior(unittest.TestCase):

    def test_readdir_uses_cache_on_second_call(self):
        """After caching, second readdir should not call get_children() again within TTL."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node_with_children()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        list(driver.readdir("/testdir", fh=0))
        list(driver.readdir("/testdir", fh=0))

        self.assertEqual(mock_node.get_children.call_count, 1,
            "get_children() should be called once; second readdir should hit dir_cache")

    def test_readdir_calls_api_after_invalidation(self):
        """After cache invalidation, readdir should call get_children() again."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node_with_children()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        list(driver.readdir("/testdir", fh=0))
        driver._invalidate("/testdir")
        list(driver.readdir("/testdir", fh=0))

        self.assertEqual(mock_node.get_children.call_count, 2,
            "get_children() should be called twice after cache invalidation")


class TestGetAttrCachingBehavior(unittest.TestCase):

    def test_getattr_uses_cache_on_second_call(self):
        """After caching, second getattr should not traverse tree."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        driver.getattr("/testdir", fh=None)
        driver.getattr("/testdir", fh=None)

        self.assertEqual(driver._path_to_drive.call_count, 1,
            "_path_to_drive should be called once; second getattr should hit stat_cache")

    def test_getattr_calls_api_after_invalidation(self):
        """After cache invalidation, getattr should traverse tree again."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        driver.getattr("/testdir", fh=None)
        driver._invalidate("/testdir")
        driver.getattr("/testdir", fh=None)

        self.assertEqual(driver._path_to_drive.call_count, 2,
            "_path_to_drive should be called twice after cache invalidation")


class TestCacheInvalidationOnWrite(unittest.TestCase):

    def test_create_invalidates_parent_dir(self):
        """After create(), readdir on the parent should not use cached listing."""
        driver, mock_api = make_driver()
        parent_node = make_mock_drive_node_with_children("parent")

        # Prime the dir cache for the parent
        driver._path_to_drive = MagicMock(return_value=parent_node)
        list(driver.readdir("/parent", fh=0))
        self.assertEqual(parent_node.get_children.call_count, 1,
            "get_children() should be called once to prime cache")

        # Simulate create() — it calls _invalidate internally
        driver._invalidate("/parent/newfile.txt")

        # Now readdir should bypass the cache and call get_children() again
        list(driver.readdir("/parent", fh=0))
        self.assertEqual(parent_node.get_children.call_count, 2,
            "get_children() should be called again after create invalidates parent cache")

    def test_sighup_clears_all_caches(self):
        """SIGHUP handler should clear dir, stat, neg, and pending_writes caches."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        # Prime all four caches
        list(driver.readdir("/testdir", fh=0))
        driver.getattr("/testdir", fh=None)
        driver.neg_cache["/missing"] = True
        driver.pending_writes["/testdir/new.txt"] = {"name": "new.txt", "type": "file"}

        self.assertEqual(len(driver.dir_cache), 1)
        self.assertEqual(len(driver.stat_cache), 1)
        self.assertEqual(len(driver.neg_cache), 1)
        self.assertEqual(len(driver.pending_writes), 1)

        # Fire the SIGHUP handler directly
        driver._on_sighup(None, None)

        self.assertEqual(len(driver.dir_cache), 0, "dir_cache should be empty after SIGHUP")
        self.assertEqual(len(driver.stat_cache), 0, "stat_cache should be empty after SIGHUP")
        self.assertEqual(len(driver.neg_cache), 0, "neg_cache should be empty after SIGHUP")
        self.assertEqual(len(driver.pending_writes), 0, "pending_writes should be empty after SIGHUP")

    def test_sighup_clears_read_buffers(self):
        """SIGHUP must clear all in-flight read buffers."""
        driver, _ = make_driver()
        buf = io.BytesIO(b"stale content")
        driver._read_buffers[42] = buf
        driver._on_sighup(None, None)
        self.assertEqual(len(driver._read_buffers), 0,
            "_read_buffers must be empty after SIGHUP")


class TestReaddirStatWarming(unittest.TestCase):

    def test_readdir_warms_stat_cache_for_children(self):
        """readdir() should pre-populate stat_cache for each child."""
        driver, mock_api = make_driver()
        parent = make_mock_drive_node_with_children("testdir")
        driver._path_to_drive = MagicMock(return_value=parent)

        list(driver.readdir("/testdir", fh=0))

        self.assertIn("/testdir/file1.txt", driver.stat_cache,
            "stat_cache should contain warmed entry for file1.txt")
        self.assertIn("/testdir/file2.txt", driver.stat_cache,
            "stat_cache should contain warmed entry for file2.txt")

    def test_readdir_warming_clears_neg_cache_for_children(self):
        """If a child was in neg_cache, readdir() should clear it."""
        driver, mock_api = make_driver()
        parent = make_mock_drive_node_with_children("testdir")
        driver._path_to_drive = MagicMock(return_value=parent)

        # Prime neg_cache as if we had previously gotten ENOENT
        driver.neg_cache["/testdir/file1.txt"] = True

        list(driver.readdir("/testdir", fh=0))

        self.assertNotIn("/testdir/file1.txt", driver.neg_cache,
            "neg_cache entry should be cleared when child appears in readdir")

    def test_warmed_stat_prevents_path_to_drive_on_getattr(self):
        """After readdir() warms stat_cache, getattr() for a child must not call _path_to_drive."""
        driver, mock_api = make_driver()
        parent = make_mock_drive_node_with_children("testdir")
        driver._path_to_drive = MagicMock(return_value=parent)

        list(driver.readdir("/testdir", fh=0))

        # Now mock _path_to_drive to track subsequent calls
        driver._path_to_drive = MagicMock(return_value=parent)
        driver.getattr("/testdir/file1.txt")

        driver._path_to_drive.assert_not_called()


class TestNodeToStat(unittest.TestCase):

    def test_folder_node_returns_dir_mode(self):
        driver, mock_api = make_driver()
        node = make_mock_drive_node("mydir", "folder", size=0)
        st = driver._node_to_stat(node)
        self.assertEqual(st["st_mode"], stat.S_IFDIR | 0o755)
        self.assertEqual(st["st_uid"], driver.uid)
        self.assertEqual(st["st_gid"], driver.gid)
        self.assertEqual(st["st_size"], 0)

    def test_file_node_returns_reg_mode(self):
        driver, mock_api = make_driver()
        node = make_mock_drive_node("readme.txt", "file", size=1234)
        st = driver._node_to_stat(node)
        self.assertEqual(st["st_mode"], stat.S_IFREG | 0o644)
        self.assertEqual(st["st_size"], 1234)

    def test_timestamps_default_to_zero_when_none(self):
        driver, mock_api = make_driver()
        node = make_mock_drive_node("f", "file")
        # make_mock_drive_node already sets all dates to None
        st = driver._node_to_stat(node)
        self.assertEqual(st["st_atime"], 0)
        self.assertEqual(st["st_ctime"], 0)
        self.assertEqual(st["st_mtime"], 0)


class TestPendingWriteTraversal(unittest.TestCase):

    def test_path_to_drive_uses_pending_write_when_child_not_listed_yet(self):
        driver, _ = make_driver()

        parent = MagicMock()
        parent.connection = MagicMock()
        parent.__getitem__.side_effect = KeyError("stale children")

        driver.drive = MagicMock()
        driver.drive.__getitem__.return_value = parent

        driver.pending_writes["/Documents/new.txt"] = {
            "name": "new.txt",
            "type": "file",
            "size": 11,
            "docwsid": "DOC::1",
            "drivewsid": "DOC::1",
            "zone": "com.apple.CloudDocs",
            "etag": "E1",
        }

        node = driver._path_to_drive("/Documents/new.txt")

        self.assertEqual(node.name, "new.txt")
        self.assertEqual(node.type, "file")


class TestReadContentCaching(unittest.TestCase):

    def test_open_returns_integer_fh(self):
        """open() must return an integer file handle."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=100)
        driver._path_to_drive = MagicMock(return_value=mock_node)
        fh = driver.open("/readme.txt", os.O_RDONLY)
        self.assertIsInstance(fh, int)

    def test_open_registers_buffer_slot(self):
        """open() must create an entry in _read_buffers for the returned fh."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=100)
        driver._path_to_drive = MagicMock(return_value=mock_node)
        fh = driver.open("/readme.txt", os.O_RDONLY)
        self.assertIn(fh, driver._read_buffers)
        self.assertIsNone(driver._read_buffers[fh])

    def test_release_removes_buffer_slot(self):
        """release() must remove the fh entry from _read_buffers."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=100)
        driver._path_to_drive = MagicMock(return_value=mock_node)
        fh = driver.open("/readme.txt", os.O_RDONLY)
        driver.release("/readme.txt", fh)
        self.assertNotIn(fh, driver._read_buffers)

    def test_read_fetches_full_content_on_first_call(self):
        """First read() must call dh.open() to download the file content."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=26)
        full_content = b"abcdefghijklmnopqrstuvwxyz"
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.raw.read.return_value = full_content
        mock_node.open.return_value = mock_response
        driver._path_to_drive = MagicMock(return_value=mock_node)

        fh = driver.open("/readme.txt", os.O_RDONLY)
        result = driver.read("/readme.txt", 4, 0, fh)

        mock_node.open.assert_called_once()
        self.assertEqual(result, b"abcd")

    def test_read_serves_slice_from_buffer_on_second_call(self):
        """Second read() must NOT call dh.open() again — serve from buffer."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=26)
        full_content = b"abcdefghijklmnopqrstuvwxyz"
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.raw.read.return_value = full_content
        mock_node.open.return_value = mock_response
        driver._path_to_drive = MagicMock(return_value=mock_node)

        fh = driver.open("/readme.txt", os.O_RDONLY)
        driver.read("/readme.txt", 4, 0, fh)   # first call — fetches
        result = driver.read("/readme.txt", 4, 4, fh)  # second call — cache hit

        self.assertEqual(mock_node.open.call_count, 1,
            "dh.open() must be called only once; second read must use buffer")
        self.assertEqual(result, b"efgh")

    def test_read_uses_range_header_when_fh_not_registered(self):
        """read() with an unregistered fh must use the Range-header fallback path."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=26)
        full_content = b"abcdefghijklmnopqrstuvwxyz"
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.raw.read.return_value = full_content[0:4]
        mock_node.open.return_value = mock_response
        driver._path_to_drive = MagicMock(return_value=mock_node)

        # Call read() with fh=9999 which was never registered via open()
        result = driver.read("/readme.txt", 4, 0, 9999)

        # Must have called dh.open() with a Range header (kwargs or args)
        call_kwargs = mock_node.open.call_args
        self.assertIsNotNone(call_kwargs, "dh.open() must be called for fallback path")
        passed_headers = call_kwargs[1].get("headers") or (call_kwargs[0][0] if call_kwargs[0] else None)
        self.assertIsNotNone(passed_headers, "Range headers must be passed in fallback path")
        self.assertEqual(result, full_content[0:4])

    def test_read_after_release_raises_or_refetches(self):
        """After release(), the buffer is gone. A new open() is required."""
        driver, _ = make_driver()
        mock_node = make_mock_drive_node("readme.txt", "file", size=26)
        full_content = b"abcdefghijklmnopqrstuvwxyz"
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.raw.read.return_value = full_content
        mock_node.open.return_value = mock_response
        driver._path_to_drive = MagicMock(return_value=mock_node)

        fh = driver.open("/readme.txt", os.O_RDONLY)
        driver.read("/readme.txt", 4, 0, fh)
        driver.release("/readme.txt", fh)

        # After release the fh is gone; a new open+read cycle must re-fetch
        fh2 = driver.open("/readme.txt", os.O_RDONLY)
        driver.read("/readme.txt", 4, 0, fh2)
        self.assertEqual(mock_node.open.call_count, 2,
            "After release+reopen, dh.open() must be called again")


    def test_open_beyond_cap_falls_back_to_range_requests(self):
        """When _read_cache_max is exceeded, extra fhs must still work via fallback."""
        driver, _ = make_driver()
        driver._read_cache_max = 2  # force tiny cap

        full_content = b"abcdefghijklmnopqrstuvwxyz"

        def make_node():
            node = make_mock_drive_node("f.txt", "file", size=26)
            mock_response = MagicMock()
            mock_response.__enter__ = MagicMock(return_value=mock_response)
            mock_response.__exit__ = MagicMock(return_value=False)
            mock_response.raw.read.side_effect = lambda *args: full_content[:args[0]] if args else full_content
            node.open.return_value = mock_response
            return node

        nodes = [make_node() for _ in range(3)]
        fhs = []
        for i, node in enumerate(nodes):
            driver._path_to_drive = MagicMock(return_value=node)
            fh = driver.open(f"/f{i}.txt", os.O_RDONLY)
            fhs.append((fh, node, f"/f{i}.txt"))

        # All three opens must succeed
        self.assertEqual(len(fhs), 3)

        # Reading from any of them must return valid data
        for fh, node, path in fhs:
            driver._path_to_drive = MagicMock(return_value=node)
            data = driver.read(path, 4, 0, fh)
            self.assertEqual(len(data), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
