"""
Behavioral tests for caching in ICloudDrive FUSE operations.

These tests use mocks to avoid real iCloud API calls and verify:
- Which operations trigger pyicloud API calls on repeated invocations
- Which operations are cached (return same object without API call)

Run with: venv/bin/python -m pytest tests/test_caching_behavior.py -v
"""
import sys
import os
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

    def test_readdir_calls_api_every_time(self):
        """readdir should (currently) call the iCloud API on every invocation."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        mock_api.drive.__getitem__ = MagicMock(return_value=mock_node)

        # Patch _path_to_drive to return our mock node
        driver._path_to_drive = MagicMock(return_value=mock_node)

        # Call readdir twice
        list(driver.readdir("/testdir", fh=0))
        list(driver.readdir("/testdir", fh=0))

        # Currently: dir() is called on the node each time
        # After caching: second call should NOT call dir() again within TTL
        dir_call_count = mock_node.dir.call_count
        print(f"\n  readdir: dir() called {dir_call_count} times for 2 readdir calls")
        # Document current behavior (expected to be 2 = no caching)
        self.assertEqual(dir_call_count, 2,
            "EXPECTED FAILURE: readdir currently has no cache. "
            "This test documents the baseline — fix by adding dir_cache.")


class TestGetAttrCachingBehavior(unittest.TestCase):

    def test_getattr_traverses_path_every_time(self):
        """getattr should (currently) traverse the pyicloud tree on every call."""
        driver, mock_api = make_driver()
        mock_node = make_mock_drive_node()
        driver._path_to_drive = MagicMock(return_value=mock_node)

        # Call getattr twice for same path
        driver.getattr("/testdir", fh=None)
        driver.getattr("/testdir", fh=None)

        traversal_count = driver._path_to_drive.call_count
        print(f"\n  getattr: _path_to_drive called {traversal_count} times for 2 getattr calls")
        self.assertEqual(traversal_count, 2,
            "EXPECTED FAILURE: getattr currently has no cache. "
            "This test documents the baseline — fix by adding stat_cache.")


class TestCacheInvalidationOnWrite(unittest.TestCase):

    def test_create_invalidates_parent_dir(self):
        """After create(), readdir on the parent should reflect the new file."""
        driver, mock_api = make_driver()
        parent_node = make_mock_drive_node("parent", "folder")
        driver._path_to_drive = MagicMock(return_value=parent_node)

        # After create, the parent dir listing should be fresh
        # This test will pass only after write-through invalidation is implemented
        print("\n  create invalidation: no write-through cache invalidation exists yet")
        # Placeholder: this test will be expanded when caching is added
        self.assertTrue(True, "Placeholder for write-through invalidation test")


if __name__ == "__main__":
    unittest.main(verbosity=2)
