#!/usr/bin/env python

""" iCloud Drive FUSE Filesystem

Copyright (c) 2020 Andreas Thienemann <andreas@bawue.net>

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.
This program is distributed in the hope that it will be useful, but WITHOUT
ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
You should have received a copy of the GNU General Public License along with
this program. If not, see <http://www.gnu.org/licenses/>.
"""

from __future__ import with_statement

import argparse
import copy
import io
import logging
import netrc
import os
import os.path
import signal
import stat
import errno

from cachetools import TTLCache
from fuse import FUSE, FuseOSError, Operations
from pyicloud import PyiCloudService
from pyicloud.services.drive import DriveNode

# pyicloud DriveNode caching architecture:
# Layer 1: dh.data["items"] — raw API response. get_children() only fetches
#          from iCloud if "items" is absent from self.data.
# Layer 2: dh._children — parsed DriveNode list built from data["items"].
#          get_children() only rebuilds from data if _children is falsy.
# To force a fresh API fetch: pop "items" from data AND set _children = None.
# Our readdir() does this, then calls get_children() to obtain full DriveNode
# objects. Each child's metadata is injected into stat_cache ("stat warming"),
# so subsequent cd / getattr calls are served from cache without an API round trip.
# getattr() and readdir() are both cached via stat_cache/dir_cache.
# SIGHUP flushes all Python-side caches; kernel dentry cache TTL is entry_timeout.

