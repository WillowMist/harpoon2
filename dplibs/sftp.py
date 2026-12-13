"""Resumable SFTP download helpers.

Mirrors the dplibs/filesystem.py one-file-per-concern convention: anything
app-agnostic that reads from a seedbox over SFTP lives here.

paramiko 5.0.0's SFTPClient.get() opens the local file with "wb" (truncates)
and its internal _transfer_with_callback() always counts from 0, so a retry
restarts the file from byte 0 and any partial progress is discarded. paramiko
5.0.0 exposes no resume parameter. download_resumable() re-implements
paramiko's own copy loop but seeks the remote handle and appends to the local
file instead, so a large payload that was killed mid-flight can resume from
the bytes already on disk.
"""
import os
import stat


CHUNK_SIZE = 32768

# Remote directory-listing strategies.
#
# 'listdir_attr' asks the SFTP server for each entry's size and mode as
# part of the directory read, so a directory costs ONE round-trip instead of
# one STAT per file. Not every SFTP server implements it, and some return
# attributes that cannot be trusted, so the strategy is resolved per
# seedbox and then remembered (see entities.models.Seedbox).
LISTING_AUTO = 'auto'
LISTING_ATTR = 'listdir_attr'
LISTING_STAT = 'listdir_stat'


def listdir_with_attrs(sftp, path):
    """Return [(name, size, st_mode), ...] for a remote directory, or None.

    None means "this server did not give us usable attributes" — the caller
    falls back to listdir() plus a per-file STAT.
    """
    try:
        attrs = sftp.listdir_attr(path)
    except Exception:
        return None
    if not attrs:
        return []
    # A server that does not populate the attributes yields st_mode == 0 for
    # every entry, which would make every directory look like a file, so
    # treat that as "no usable attributes".
    if all(a.st_mode for a in attrs):
        return [(a.filename, a.st_size, a.st_mode) for a in attrs]
    return None


def listdir_with_stat(sftp, path):
    """Return [(name, size, st_mode), ...] using listdir plus one STAT per file.

    Works against every SFTP server but costs a round-trip per file, which
    is what makes a multi-thousand-file torrent slow to walk.
    """
    try:
        names = sftp.listdir(path)
    except Exception:
        return None
    entries = []
    for name in names:
        try:
            st = sftp.stat(os.path.join(path, name))
        except Exception:
            continue
        entries.append((name, st.st_size, st.st_mode))
    return entries


def collect_files(sftp, remote_path, relative_prefix='', files_to_copy=None,
                  mode=LISTING_AUTO):
    """Recursively collect (remote_path, relative_path, size) for a remote tree.

    Returns (files, mode_used).

    mode:
      'auto'         - probe the first directory and use whichever method
                       worked. The caller persists the result per seedbox so
                       the probe happens once.
      'listdir_attr' - one round-trip per directory. Falls back per
                       directory if the server refuses, so a transfer still
                       completes.
      'listdir_stat' - listdir plus one STAT per file. Works everywhere.
    """
    resolved = mode
    first_entries = None
    if mode == LISTING_AUTO:
        # The probe IS the first listing, so its result is reused rather
        # than listing the same directory twice.
        first_entries = listdir_with_attrs(sftp, remote_path)
        resolved = LISTING_ATTR if first_entries is not None else LISTING_STAT

    files = _collect_files(sftp, remote_path, relative_prefix, files_to_copy,
                            resolved, first_entries)
    return files, resolved


def _collect_files(sftp, remote_path, relative_prefix, files_to_copy, mode,
                    first_entries=None):
    collected = []
    if first_entries is None:
        if mode == LISTING_STAT:
            # Explicitly configured for the compatible path - do not even
            # attempt the fast one.
            entries = listdir_with_stat(sftp, remote_path)
        else:
            entries = listdir_with_attrs(sftp, remote_path)
            if entries is None:
                # This server would not give us usable attributes for this
                # directory; fall back so the walk still completes.
                entries = listdir_with_stat(sftp, remote_path)
        if entries is None:
            return collected
    else:
        entries = first_entries

    for name, size, st_mode in entries:
        remote_item_path = os.path.join(remote_path, name)
        relative_item_path = os.path.join(relative_prefix, name) if relative_prefix else name

        # Name filter first: it needs no round-trip. When files_to_copy is
        # set (SABNzbd always sets it) most entries are not wanted, and the
        # old order paid a round-trip per file just to discard it.
        if files_to_copy and name not in files_to_copy:
            continue

        # Skip hidden files, images, HTML
        if name.startswith('.') or name.endswith('.jpg') or name.endswith('.html'):
            continue

        if stat.S_ISDIR(st_mode):
            collected.extend(
                _collect_files(sftp, remote_item_path, relative_item_path,
                               files_to_copy, mode)
            )
        else:
            collected.append((remote_item_path, relative_item_path, size))
    return collected


def download_resumable(sftp, remote, local, callback=None, resume_from=0):
    """Download remote -> local, resuming at resume_from bytes.

    paramiko 5.0.0's SFTPClient.get() opens the local file with "wb" and its
    internal _transfer_with_callback() always counts from 0, so a retry
    restarts the file from byte 0 and the partial is lost. paramiko 5.0.0
    exposes no resume parameter. This mirrors paramiko's own loop but seeks
    the remote handle to resume_from and appends to the local file.

    Returns the final local file size. Raises IOError if the final size does
    not match the remote size.
    """
    remote_size = sftp.stat(remote).st_size
    resume_from = max(0, min(resume_from, remote_size))

    # Open the remote handle, then the local file. The local open happens
    # first so a FileNotFoundError fallback can reset resume_from to 0 before
    # we seek the reader (otherwise the reader would skip bytes we are about
    # to re-download from scratch).
    reader = sftp.open(remote, "rb")
    try:
        if resume_from > 0:
            try:
                writer = open(local, "r+b")
                writer.seek(resume_from)
                # Drop any stale tail beyond the resume point.
                writer.truncate(resume_from)
            except FileNotFoundError:
                resume_from = 0
                writer = open(local, "wb")
        else:
            writer = open(local, "wb")

        try:
            # Seek BEFORE prefetch: paramiko's SFTPFile.prefetch(file_size)
            # builds its read chunks starting from self._realpos, and seek()
            # on an already-prefetched file desyncs the prefetch buffer.
            reader.seek(resume_from)
            reader.prefetch(remote_size)

            size = resume_from
            if callback is not None:
                callback(size, remote_size)

            while True:
                data = reader.read(CHUNK_SIZE)
                if not data:
                    break
                writer.write(data)
                size += len(data)
                if callback is not None:
                    callback(size, remote_size)

            writer.flush()
            os.fsync(writer.fileno())
        finally:
            writer.close()
    finally:
        reader.close()

    final = os.path.getsize(local)
    if final != remote_size:
        raise IOError(f"size mismatch after download: {final} != {remote_size}")
    return final
