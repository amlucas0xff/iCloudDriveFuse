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
import shlex
import signal
import stat
import sys
import errno

from cachetools import TTLCache
from fuse import FUSE, FuseOSError, Operations, LoggingMixIn
from pyicloud import PyiCloudService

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
    def __init__(self, dir_cache_ttl=60, stat_cache_ttl=60, neg_cache_ttl=5):
        self.username, _, self.password = netrc.netrc().authenticators("icloud")
        cookie_dir = os.path.expanduser("~/.config/pyicloud")
        self._api = PyiCloudService(self.username, self.password, cookie_directory=cookie_dir)
        self.drive = self._api.drive
        self.root = "/"
        self.statvfs_cache = TTLCache(maxsize=10, ttl=600)
        self.dir_cache  = TTLCache(maxsize=256, ttl=dir_cache_ttl)
        self.stat_cache = TTLCache(maxsize=1024, ttl=stat_cache_ttl)
        self.neg_cache  = TTLCache(maxsize=256, ttl=neg_cache_ttl)
        self.uid = os.getuid()
        self.gid = os.getgid()
        self._setup_sighup()

    def _setup_sighup(self):
        signal.signal(signal.SIGHUP, self._on_sighup)

    def _on_sighup(self, signum, frame):
        self.dir_cache.clear()
        self.stat_cache.clear()
        self.neg_cache.clear()
        logging.info("Cache flushed via SIGHUP")

    def _invalidate(self, path):
        """Remove path and its parent from all caches."""
        parent = os.path.dirname(path)
        for cache in (self.dir_cache, self.stat_cache, self.neg_cache):
            cache.pop(path, None)
            cache.pop(parent, None)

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

        try:
            for element in self._split_path(path)[1:]:
                drive_handle = drive_handle[element]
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
        except:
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
        dh.data.pop("items", None)
        dh._children = None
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
        """Creates an empty file"""
        head, tail = os.path.split(path)
        dh = self._path_to_drive(head)
        if dh.type != 'folder':
            raise FuseOSError(errno.ENOTDIR)
        with io.BytesIO(b'') as file_in:
            file_in.name = tail
            dh.upload(file_in)
        self._invalidate(path)
        return 0

    def write(self, path, data, offset, fh):
        """Write data to iCloud Drive."""
        logging.debug("write called for %s with size %i and offset %i" % (path, len(data), offset))
        if offset != 0:
            raise FuseOSError(errno.EOPNOTSUPP)
        head, tail = os.path.split(path)
        dh = self._path_to_drive(head)
        if dh.type != 'folder':
            raise FuseOSError(errno.ENOTDIR)
        with io.BytesIO(data) as file_in:
            file_in.name = tail
            dh.upload(file_in)
        self._invalidate(path)
        return len(data)

    def unlink(self, path):
        dh = self._path_to_drive(path)
        if dh.type == 'file':
            dh.delete()
        else:
            raise FuseOSError(errno.EACCES)
        self._invalidate(path)

    def rmdir(self, path):
        dh = self._path_to_drive(path)
        if dh.type == 'folder':
            dh.delete()
        else:
            raise FuseOSError(errno.ENOTDIR)
        self._invalidate(path)

    def read(self, path, size, offset, fh):
        logging.debug("read called for %s with size %i and offset %i" % (path, size, offset))
        dh = self._path_to_drive(path)
        headers = {"Range": "bytes=%i-%i" % (offset, offset + size - 1)}
        with dh.open(headers=headers, stream=True) as response:
            return response.raw.read(size)

    def mkdir(self, path, mode):
        logging.debug("mkdir called for %s" % (path))
        head, tail = os.path.split(path)
        dh = self._path_to_drive(head)
        if dh and dh.type == "folder":
            dh.mkdir(tail)
        else:
            raise FuseOSError(errno.ENOTDIR)
        self._invalidate(path)

    def rename(self, old, new):
        logging.debug("rename called for %s -> %s" % (old, new))
        dh = self._path_to_drive(old)
        dh.rename(os.path.basename(new))
        self._invalidate(old)
        self._invalidate(new)


def main(mountpoint, dir_cache_ttl=60, stat_cache_ttl=60, neg_cache_ttl=5):
    logging.basicConfig(level=logging.DEBUG)
    logging.getLogger("fuse").setLevel(logging.INFO)  # suppress ENOENT traceback spam from kernel probing
    FUSE(
        ICloudDrive(
            dir_cache_ttl=dir_cache_ttl,
            stat_cache_ttl=stat_cache_ttl,
            neg_cache_ttl=neg_cache_ttl,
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
    args = parser.parse_args()
    main(
        args.mountpoint,
        dir_cache_ttl=args.dir_cache_ttl,
        stat_cache_ttl=args.stat_cache_ttl,
        neg_cache_ttl=args.neg_cache_ttl,
    )
