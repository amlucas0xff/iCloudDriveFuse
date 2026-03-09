# iCloudDriveFuse Modernization: mfusepy Migration + Caching

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace the abandoned fusepy library with the maintained mfusepy drop-in fork, verify the current caching behavior through agentic testing, then design and append the caching plan based on findings.

**Architecture:** Two-phase plan. Phase 1 is a mechanical swap (mfusepy is API-identical to fusepy) plus agentic behavioral verification. Phase 2 (to be written after Phase 1 findings) will add TTL-based caching layers. This avoids designing the cache before confirming what is missing.

**Tech Stack:** Python 3.14, mfusepy (drop-in fusepy fork, Dec 2025), cachetools (already present), uv, Arch Linux (pacman for system deps)

---

## Phase 1: mfusepy Swap + Behavioral Verification

### Task 0: Preflight and branch setup

Run before anything else to confirm the environment and create the working branch.

**Step 1: Confirm environment**

```bash
python3 --version          # Must be 3.9+
fusermount3 --version 2>/dev/null || fusermount --version  # FUSE userspace tools present
git status                 # Must be clean
```

**Step 2: Check if iCloudDriveFuse.py executes on import (it must not)**

```bash
python3 -c "
import unittest.mock as m
with m.patch('netrc.netrc'), m.patch('iCloudDriveFuse.PyiCloudService'):
    import iCloudDriveFuse
    print('import OK — no mount triggered')
"
```

Expected: `import OK — no mount triggered`. If this fails, tests cannot run.

**Step 3: Create working branch**

```bash
git checkout fix/readdir-cache-invalidation  # current branch from PR work
git checkout -b feat/mfusepy-caching
```

**Step 4: Ensure tests/ directory exists**

```bash
mkdir -p tests
touch tests/__init__.py
```

No commit yet — commit together with Task 1.

---

### Task 1: Create a venv and install mfusepy

mfusepy is not in Arch repos. We need a virtualenv.

**Files:**
- Create: `venv/` (gitignored)
- Modify: `.gitignore` (if absent, create it)

**Step 1: Create virtualenv**

```bash
cd /home/amlucas/iCloudDriveFuse
python3 -m venv venv
```

Expected: `venv/` directory created.

**Step 2: Install mfusepy, cachetools, and pytest into venv**

```bash
venv/bin/pip install mfusepy cachetools pytest
```

Expected: all packages installed without errors. If mfusepy fails, check Python version compatibility (requires 3.9+).

**Step 3: Verify mfusepy import works**

```bash
venv/bin/python -c "from fuse import FUSE, FuseOSError, Operations, LoggingMixIn; print('OK')"
```

Expected output: `OK`

Note: mfusepy installs under the `fuse` module name, same as fusepy. The import line in `iCloudDriveFuse.py` does NOT need to change.

**Step 4: Create or update .gitignore (only if not already present)**

```bash
grep -q "^venv/" .gitignore 2>/dev/null || cat >> .gitignore << 'EOF'
venv/
__pycache__/
*.pyc
EOF
```

**Step 5: Commit**

```bash
git add .gitignore tests/__init__.py
git commit -m "chore: add venv with mfusepy, cachetools, pytest; add tests dir"
```

---

### Task 2: Create a start.sh that uses the venv

The existing `main()` call uses `sys.argv[1]` as mountpoint. We need a script that activates the venv and runs the driver.

**Files:**
- Create: `start.sh`

**Step 1: Write start.sh**

```bash
#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOUNTPOINT="${1:-$HOME/iCloud}"

if [ ! -d "$MOUNTPOINT" ]; then
    echo "Mountpoint $MOUNTPOINT does not exist. Create it first."
    exit 1
fi

exec "$SCRIPT_DIR/venv/bin/python" "$SCRIPT_DIR/iCloudDriveFuse.py" "$MOUNTPOINT"
```

**Step 2: Make it executable**

```bash
chmod +x start.sh
```

**Step 3: Commit**

```bash
git add start.sh
git commit -m "feat: add start.sh using venv python"
```

---

### Task 3: Agentic behavioral testing of current caching

**Goal:** Confirm exactly which FUSE operations hit the iCloud API on every call vs. which are cached. Do NOT mount a real iCloud filesystem. Instead, instrument the code with mock/spy wrappers and run the operations directly.

