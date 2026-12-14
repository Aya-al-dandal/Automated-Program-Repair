import io
import stat
import zipfile

import pytest

from apr.infrastructure.safe_archive import (
    ArchiveLimits,
    ArchiveRejectedError,
    extract_project_archive,
)

LIMITS = ArchiveLimits(
    max_archive_bytes=100_000,
    max_files=20,
    max_file_bytes=50_000,
    max_total_bytes=200_000,
    max_ratio=100,
)


def _zip(entries, *, compression=zipfile.ZIP_DEFLATED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _reject(data, tmp_path, code, limits=LIMITS):
    with pytest.raises(ArchiveRejectedError) as raised:
        extract_project_archive(data, tmp_path / "out", limits)
    assert raised.value.code == code
    return raised.value


def test_a_valid_python_project_is_extracted(tmp_path):
    data = _zip({"pkg/__init__.py": "", "pkg/mod.py": "x = 1\n", "README.md": "hi"})

    report = extract_project_archive(data, tmp_path / "out", LIMITS)

    assert (tmp_path / "out" / "pkg" / "mod.py").read_text() == "x = 1\n"
    assert report.file_count == 3
    assert report.python_file_count == 2


def test_data_that_is_not_a_zip_is_rejected(tmp_path):
    _reject(b"this is not a zip", tmp_path, "not_a_zip")


def test_an_empty_upload_is_rejected(tmp_path):
    _reject(b"", tmp_path, "empty")


def test_an_archive_over_the_size_limit_is_rejected(tmp_path):
    data = _zip({"a.py": "x"})
    limits = ArchiveLimits(10, 20, 50_000, 200_000, 100)

    _reject(data, tmp_path, "archive_too_large", limits)


@pytest.mark.parametrize(
    "name", ["../evil.py", "a/../../evil.py", "/abs/evil.py", "C:/evil.py", "a\\..\\evil.py"]
)
def test_path_traversal_and_absolute_paths_are_rejected(tmp_path, name):
    _reject(_zip({name: "x", "ok.py": "y"}), tmp_path, "unsafe_path")

    assert not (tmp_path / "evil.py").exists()


def test_nothing_is_left_behind_when_an_archive_is_rejected(tmp_path):
    _reject(_zip({"ok.py": "y", "../evil.py": "x"}), tmp_path, "unsafe_path")

    assert not (tmp_path / "out").exists()


def test_a_symbolic_link_is_rejected(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
        archive.writestr("ok.py", "x")

    _reject(buffer.getvalue(), tmp_path, "symlink")


def test_too_many_files_are_rejected(tmp_path):
    data = _zip({f"f{i}.py": "x" for i in range(21)})

    _reject(data, tmp_path, "too_many_files")


def test_a_file_over_the_per_file_limit_is_rejected(tmp_path):
    data = _zip({"big.py": "a" * 60_000})

    _reject(data, tmp_path, "file_too_large")


def test_a_total_size_over_the_limit_is_rejected(tmp_path):
    limits = ArchiveLimits(100_000, 20, 50_000, 60_000, 100_000)
    data = _zip({"a.py": "a" * 40_000, "b.py": "b" * 40_000}, compression=zipfile.ZIP_STORED)

    _reject(data, tmp_path, "archive_too_large_when_unpacked", limits)


def test_an_archive_bomb_is_rejected_by_the_compression_ratio(tmp_path):
    limits = ArchiveLimits(100_000, 20, 50_000_000, 50_000_000, 100)
    data = _zip({"zeros.py": "0" * 5_000_000})

    _reject(data, tmp_path, "suspicious_compression_ratio", limits)


def test_sizes_that_do_not_match_the_content_are_rejected_while_extracting(tmp_path, monkeypatch):
    data = _zip({"a.py": "a" * 40_000})
    real_infolist = zipfile.ZipFile.infolist

    def lying(self):
        infos = real_infolist(self)
        for info in infos:
            info.file_size = 10
        return infos

    monkeypatch.setattr(zipfile.ZipFile, "infolist", lying)

    _reject(data, tmp_path, "corrupt_archive")
    assert not (tmp_path / "out").exists()


def test_an_encrypted_entry_is_rejected(tmp_path):
    data = bytearray(_zip({"a.py": "x"}))
    # set the "encrypted" bit in both the local header and the central directory
    for marker in (b"PK\x03\x04", b"PK\x01\x02"):
        index = data.index(marker)
        offset = index + (6 if marker == b"PK\x03\x04" else 8)
        data[offset] |= 1

    _reject(bytes(data), tmp_path, "encrypted")


def test_an_archive_without_python_files_is_rejected(tmp_path):
    _reject(_zip({"README.md": "hi"}), tmp_path, "no_python_files")


def test_duplicate_entry_names_are_rejected(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.py", "1")
        with pytest.warns(UserWarning):
            archive.writestr("a.py", "2")

    _reject(buffer.getvalue(), tmp_path, "duplicate_entry")


def test_extracted_files_are_not_executable(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("run.py")
        info.external_attr = 0o755 << 16
        archive.writestr(info, "x")

    extract_project_archive(buffer.getvalue(), tmp_path / "out", LIMITS)

    assert (tmp_path / "out" / "run.py").stat().st_mode & 0o111 == 0
