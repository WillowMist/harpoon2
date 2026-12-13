"""Tests for the remote-walk optimisation and the recovery guards.

Covers two failures that stopped two large torrents from ever fetching
anything:

1. The remote walk cost one SFTP STAT round-trip per file. A torrent with
   4,168 files took ~7 minutes to walk, which outlasted both the recovery
   cooldown and the transfer lease TTL, so the recovery pass deleted the
   FileTransfer rows the running task was still creating. dplibs.sftp
   .collect_files() now asks the server for each entry's size and mode as
   part of the directory read - one round-trip per directory - with a
   listdir()+per-file-STAT fallback for servers that cannot do that.

2. The recovery cooldown was 60s, shorter than the walk, so it requeued the
   item underneath the running task every minute. The legacy Block B had a
   5-minute cooldown for exactly this reason. The cooldown is now pinned to
   be at least the stall threshold, and recovery skips items a live worker
   already holds a lease on.

The listing method is per-seedbox and remembered (entities.models.Seedbox
.sftp_listing_mode): 'auto' probes the seedbox once and stores the method
that worked, because not every SFTP server supports the fast path.
"""
import stat

import pytest

from dplibs.sftp import (
    LISTING_ATTR,
    LISTING_AUTO,
    LISTING_STAT,
    collect_files,
    listdir_with_attrs,
)
from itemqueue.tasks import (
    RECOVERY_COOLDOWN_SECONDS,
    STALL_THRESHOLD_SECONDS,
    _transfer_in_flight,
)


# --- fake SFTP ---------------------------------------------------------------

class _FakeAttr:
    def __init__(self, filename, st_size, st_mode):
        self.filename = filename
        self.st_size = st_size
        self.st_mode = st_mode


class _FakeStat:
    def __init__(self, st_size, st_mode):
        self.st_size = st_size
        self.st_mode = st_mode