class ICloudDrive(Operations):
    def __init__(self, dir_cache_ttl=60, stat_cache_ttl=60, neg_cache_ttl=5, read_cache_files=32):
        self.username, _, self.password = netrc.netrc().authenticators("icloud")
        cookie_dir = os.path.expanduser("~/.config/pyicloud")
        self._api = PyiCloudService(self.username, self.password, cookie_directory=cookie_dir)
        self.drive = self._api.drive
        self.root = "/"
        self.statvfs_cache = TTLCache(maxsize=10, ttl=600)
        self.dir_cache  = TTLCache(maxsize=256, ttl=dir_cache_ttl)
        self.stat_cache = TTLCache(maxsize=1024, ttl=stat_cache_ttl)
        self.neg_cache  = TTLCache(maxsize=256, ttl=neg_cache_ttl)
        self.pending_writes = TTLCache(maxsize=1024, ttl=120)
        self._read_buffers = {}   # fh -> BytesIO | None
        self._write_buffers = {}  # fh -> {"path": str, "buf": BytesIO}
        self._next_fh = 1         # monotonically increasing file handle counter
        self._read_cache_max = read_cache_files  # max concurrently buffered files
        self.uid = os.getuid()
        self.gid = os.getgid()
        self._setup_sighup()

    def _setup_sighup(self):
        signal.signal(signal.SIGHUP, self._on_sighup)

    def _on_sighup(self, signum, frame):
        self.dir_cache.clear()
        self.stat_cache.clear()
        self.neg_cache.clear()
        self.pending_writes.clear()
        for wb in self._write_buffers.values():
            wb["buf"].close()
        self._write_buffers.clear()
        for buf in self._read_buffers.values():
            if buf is not None:
                buf.close()
        self._read_buffers.clear()
        logging.info("Cache flushed via SIGHUP")

    def _invalidate(self, path):
        """Remove path and its parent from all caches."""
        parent = os.path.dirname(path)
        for cache in (self.dir_cache, self.stat_cache, self.neg_cache):
            cache.pop(path, None)
            cache.pop(parent, None)

    def _as_node(self, handle):
        """Unwrap a DriveService to its underlying root DriveNode.

        DriveService.__getattr__ proxies attribute reads to self.root, but
        __setattr__ does NOT proxy. Any mutation (data.pop, _children = None)
        must operate on the DriveNode directly, not the service wrapper.
        """
        return getattr(handle, "root", handle)

    def _item_display_name(self, item_data):
        name = item_data.get("name")
        if not name:
            return None
        if item_data.get("extension"):
            return "%s.%s" % (name, item_data["extension"])
        return name

    def _find_item_dict(self, payload, target_name):
        if isinstance(payload, dict):
            if "drivewsid" in payload and "docwsid" in payload:
                if self._item_display_name(payload) == target_name:
                    return payload
            for value in payload.values():
                found = self._find_item_dict(value, target_name)
                if found:
                    return found
        elif isinstance(payload, list):
            for value in payload:
                found = self._find_item_dict(value, target_name)
                if found:
                    return found
        return None

    def _inject_child_item(self, parent, child_item):
        node = self._as_node(parent)
        # Only inject if items already loaded — do NOT create a partial list from scratch.
        # If "items" is absent, get_children() will fetch fresh from iCloud on next access.
        items = node.data.get("items")
        if items is None:
            return
        child_name = self._item_display_name(child_item)
        replaced = False
        for idx, item in enumerate(items):
            if self._item_display_name(item) == child_name:
                items[idx] = child_item
                replaced = True
                break
        if not replaced:
            items.append(child_item)
        node._children = None

    def _upload_file(self, parent, file_in):
        node = self._as_node(parent)
        conn = node.connection
        zone = node.data.get("zone", "com.apple.CloudDocs")

        document_id, content_url = conn._get_upload_contentws_url(file_object=file_in, zone=zone)
        request = conn.session.post(content_url, files={file_in.name: file_in})
        conn._raise_if_error(request)
        content_response = request.json()["singleFile"]
        update_response = conn._update_contentws(
            node.data["docwsid"],
            content_response,
            document_id,
            file_in,
            zone=zone,
        )

        uploaded_item = self._find_item_dict(update_response, file_in.name)
        if uploaded_item:
            return uploaded_item
        return {
            "name": file_in.name,
            "type": "file",
            "size": file_in.getbuffer().nbytes,
            "docwsid": document_id,
            "drivewsid": document_id,
            "zone": zone,
            "etag": "",
        }

    def _node_to_stat(self, dh):
        """Build a stat dict from a DriveNode object."""
        st = {
            "st_uid": self.uid,
            "st_gid": self.gid,
            "st_atime": dh.date_last_open.timestamp() if dh.date_last_open else 0,
            "st_ctime": dh.date_changed.timestamp() if dh.date_changed else 0,
            "st_mtime": dh.date_modified.timestamp() if dh.date_modified else 0,
            "st_nlink": dh.data.get("directChildrenCount", 0) + 2
            if dh.type == "folder"
            else 1,
            "st_size": dh.size if dh.size else 0,
        }
        if dh.type == "folder":
            st.update({"st_mode": stat.S_IFDIR | 0o755})
        else:
            # Covers "file" and unknown types (iOS app packages, etc.)
            st.update({"st_mode": stat.S_IFREG | 0o644})
        return st

    def _split_path(self, path):
        """Split a path into all it's elements"""
        parts = []
        while True:
            head, tail = os.path.split(path)
            if head == path:
                parts.insert(0, head)
                break
            elif tail == path:
                parts.insert(0, tail)
                break
            else:
                path = head
                parts.insert(0, tail)
        return parts

    def _path_to_drive(self, path):
        """Get a drive API handle for a path"""
        drive_handle = self.drive

        # Handle '/' and just return the base drive_handle
        if path == "/":
            return drive_handle

        logging.debug("Called for %s, gotten %s" % (path, drive_handle))

        components = self._split_path(path)[1:]
        try:
            walk_path = ""
            for i, element in enumerate(components):
                walk_path = walk_path + "/" + element
                is_final = (i == len(components) - 1)
                try:
                    drive_handle = drive_handle[element]
                except (KeyError, IndexError):
                    # Only consult pending_writes for the final component.
                    # Mid-traversal fallback would return the wrong node type
                    # (e.g. resolving /a/b could return node /a if /a is pending).
                    if is_final:
                        item_data = self.pending_writes.get(walk_path)
                        if item_data:
                            conn = getattr(self._as_node(drive_handle), "connection", drive_handle)
                            return DriveNode(conn, item_data)
                    raise
            return drive_handle
        except (KeyError, IndexError):
            raise FuseOSError(errno.ENOENT)

    def getattr(self, path, fh=None):
        if path in self.stat_cache:
            return self.stat_cache[path]
        if path in self.neg_cache:
            raise FuseOSError(errno.ENOENT)
        try:
            dh = self._path_to_drive(path)
            st = self._node_to_stat(dh)
            self.stat_cache[path] = st
            return st
        except FuseOSError as e:
            if e.errno == errno.ENOENT:
                self.neg_cache[path] = True
            raise

    def statfs(self, path):
        """Return a simulation of statvfs(), which gives free blocks and inodes to e.g. df.

        This operation absolutely needs caching as we'd be hammering the server otherwise."""
        try:
            return self.statvfs_cache['statvfs']
        except Exception:
            logging.debug('statvfs cache expired. Fetching fresh...')

            bs = 4096
            st = {
                'f_bsize': 1048576,
                'f_frsize': bs,
                'f_blocks': int(self._api.account.storage.usage.total_storage_in_bytes / bs),
                'f_bfree': int(self._api.account.storage.usage.available_storage_in_bytes / bs),
                'f_files': 0,
                'f_ffree': 0,
                'f_favail': 0,
            }

            self.statvfs_cache['statvfs'] = copy.deepcopy(st)
            return self.statvfs_cache['statvfs']

    def readdir(self, path, fh):
        if path in self.dir_cache:
            yield from [".", ".."] + self.dir_cache[path]
            return

        dh = self._path_to_drive(path)
        # DriveService proxies attribute reads to self.root via __getattr__,
        # but attribute writes do NOT proxy. Unwrap to the actual DriveNode so
        # pop("items") and _children reset take effect (critical for path == "/").
        node = self._as_node(dh)
        node.data.pop("items", None)
        node._children = None
        children = dh.get_children()

        names = []
        for child in children:
            names.append(child.name)
            child_path = path.rstrip("/") + "/" + child.name
            # Warm stat_cache and clear any stale neg_cache entry
            self.stat_cache[child_path] = self._node_to_stat(child)
            self.neg_cache.pop(child_path, None)

        self.dir_cache[path] = names
        yield from [".", ".."] + names

    def create(self, path, mode):
        """Creates a file and opens a write buffer for it.

        The actual iCloud upload is deferred to release() so that
        multi-chunk writes (e.g. from cp) accumulate in memory first.
        """
        head, tail = os.path.split(path)
        dh = self._path_to_drive(head)
        if dh.type != 'folder':
            raise FuseOSError(errno.ENOTDIR)
        self._invalidate(path)
        self.stat_cache[path] = {
            "st_mode": stat.S_IFREG | 0o644,
            "st_nlink": 1,
            "st_size": 0,
            "st_uid": self.uid,
            "st_gid": self.gid,
            "st_atime": 0,
            "st_ctime": 0,
            "st_mtime": 0,
        }
        fh = self._next_fh
        self._next_fh += 1
        self._write_buffers[fh] = {"path": path, "buf": io.BytesIO()}
        return fh

    def write(self, path, data, offset, fh):
        """Buffer write data at the given offset.

        The kernel splits large files into many write() calls with increasing
        offsets. Data is accumulated in a per-fh BytesIO buffer and uploaded
        to iCloud as a single file when release() is called.
        """
        logging.debug("write called for %s with size %i and offset %i" % (path, len(data), offset))
        wb = self._write_buffers.get(fh)
        if wb is None:
            raise FuseOSError(errno.EBADF)
        buf = wb["buf"]
        buf.seek(offset)
        buf.write(data)
        # Update stat_cache so getattr reflects bytes written so far.
        total = buf.seek(0, 2)  # seek to end to get total size
        self.stat_cache[path] = {
            "st_mode": stat.S_IFREG | 0o644,
            "st_nlink": 1,
            "st_size": total,
            "st_uid": self.uid,
            "st_gid": self.gid,
            "st_atime": 0,
            "st_ctime": 0,
            "st_mtime": 0,
        }
        return len(data)

    def open(self, path, flags):
        """Allocate a file handle. Register buffer slot if under cap.

        Call _path_to_drive() here so ENOENT is raised at open() time,
        matching POSIX semantics (not deferred to the first read() call).
        """
        self._path_to_drive(path)  # raises FuseOSError(ENOENT) if missing
        fh = self._next_fh
        self._next_fh += 1
        # Only cache if under the concurrency cap.
        # Uncached fhs get None as sentinel — read() will use Range fallback.
        if len(self._read_buffers) < self._read_cache_max:
            self._read_buffers[fh] = None
        # else: fh not inserted -> read() will hit the Range-fallback branch
        return fh

    def release(self, path, fh):
        """Flush write buffer to iCloud (if any), then free all buffers for this fh."""
        wb = self._write_buffers.pop(fh, None)
        if wb is not None:
            buf = wb["buf"]
            file_path = wb["path"]
            head, tail = os.path.split(file_path)
            dh = self._path_to_drive(head)
            buf.seek(0)
            buf.name = tail
            uploaded_item = self._upload_file(dh, buf)
            self._inject_child_item(dh, uploaded_item)
            self.pending_writes[file_path] = uploaded_item
            self._invalidate(file_path)
            self.stat_cache[file_path] = {
                "st_mode": stat.S_IFREG | 0o644,
                "st_nlink": 1,
                "st_size": buf.seek(0, 2),
                "st_uid": self.uid,
                "st_gid": self.gid,
                "st_atime": 0,
                "st_ctime": 0,
                "st_mtime": 0,
            }
            buf.close()
        # Free read buffer if present.
        read_buf = self._read_buffers.pop(fh, None)
        if read_buf is not None:
            read_buf.close()

    def unlink(self, path):
        dh = self._path_to_drive(path)
        # If the node came from pending_writes its drivewsid/etag may be a
        # temporary document_id that iCloud won't accept for deletion.
        # Try to get the real node by forcing a fresh fetch from the parent.
        if path in self.pending_writes:
            head, tail = os.path.split(path)
            parent = self._path_to_drive(head)
            node = self._as_node(parent)
            node.data.pop("items", None)
            node._children = None
            try:
                dh = parent[tail]
            except (KeyError, IndexError):
                # File not yet visible in iCloud listing; fall back to the
                # pending DriveNode stub and attempt deletion with it.
                # This may fail if the document_id is not yet registered,
                # but silently skipping would leave the remote file orphaned.
                pass
        if dh.type == 'file':
            try:
                dh.delete()
            except Exception as e:
                logging.warning("unlink delete() failed for %s: %s", path, e)
        else:
            raise FuseOSError(errno.EACCES)
        self.pending_writes.pop(path, None)
        self._invalidate(path)
        self.neg_cache[path] = True

    def rmdir(self, path):
        dh = self._path_to_drive(path)
        if dh.type == 'folder':
            dh.delete()
        else:
            raise FuseOSError(errno.ENOTDIR)
        self.pending_writes.pop(path, None)
        self._invalidate(path)
        # Immediately mark as not-existing so getattr returns ENOENT before
        # iCloud propagates the deletion.
        self.neg_cache[path] = True

    def read(self, path, size, offset, fh):
        logging.debug("read called for %s size=%i offset=%i fh=%i", path, size, offset, fh)

        # If fh is in _read_buffers, use the per-handle content cache.
        # fh=None or missing means called outside open() context (e.g. getxattr probes);
        # fall back to direct Range request for those cases.
        if fh in self._read_buffers:
            buf = self._read_buffers[fh]
            if buf is None:
                # First read for this handle: download the entire file.
                dh = self._path_to_drive(path)
                with dh.open(stream=True) as response:
                    content = response.raw.read()
                buf = io.BytesIO(content)
                self._read_buffers[fh] = buf
            buf.seek(offset)
            return buf.read(size)

        # Fallback path: no open() was called (or fh not tracked).
        # Use Range header as before so we never break the kernel's contract.
        dh = self._path_to_drive(path)
        headers = {"Range": "bytes=%i-%i" % (offset, offset + size - 1)}
        with dh.open(headers=headers, stream=True) as response:
            return response.raw.read(size)

    def mkdir(self, path, mode):
        logging.debug("mkdir called for %s" % (path))
        head, tail = os.path.split(path)
        dh = self._path_to_drive(head)
        if dh and dh.type == "folder":
            response = dh.mkdir(tail)
        else:
            raise FuseOSError(errno.ENOTDIR)
        # Inject the new folder returned by the API directly into the parent's
        # pyicloud node cache so _path_to_drive can traverse into it immediately,
        # without waiting for iCloud propagation (which can take 5-30 seconds).
        try:
            new_folder_data = response.get("folders", [{}])[0]
            if new_folder_data and "drivewsid" in new_folder_data:
                node = self._as_node(dh)
                if "items" not in node.data:
                    node.data["items"] = []
                node.data["items"].append(new_folder_data)
                node._children = None  # force rebuild from updated data["items"]
        except Exception as e:
            logging.warning("mkdir: failed to inject new folder into parent cache: %s", e)
        self._invalidate(path)
        # Also inject a synthetic stat for direct getattr on the new path.
        self.stat_cache[path] = {
            "st_mode": stat.S_IFDIR | 0o755,
            "st_nlink": 2,
            "st_size": 0,
            "st_uid": self.uid,
            "st_gid": self.gid,
            "st_atime": 0,
            "st_ctime": 0,
            "st_mtime": 0,
        }

    def rename(self, old, new):
        logging.debug("rename called for %s -> %s" % (old, new))
        dh = self._path_to_drive(old)
        dh.rename(os.path.basename(new))
        self.pending_writes.pop(old, None)
        self.pending_writes.pop(new, None)
        self._invalidate(old)
        self._invalidate(new)


