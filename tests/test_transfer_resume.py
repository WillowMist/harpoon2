"""Tests for resumable SFTP download and the size-aware transfer plumbing.

Covers:
- dplibs.sftp.download_resumable (fresh, resume, resume-at/over-end, mismatch)
- itemqueue.tasks.classify_local_file
- itemqueue.tasks.transfer_time_limits (size-derived task time limits)
- itemqueue.tasks.stall_threshold_for (size-aware stall cutoff)

The fake SFTP is backed by a real local temp file: stat() reports a size and
open() returns a real file object with a no-op prefetch() attached (paramiko's
SFTPFile.prefetch builds read chunks from the current seek position; a real
file object has no such concept, so it is stubbed out for the test).
"""
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from freezegun import freeze_time

from dplibs.sftp import download_resumable
from itemqueue.models import Item, FileTransfer
from itemqueue.tasks import (
    STALL_THRESHOLD_SECONDS,
    classify_local_file,
    stall_threshold_for,
    transfer_time_limits,
)


class FakeSFTP:
    """A tiny SFTP stub backed by a real local file."""

    def __init__(self, remote_file, reported_size=None):
        self._remote_file = str(remote_file)
        self._reported_size = (
            os.path.getsize(self._remote_file)
            if reported_size is None
            else reported_size
        )

    def stat(self, path):
        return SimpleNamespace(st_size=self._reported_size)

    def open(self, path, mode):
        reader = open(self._remote_file, 'rb')
        reader.prefetch = lambda size=None: None
        return reader


# --- download_resumable -----------------------------------------------------


def test_download_resumable_full(tmp_path):
    """resume_from=0 writes the full content; callbacks are cumulative."""
    remote = tmp_path / 'remote.bin'
    remote.write_bytes(b'A' * 10000)
    local = tmp_path / 'local.bin'

    sftp = FakeSFTP(remote)
    calls = []
    final = download_resumable(
        sftp, '/remote', str(local),
        callback=lambda s, t: calls.append((s, t)),
    )

    assert final == 10000
    assert local.read_bytes() == remote.read_bytes()
    # First callback is the seed (0, total); last is the full total.
    assert calls[0] == (0, 10000)
    assert calls[-1] == (10000, 10000)
    # Callback sizes are cumulative (non-decreasing).
    sizes = [s for s, _ in calls]
    assert sizes == sorted(sizes)


def test_download_resumable_resume(tmp_path):
    """resume_from > 0 fetches only the tail; local == prefix + tail."""
    prefix = b'A' * 7000
    tail = b'B' * 3000
    remote = tmp_path / 'remote.bin'
    remote.write_bytes(prefix + tail)
    local = tmp_path / 'local.bin'
    local.write_bytes(prefix)  # partial: only the prefix on disk

    sftp = FakeSFTP(remote)
    calls = []
    final = download_resumable(
        sftp, '/remote', str(local),
        callback=lambda s, t: calls.append((s, t)),
        resume_from=7000,
    )

    assert final == 10000
    assert local.read_bytes() == prefix + tail
    # The FIRST callback equals the resume offset (seed).
    assert calls[0] == (7000, 10000)
    assert calls[-1] == (10000, 10000)


def test_download_resumable_resume_at_or_beyond_end(tmp_path):
    """resume_from >= remote_size must not corrupt the file."""
    content = b'X' * 5000
    remote = tmp_path / 'remote.bin'
    remote.write_bytes(content)
    local = tmp_path / 'local.bin'
    local.write_bytes(content)  # already complete

    sftp = FakeSFTP(remote)
    final = download_resumable(
        sftp, '/remote', str(local), resume_from=5000,
    )
    assert final == 5000
    assert local.read_bytes() == content

    # Oversized resume_from is clamped to remote_size.
    final2 = download_resumable(
        sftp, '/remote', str(local), resume_from=99999,
    )
    assert final2 == 5000
    assert local.read_bytes() == content