class FakeSFTP:
    """A tiny SFTP stub over a nested dict tree.

    tree maps a directory path to a list of (name, size, is_dir).
    """

    def __init__(self, tree, attrs_supported=True, attrs_usable=True):
        self.tree = tree
        self.attrs_supported = attrs_supported
        self.attrs_usable = attrs_usable
        self.listdir_attr_calls = []
        self.listdir_calls = []
        self.stat_calls = []

    def _entries(self, path):
        return self.tree.get(path, [])

    def listdir_attr(self, path):
        self.listdir_attr_calls.append(path)
        if not self.attrs_supported:
            raise IOError("Operation unsupported")
        entries = []
        for name, size, is_dir in self._entries(path):
            mode = (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
            if not self.attrs_usable:
                mode = 0
            entries.append(_FakeAttr(name, size, mode))
        return entries

    def listdir(self, path):
        self.listdir_calls.append(path)
        return [name for name, _size, _is_dir in self._entries(path)]

    def stat(self, path):
        self.stat_calls.append(path)
        directory, _, name = path.rpartition("/")
        for entry_name, size, is_dir in self._entries(directory):
            if entry_name == name:
                mode = (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
                return _FakeStat(size, mode)
        raise IOError("no such file: %s" % path)


TREE = {
    "/root": [
        ("a.txt", 10, False),
        ("b.txt", 20, False),
        ("sub", 0, True),
        (".hidden", 5, False),
        ("pic.jpg", 5, False),
        ("page.html", 5, False),
    ],
    "/root/sub": [
        ("c.txt", 30, False),
        ("deep", 0, True),
    ],
    "/root/sub/deep": [
        ("d.txt", 40, False),
    ],
}


# --- listdir_with_attrs -----------------------------------------------------

def test_listdir_with_attrs_returns_entries():
    sftp = FakeSFTP(TREE)
    entries = listdir_with_attrs(sftp, "/root")
    assert entries is not None
    names = [e[0] for e in entries]
    assert names == ["a.txt", "b.txt", "sub", ".hidden", "pic.jpg", "page.html"]
    sizes = dict((e[0], e[1]) for e in entries)
    assert sizes["a.txt"] == 10


def test_listdir_with_attrs_returns_none_when_server_refuses():
    sftp = FakeSFTP(TREE, attrs_supported=False)
    assert listdir_with_attrs(sftp, "/root") is None


def test_listdir_with_attrs_returns_none_when_attributes_are_unusable():
    """A server that returns st_mode == 0 for every entry would make every
    directory look like a file, so it must not be trusted."""
    sftp = FakeSFTP(TREE, attrs_usable=False)
    assert listdir_with_attrs(sftp, "/root") is None


# --- collect_files -----------------------------------------------------------

def test_collect_files_walks_recursively_and_carries_sizes():
    sftp = FakeSFTP(TREE)
    files, mode = collect_files(sftp, "/root")

    assert mode == LISTING_ATTR
    assert files == [
        ("/root/a.txt", "a.txt", 10),
        ("/root/b.txt", "b.txt", 20),
        ("/root/sub/c.txt", "sub/c.txt", 30),
        ("/root/sub/deep/d.txt", "sub/deep/d.txt", 40),
    ]


def test_collect_files_uses_no_per_file_stat_when_attributes_work():
    """The whole point: one round-trip per directory, not one per file."""
    sftp = FakeSFTP(TREE)
    collect_files(sftp, "/root")
    assert sftp.stat_calls == []
    # One per directory that was read.
    assert sorted(sftp.listdir_attr_calls) == ["/root", "/root/sub", "/root/sub/deep"]


def test_collect_files_falls_back_when_server_refuses_attributes():
    sftp = FakeSFTP(TREE, attrs_supported=False)
    files, mode = collect_files(sftp, "/root")

    assert mode == LISTING_STAT
    assert files == [
        ("/root/a.txt", "a.txt", 10),
        ("/root/b.txt", "b.txt", 20),
        ("/root/sub/c.txt", "sub/c.txt", 30),
        ("/root/sub/deep/d.txt", "sub/deep/d.txt", 40),
    ]
    # It really did fall back to a STAT per file.
    assert sftp.stat_calls


def test_collect_files_falls_back_when_attributes_are_unusable():
    sftp = FakeSFTP(TREE, attrs_usable=False)
    files, mode = collect_files(sftp, "/root")
    assert mode == LISTING_STAT
    assert len(files) == 4


def test_collect_files_explicit_stat_mode_never_uses_listdir_attr():
    sftp = FakeSFTP(TREE)
    files, mode = collect_files(sftp, "/root", mode=LISTING_STAT)

    assert mode == LISTING_STAT
    assert sftp.listdir_attr_calls == []
    assert len(files) == 4


def test_collect_files_explicit_attr_mode_falls_back_per_directory():
    """An explicit 'listdir_attr' seedbox whose server refuses on a
    subdirectory still completes the walk."""

    class PartlyBrokenSFTP(FakeSFTP):
        def listdir_attr(self, path):
            if path == "/root/sub":
                raise IOError("Operation unsupported")
            return FakeSFTP.listdir_attr(self, path)

    sftp = PartlyBrokenSFTP(TREE)
    files, mode = collect_files(sftp, "/root", mode=LISTING_ATTR)

    assert mode == LISTING_ATTR
    assert ("/root/sub/deep/d.txt", "sub/deep/d.txt", 40) in files


def test_collect_files_applies_files_to_copy_filter():
    """files_to_copy filters by name at every level, directories included.

    That is unchanged from the walk this replaces: a directory whose name is
    not in files_to_copy is not descended into, so a nested file is only
    reached when its parent directory is also listed.
    """
    sftp = FakeSFTP(TREE)
    files, _mode = collect_files(sftp, "/root", files_to_copy=["a.txt"])

    assert files == [("/root/a.txt", "a.txt", 10)]
    # The directory was not descended into.
    assert "/root/sub" not in sftp.listdir_attr_calls


def test_collect_files_files_to_copy_filter_applies_at_every_level():
    """files_to_copy is matched by basename at every level, so a nested file
    is only reached when each ancestor directory is listed too.

    That is unchanged from the walk this replaces: the name check sat before
    the directory test there as well.
    """
    sftp = FakeSFTP(TREE)
    files, _mode = collect_files(sftp, "/root", files_to_copy=["a.txt", "sub"])

    # "sub" is listed so it is descended into, but neither "c.txt" nor
    # "deep" is in files_to_copy, so neither is taken.
    assert files == [("/root/a.txt", "a.txt", 10)]
    assert "/root/sub" in sftp.listdir_attr_calls


def test_collect_files_skips_hidden_images_and_html():
    sftp = FakeSFTP(TREE)
    files, _mode = collect_files(sftp, "/root")
    names = [f[1] for f in files]
    assert ".hidden" not in names
    assert "pic.jpg" not in names
    assert "page.html" not in names


def test_collect_files_auto_probe_does_not_list_the_first_directory_twice():
    """The probe IS the first listing, so it must be reused."""
    sftp = FakeSFTP(TREE)
    collect_files(sftp, "/root", mode=LISTING_AUTO)
    assert sftp.listdir_attr_calls.count("/root") == 1
    assert sftp.listdir_calls == []


# --- recovery guards ---------------------------------------------------------

def test_recovery_cooldown_is_not_shorter_than_the_stall_threshold():
    """Regression guard.

    The Phase 5-03 rewrite tightened the recovery cooldown from the legacy
    5 minutes to 60s. For a normal item that is invisible, but for a torrent
    whose remote walk takes longer than the cooldown the recovery pass
    deleted the running task's FileTransfer rows every minute and the item
    never fetched anything. The cooldown must be at least the stall
    threshold.
    """
    assert RECOVERY_COOLDOWN_SECONDS >= STALL_THRESHOLD_SECONDS


def test_transfer_in_flight_is_true_while_the_lease_key_exists(monkeypatch):
    class FakeRedis:
        def exists(self, key):
            return key == "transfer_lock:" + "a" * 40

    monkeypatch.setattr('itemqueue.tasks._get_redis_client', lambda: FakeRedis())
    assert _transfer_in_flight("a" * 40) is True
    assert _transfer_in_flight("b" * 40) is False


def test_transfer_in_flight_fails_open_when_redis_is_down(monkeypatch):
    def boom():
        raise ConnectionError("redis is down")

    monkeypatch.setattr('itemqueue.tasks._get_redis_client', boom)
    # Must not raise: recovery still has to work when Redis is unavailable.
    assert _transfer_in_flight("a" * 40) is False
