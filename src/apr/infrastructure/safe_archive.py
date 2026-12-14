"""Validation and safe extraction of an uploaded ZIP archive.

An uploaded archive is untrusted input. This module only checks and
unpacks it. It never imports or runs anything from the archive.

Extraction is all or nothing: the files are written into a temporary
folder next to the destination and moved into place only after every
entry has passed, so a rejected archive leaves nothing behind.

What is checked: the size of the archive, that it is a ZIP, the number of
files, unsafe names (parent folders, absolute paths, drive letters,
backslashes, NUL), symbolic links, encrypted entries, duplicate names,
the size of each file and of the whole content (counted while writing, not
only from the sizes the archive declares), the compression ratio, and
that the project contains at least one Python file.

Unpacking is not sandboxing. Files that were extracted are still
untrusted and must not be executed outside the execution sandbox.
"""

from __future__ import annotations

import io
import shutil
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_CHUNK = 64 * 1024


class ArchiveRejectedError(Exception):
    """The archive was refused. `code` says why, in a stable form."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ArchiveLimits:
    max_archive_bytes: int
    max_files: int
    max_file_bytes: int
    max_total_bytes: int
    max_ratio: int


@dataclass(frozen=True)
class ExtractionReport:
    file_count: int
    python_file_count: int
    total_bytes: int


def _check_name(name: str) -> None:
    unsafe = (
        not name
        or "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or (len(name) > 1 and name[1] == ":")
        or ".." in PurePosixPath(name).parts
    )
    if unsafe:
        raise ArchiveRejectedError(
            "unsafe_path", f"The archive contains an unsafe path: {name!r}"
        )


def extract_project_archive(
    data: bytes, destination: Path, limits: ArchiveLimits
) -> ExtractionReport:
    """Validate the archive and unpack it into `destination`."""
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")

    if not data:
        raise ArchiveRejectedError("empty", "The uploaded file is empty.")

    if len(data) > limits.max_archive_bytes:
        raise ArchiveRejectedError(
            "archive_too_large", "The uploaded file is too large."
        )

    if not data.startswith(b"PK") or not zipfile.is_zipfile(io.BytesIO(data)):
        raise ArchiveRejectedError("not_a_zip", "The file is not a ZIP archive.")

    destination = Path(destination)

    if destination.exists():
        raise FileExistsError(f"{destination} already exists")

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise ArchiveRejectedError("not_a_zip", "The ZIP archive is damaged.") from error

    with archive:
        entries = archive.infolist()
        files = [entry for entry in entries if not entry.is_dir()]

        if len(files) > limits.max_files:
            raise ArchiveRejectedError(
                "too_many_files", "The archive contains too many files."
            )

        seen = set()
        declared_total = 0

        for entry in entries:
            _check_name(entry.filename)

            if entry.filename in seen:
                raise ArchiveRejectedError(
                    "duplicate_entry",
                    f"The archive repeats the name {entry.filename!r}.",
                )
            seen.add(entry.filename)

            mode = entry.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ArchiveRejectedError(
                    "symlink", "The archive contains a symbolic link."
                )

            if entry.flag_bits & 0x1:
                raise ArchiveRejectedError(
                    "encrypted", "The archive contains an encrypted file."
                )

            if entry.file_size > limits.max_file_bytes:
                raise ArchiveRejectedError(
                    "file_too_large", f"{entry.filename!r} is too large."
                )

            declared_total += entry.file_size

        if declared_total > limits.max_total_bytes:
            raise ArchiveRejectedError(
                "archive_too_large_when_unpacked",
                "The archive is too large once unpacked.",
            )

        if declared_total > limits.max_ratio * len(data):
            raise ArchiveRejectedError(
                "suspicious_compression_ratio",
                "The archive is compressed suspiciously well.",
            )

        if not any(entry.filename.endswith(".py") for entry in files):
            raise ArchiveRejectedError(
                "no_python_files", "The archive contains no Python files."
            )

        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=".extract-", dir=destination.parent)
        )

        try:
            written_total = _write_entries(archive, entries, staging, limits)
            staging.chmod(0o755)
            staging.rename(destination)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
            shutil.rmtree(staging, ignore_errors=True)
            raise ArchiveRejectedError(
                "corrupt_archive", "The ZIP archive is damaged."
            ) from error
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    return ExtractionReport(
        file_count=len(files),
        python_file_count=sum(1 for e in files if e.filename.endswith(".py")),
        total_bytes=written_total,
    )


def _write_entries(
    archive: zipfile.ZipFile,
    entries: list[zipfile.ZipInfo],
    staging: Path,
    limits: ArchiveLimits,
) -> int:
    root = staging.resolve()
    total = 0

    for entry in entries:
        target = (root / entry.filename).resolve()

        if target != root and root not in target.parents:
            raise ArchiveRejectedError(
                "unsafe_path", f"The archive contains an unsafe path: {entry.filename!r}"
            )

        if entry.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0

        with archive.open(entry) as source, open(target, "xb") as sink:
            while chunk := source.read(_CHUNK):
                written += len(chunk)
                total += len(chunk)
                if written > limits.max_file_bytes:
                    raise ArchiveRejectedError(
                        "file_too_large", f"{entry.filename!r} is too large."
                    )
                if total > limits.max_total_bytes:
                    raise ArchiveRejectedError(
                        "archive_too_large_when_unpacked",
                        "The archive is too large once unpacked.",
                    )
                sink.write(chunk)

        target.chmod(0o644)

    return total
