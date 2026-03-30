"""
Tests for buffered write support in ICloudDrive FUSE.

The kernel sends file data as multiple write() calls with increasing offsets.
The driver must buffer these chunks and upload the complete file on release().

Run with: venv/bin/python -m pytest tests/test_buffered_write.py -v
"""
import io
import sys
import os
import stat
import errno
import unittest
from unittest.mock import MagicMock, patch, call

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from iCloudDriveFuse import ICloudDrive
from fuse import FuseOSError


def make_mock_drive_node(name="testdir", node_type="folder", size=0):
    """Create a mock pyicloud DriveNode."""
    node = MagicMock()
    node.type = node_type
    node.size = size
    node.name = name
    node.data = {"directChildrenCount": 2, "docwsid": "fake-id", "items": []}
    node.date_last_open = None
    node.date_changed = None
    node.date_modified = None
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


class TestBufferedWrite(unittest.TestCase):
    """Write calls with non-zero offset must succeed (not raise EOPNOTSUPP)."""

    def _setup_driver_with_folder(self):
        driver, mock_api = make_driver()
        parent_node = make_mock_drive_node("parent", "folder")
        driver._path_to_drive = MagicMock(return_value=parent_node)
        driver._upload_file = MagicMock(return_value={
            "name": "video.mp4",
            "type": "file",
            "size": 0,
            "docwsid": "doc-123",
            "drivewsid": "drive-123",
            "zone": "com.apple.CloudDocs",
            "etag": "",
        })
        return driver, parent_node

    def test_write_at_nonzero_offset_succeeds(self):
        """write() with offset > 0 must not raise EOPNOTSUPP.

        This is the exact bug: cp sends chunks at increasing offsets,
        and the old code rejected anything with offset != 0.
        """
        driver, _ = self._setup_driver_with_folder()
        fh = driver.create("/video.mp4", 0o644)

        chunk1 = b"A" * 4096
        chunk2 = b"B" * 4096

        driver.write("/video.mp4", chunk1, 0, fh)
        # This is the call that was failing with EOPNOTSUPP
        written = driver.write("/video.mp4", chunk2, 4096, fh)

        self.assertEqual(written, 4096)

    def test_sequential_writes_accumulate_in_buffer(self):
        """Multiple write() calls must accumulate data, not upload each chunk."""
        driver, _ = self._setup_driver_with_folder()
        fh = driver.create("/video.mp4", 0o644)

        chunk1 = b"A" * 4096
        chunk2 = b"B" * 4096
        chunk3 = b"C" * 2048

        driver.write("/video.mp4", chunk1, 0, fh)
        driver.write("/video.mp4", chunk2, 4096, fh)
        driver.write("/video.mp4", chunk3, 8192, fh)

        # No upload should happen during write -- only on release
        driver._upload_file.assert_not_called()

    def test_release_uploads_complete_file(self):
        """release() must upload the fully assembled file to iCloud."""
        driver, parent_node = self._setup_driver_with_folder()

        # Capture the uploaded bytes before release() closes the buffer.
        captured = {}
        original_upload = driver._upload_file
        def capture_upload(parent, file_in):
            file_in.seek(0)
            captured["data"] = file_in.read()
            captured["name"] = file_in.name
            file_in.seek(0)
            return original_upload(parent, file_in)
        driver._upload_file = capture_upload

        fh = driver.create("/video.mp4", 0o644)

        chunk1 = b"AAAA"
        chunk2 = b"BBBB"
        driver.write("/video.mp4", chunk1, 0, fh)
        driver.write("/video.mp4", chunk2, 4, fh)

        driver.release("/video.mp4", fh)

        self.assertEqual(captured["data"], b"AAAABBBB")
        self.assertEqual(captured["name"], "video.mp4")

    def test_stat_reflects_buffered_size_before_release(self):
        """getattr() on a file being written should reflect bytes written so far."""
        driver, _ = self._setup_driver_with_folder()
        fh = driver.create("/video.mp4", 0o644)

        driver.write("/video.mp4", b"X" * 1000, 0, fh)
        driver.write("/video.mp4", b"Y" * 500, 1000, fh)

        st = driver.getattr("/video.mp4")
        self.assertEqual(st["st_size"], 1500)

    def test_write_returns_length_of_data_written(self):
        """Each write() call must return the number of bytes it accepted."""
        driver, _ = self._setup_driver_with_folder()
        fh = driver.create("/video.mp4", 0o644)

        self.assertEqual(driver.write("/video.mp4", b"A" * 100, 0, fh), 100)
        self.assertEqual(driver.write("/video.mp4", b"B" * 200, 100, fh), 200)


if __name__ == "__main__":
    unittest.main()
