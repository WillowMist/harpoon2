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


CHUNK_SIZE = 32768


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