def test_download_resumable_size_mismatch(tmp_path):
    """A final size that does not match the remote size raises IOError."""
    remote = tmp_path / 'remote.bin'
    remote.write_bytes(b'C' * 4000)
    local = tmp_path / 'local.bin'

    # stat reports 8000 bytes but the reader only yields 4000.
    sftp = FakeSFTP(remote, reported_size=8000)
    with pytest.raises(IOError):
        download_resumable(sftp, '/remote', str(local))


# --- classify_local_file ----------------------------------------------------


def test_classify_local_file(tmp_path):
    path = tmp_path / 'f.bin'
    # missing (does not exist)
    assert classify_local_file(str(path), 100) == ('missing', None)
    # partial
    path.write_bytes(b'A' * 50)
    assert classify_local_file(str(path), 100) == ('partial', 50)
    # complete
    path.write_bytes(b'A' * 100)
    assert classify_local_file(str(path), 100) == ('complete', 100)
    # oversized
    path.write_bytes(b'A' * 150)
    assert classify_local_file(str(path), 100) == ('oversized', 150)


# --- stall_threshold_for ----------------------------------------------------


def test_stall_threshold_for_small_vs_large():
    """Small files get the 300s base window; files at/above 5 GiB get 900s."""
    with freeze_time('2026-01-01 00:00:00'):
        now = timezone.now()
        small = stall_threshold_for(1000)
        large = stall_threshold_for(5 * 1024**3)
        just_below = stall_threshold_for(5 * 1024**3 - 1)

    assert small == now - timedelta(seconds=STALL_THRESHOLD_SECONDS)
    assert just_below == now - timedelta(seconds=STALL_THRESHOLD_SECONDS)
    assert large == now - timedelta(seconds=900)


# --- transfer_time_limits ---------------------------------------------------


@pytest.fixture(autouse=True)
def _ensure_item_category_column(db):
    """Item.category has no migration (pre-existing schema drift, deferred
    since 2026-03-14), so the test DB lacks the column and real Item rows
    can't be created. Add it if missing."""
    from django.db import connection
    with connection.cursor() as cursor:
        if connection.vendor == 'sqlite':
            cursor.execute(
                "SELECT COUNT(*) FROM pragma_table_info('itemqueue_item') WHERE name='category'"
            )
        else:
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_name='itemqueue_item' AND column_name='category'"
            )
        if cursor.fetchone()[0] == 0:
            cursor.execute(
                "ALTER TABLE itemqueue_item ADD COLUMN category varchar(100) NOT NULL DEFAULT ''"
            )
    yield


@pytest.mark.django_db
def test_transfer_time_limits_small_item_gets_base(db):
    item = Item.objects.create(hash='A' * 40, name='A', size=1000)
    soft, hard = transfer_time_limits(item)
    assert soft == 7200  # base soft limit
    assert hard == 7800  # base + 600


@pytest.mark.django_db
def test_transfer_time_limits_scales_up_for_large_item(db):
    # 20 GiB derives ~2.4h, above the 2h base and below the 6h ceiling.
    item = Item.objects.create(hash='B' * 40, name='B', size=0)
    FileTransfer.objects.create(
        item=item, filename='f', file_size=20 * 1024**3, status='pending',
    )
    soft, hard = transfer_time_limits(item)
    assert soft > 7200  # scaled above base
    assert soft < 21600  # below ceiling
    assert hard == soft + 600


@pytest.mark.django_db
def test_transfer_time_limits_clamped_to_ceiling(db):
    item = Item.objects.create(hash='C' * 40, name='C', size=2 * 1024**4)  # 2 TiB
    soft, hard = transfer_time_limits(item)
    assert soft == 21600  # ceiling
    assert hard == 22200  # ceiling + 600


@pytest.mark.django_db
def test_transfer_time_limits_unknown_size_gets_base(db):
    item = Item.objects.create(hash='D' * 40, name='D', size=0)
    soft, hard = transfer_time_limits(item)
    assert soft == 7200
    assert hard == 7800
