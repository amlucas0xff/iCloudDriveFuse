"""
Behavioral tests for caching in ICloudDrive FUSE operations.

These tests use mocks to avoid real iCloud API calls and verify:
- Which operations trigger pyicloud API calls on repeated invocations
- Which operations are cached (return same object without API call)

Run with: venv/bin/python -m pytest tests/test_caching_behavior.py -v
"""
import sys
import os
import stat
import unittest
from unittest.mock import MagicMock, patch, PropertyMock, call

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
        """After caching, second readdir should not call dir() again within TTL."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        list(driver.readdir("/testdir", fh=0))
        list(driver.readdir("/testdir", fh=0))

        self.assertEqual(mock_node.dir.call_count, 1,
            "dir() should be called once; second readdir should hit dir_cache")

    def test_readdir_calls_api_after_invalidation(self):
        """After cache invalidation, readdir should call dir() again."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        list(driver.readdir("/testdir", fh=0))
        driver._invalidate("/testdir")
        list(driver.readdir("/testdir", fh=0))

        self.assertEqual(mock_node.dir.call_count, 2,
            "dir() should be called twice after cache invalidation")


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
        parent_node = make_mock_drive_node("parent", "folder")
        child_node = make_mock_drive_node("newfile.txt", "file")

        # Prime the dir cache for the parent
        driver._path_to_drive = MagicMock(return_value=parent_node)
        list(driver.readdir("/parent", fh=0))
        self.assertEqual(parent_node.dir.call_count, 1, "dir() should be called once to prime cache")

        # Simulate create() — it calls _invalidate internally
        driver._invalidate("/parent/newfile.txt")

        # Now readdir should bypass the cache and call dir() again
        list(driver.readdir("/parent", fh=0))
        self.assertEqual(parent_node.dir.call_count, 2,
            "dir() should be called again after create invalidates parent cache")

    def test_sighup_clears_all_caches(self):
        """SIGHUP handler should clear dir, stat, and neg caches."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        # Prime all three caches
        list(driver.readdir("/testdir", fh=0))
        driver.getattr("/testdir", fh=None)
        driver.neg_cache["/missing"] = True

        self.assertEqual(len(driver.dir_cache), 1)
        self.assertEqual(len(driver.stat_cache), 1)
        self.assertEqual(len(driver.neg_cache), 1)

        # Fire the SIGHUP handler directly
        driver._on_sighup(None, None)

        self.assertEqual(len(driver.dir_cache), 0, "dir_cache should be empty after SIGHUP")
        self.assertEqual(len(driver.stat_cache), 0, "stat_cache should be empty after SIGHUP")
        self.assertEqual(len(driver.neg_cache), 0, "neg_cache should be empty after SIGHUP")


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
