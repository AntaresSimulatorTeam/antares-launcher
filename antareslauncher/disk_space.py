"""
Local disk space.

A full disk says nothing about a job: the operations which need space are given up before
writing anything, and tried again later.
"""

import errno
import shutil

from pathlib import Path


def is_disk_full_error(exc: BaseException) -> bool:
    """Tell whether the exception is a "No space left on device" error."""
    return isinstance(exc, OSError) and exc.errno == errno.ENOSPC


def check_free_space(directory: Path, required: int) -> None:
    """
    Check that the directory can hold the given number of extra bytes.

    The check is skipped when the free space is unknown (missing directory, filesystem which
    does not report its size): the write operation fails by itself if it has to.

    Args:
        directory: Local directory where the files are going to be written.
        required: Number of bytes to write.

    Raises:
        OSError: "No space left on device" (`errno.ENOSPC`), as a write on a full disk does.
    """
    try:
        usage = shutil.disk_usage(directory)
    except OSError:
        return
    if usage.total and required > usage.free:
        reason = f"No space left on device ({required} bytes required, {usage.free} available)"
        raise OSError(errno.ENOSPC, reason, str(directory))