def main(mountpoint, dir_cache_ttl=60, stat_cache_ttl=60, neg_cache_ttl=5, read_cache_files=32):
    logging.basicConfig(level=logging.DEBUG)
    logging.getLogger("fuse").setLevel(logging.INFO)  # suppress ENOENT traceback spam from kernel probing
    FUSE(
        ICloudDrive(
            dir_cache_ttl=dir_cache_ttl,
            stat_cache_ttl=stat_cache_ttl,
            neg_cache_ttl=neg_cache_ttl,
            read_cache_files=read_cache_files,
        ),
        mountpoint,
        nothreads=True,
        foreground=True,
        entry_timeout=stat_cache_ttl,
        attr_timeout=stat_cache_ttl,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="iCloud Drive FUSE filesystem")
    parser.add_argument("mountpoint", help="Directory to mount iCloud Drive")
    parser.add_argument("--dir-cache-ttl", type=int, default=60,
                        help="TTL in seconds for directory listing cache (default: 60)")
    parser.add_argument("--stat-cache-ttl", type=int, default=60,
                        help="TTL in seconds for file stat cache (default: 60)")
    parser.add_argument("--neg-cache-ttl", type=int, default=5,
                        help="TTL in seconds for negative (ENOENT) cache (default: 5)")
    parser.add_argument("--read-cache-files", type=int, default=32,
                        help="Max concurrently buffered open files (default: 32)")
    args = parser.parse_args()
    main(
        args.mountpoint,
        dir_cache_ttl=args.dir_cache_ttl,
        stat_cache_ttl=args.stat_cache_ttl,
        neg_cache_ttl=args.neg_cache_ttl,
        read_cache_files=args.read_cache_files,
    )