**Files:**
- Create: `tests/test_caching_behavior.py`

**Step 1: Write the test file**

```python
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
```

**Step 2: Run the tests**

```bash
venv/bin/python -m pytest tests/test_caching_behavior.py -v 2>&1
```

Expected output: tests run and print the call counts, confirming current (uncached) behavior.

**Step 4: Record findings**

After running, note:
- How many times `dir()` is called per 2 `readdir` invocations
- How many times `_path_to_drive` is called per 2 `getattr` invocations
- Any unexpected behavior

**Step 5: Commit test file**

```bash
git add tests/test_caching_behavior.py
git commit -m "test: add behavioral tests documenting uncached FUSE operations"
```

---

### Task 4: Assess pyicloud DriveNode internals

Before designing the cache, confirm exactly how pyicloud's internal state works.

**Step 1: Inspect get_children source**

```bash
venv/bin/python -c "
import inspect, sys, os
sys.path.insert(0, '.')
# Mock out the auth so we can import pyicloud safely
from unittest.mock import patch, MagicMock
with patch('pyicloud.base.PyiCloudService.__init__', return_value=None):
    from pyicloud.services.drive import DriveNode
    print(inspect.getsource(DriveNode.get_children))
    print('---')
    print(inspect.getsource(DriveNode.dir))
"
```

**Step 2: Record the exact cache keys**

Identify:
- What keys in `self.data` control re-fetching (`"items"` key)
- Whether `_children` is the only parsed cache
- Whether any TTL exists in pyicloud itself

**Step 3: Document findings in a comment block**

Add a comment to `iCloudDriveFuse.py` above the class definition explaining the two-layer cache:

```python
# pyicloud DriveNode caching architecture:
# Layer 1: dh.data["items"] — raw API response. get_children() only fetches
#          from iCloud if "items" is absent from self.data.
# Layer 2: dh._children — parsed DriveNode list built from data["items"].
#          get_children() only rebuilds from data if _children is falsy.
# To force a fresh API fetch: pop "items" from data AND set _children = None.
# Our readdir() already does this. The remaining gap is getattr() caching.
```

**Step 4: Commit**

```bash
git add iCloudDriveFuse.py
git commit -m "docs: document pyicloud two-layer caching architecture in source"
```

---

### Task 5: Write Phase 2 caching plan (append to this document)

After completing Tasks 1-4, the executor agent (or the user) will:

1. Read the test output from Task 3 to confirm call counts
2. Read the pyicloud internals from Task 4
3. Append a **Phase 2** section to this document with:
   - Specific cache layers to add (`dir_cache`, `stat_cache`, `negative_cache`)
   - Exact TTL values (baseline: 60s/60s/5s, adjustable based on findings)
   - `_invalidate(path)` implementation
   - SIGHUP handler design
   - CLI arg design (`--dir-cache-ttl`, `--stat-cache-ttl`, `--neg-cache-ttl`)
   - Updated behavioral tests that assert cache hits

**Trigger condition:** This task is complete when Phase 2 section exists in this file and is committed.

```bash
git add docs/plans/2026-03-09-mfusepy-migration-and-caching.md
git commit -m "docs: append Phase 2 caching plan based on behavioral findings"
```

---

---

## Phase 2: Caching Layer

**Findings from Phase 1 behavioral tests (2026-03-09):**

- `readdir("/testdir")` called twice: `dir()` was called 2 times. No cache exists.
- `getattr("/testdir")` called twice: `_path_to_drive()` was called 2 times. No cache exists.
- pyicloud `DriveNode.get_children()` has its own two-layer cache (`data["items"]` + `_children`),
  but only avoids re-fetching if the `DriveNode` object is reused. Since `_path_to_drive()`
  re-traverses the tree on every call, the pyicloud cache is never leveraged for repeated FUSE ops.

**Gap summary:** Both `readdir` and `getattr` make full tree traversals on every kernel call.
Under normal usage (ls, file browsers, tab completion), FUSE calls these hundreds of times per second.

---

### Design

**Three cache layers to add to `ICloudDrive.__init__`:**

```python
from cachetools import TTLCache

self.dir_cache  = TTLCache(maxsize=256, ttl=60)   # path -> list[str]
self.stat_cache = TTLCache(maxsize=1024, ttl=60)  # path -> stat dict
self.neg_cache  = TTLCache(maxsize=256, ttl=5)    # path -> True (ENOENT)
```

**CLI args to expose TTLs** (add to `main()` via `argparse`):

```
--dir-cache-ttl   INT   seconds (default 60)
--stat-cache-ttl  INT   seconds (default 60)
--neg-cache-ttl   INT   seconds (default 5)
```

---

### `_invalidate(path)` implementation

Called after any write operation (`create`, `mkdir`, `unlink`, `rmdir`, `rename`, `write`):

```python
def _invalidate(self, path):
    """Remove path and its parent from all caches."""
    parent = os.path.dirname(path)
    for cache in (self.dir_cache, self.stat_cache, self.neg_cache):
        cache.pop(path, None)
        cache.pop(parent, None)
```

---

### `readdir` with cache

```python
def readdir(self, path, fh):
    if path in self.dir_cache:
        entries = self.dir_cache[path]
    else:
        dh = self._path_to_drive(path)
        entries = dh.dir()
        self.dir_cache[path] = entries
    yield from [".", ".."] + entries
```

---

### `getattr` with cache

```python
def getattr(self, path, fh=None):
    if path in self.stat_cache:
        return self.stat_cache[path]
    if path in self.neg_cache:
        raise FuseOSError(errno.ENOENT)
    try:
        st = self._build_stat(path)   # existing stat-building logic
        self.stat_cache[path] = st
        return st
    except FuseOSError:
        self.neg_cache[path] = True
        raise
```

---

### SIGHUP handler (manual cache flush)

```python
import signal

def _setup_sighup(self):
    signal.signal(signal.SIGHUP, self._on_sighup)

def _on_sighup(self, signum, frame):
    self.dir_cache.clear()
    self.stat_cache.clear()
    self.neg_cache.clear()
    logging.info("Cache flushed via SIGHUP")
```

Call `self._setup_sighup()` at the end of `__init__`.

---

### Updated behavioral tests

After caching is added, update `tests/test_caching_behavior.py` to assert cache hits:

```python
def test_readdir_uses_cache_on_second_call(self):
    """After caching, second readdir should not call dir() again within TTL."""
    driver, mock_api = make_driver()
    mock_node = make_mock_drive_node()
    driver._path_to_drive = MagicMock(return_value=mock_node)

    list(driver.readdir("/testdir", fh=0))
    list(driver.readdir("/testdir", fh=0))

    self.assertEqual(mock_node.dir.call_count, 1,
        "dir() should be called once; second readdir should hit dir_cache")

def test_getattr_uses_cache_on_second_call(self):
    """After caching, second getattr should not traverse tree."""
    driver, mock_api = make_driver()
    mock_node = make_mock_drive_node()
    driver._path_to_drive = MagicMock(return_value=mock_node)

    driver.getattr("/testdir", fh=None)
    driver.getattr("/testdir", fh=None)

    self.assertEqual(driver._path_to_drive.call_count, 1,
        "_path_to_drive should be called once; second getattr should hit stat_cache")
```

---

### Task 6: Implement Phase 2 caching

**Files to modify:** `iCloudDriveFuse.py`

**Steps:**
1. Add `argparse` to `main()` for `--dir-cache-ttl`, `--stat-cache-ttl`, `--neg-cache-ttl`
2. Pass TTL values through to `ICloudDrive.__init__`
3. Replace `self.cache10m` with the three caches (`dir_cache`, `stat_cache`, `neg_cache`)
4. Wrap `readdir` with `dir_cache` lookup
5. Wrap `getattr` with `stat_cache` and `neg_cache` lookup
6. Add `_invalidate(path)` and call it from `create`, `mkdir`, `unlink`, `rmdir`, `rename`, `write`
7. Add `_setup_sighup()` and `_on_sighup()`
8. Update `tests/test_caching_behavior.py` with the cache-hit assertions above
9. Run tests: `venv/bin/python -m pytest tests/ -v`
10. Commit: `feat: add TTL-based dir/stat/neg caches with write-through invalidation`
