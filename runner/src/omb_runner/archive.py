"""Shared limits and extraction rules for imported gzip tar archives."""
import gzip
from pathlib import PurePosixPath
import shutil
import tarfile

from .integrations import stream_command_stdout

MAX_ARCHIVE_BYTES = 2**31
MAX_EXTRACTED_BYTES = 2**31
MAX_ARCHIVE_MEMBERS = 100_000
MAX_HEADER_BYTES = 64 * 1024


def receive_archive(argv, stream, *, timeout):
    """Stop the transfer before writing more than the compressed size limit."""
    def append(data):
        if stream.tell() + len(data) > MAX_ARCHIVE_BYTES:
            raise ValueError("compressed archive too large")
        stream.write(data)

    stream_command_stdout(argv, append, timeout=timeout, stderr_limit=2048)
    stream.seek(0)


class _BoundedReader:
    def __init__(self, stream, remaining, kind):
        self.stream = stream
        self.remaining = remaining
        self.kind = kind

    def read(self, size):
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError(f"archive exceeds {self.kind} stream limit")
        return data


class _ImportTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # tarfile handles extended headers before it yields a logical member.
        if self.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            if self.type not in (tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME):
                raise ValueError("unexpected archive member type")
            if not 0 <= self.size <= MAX_HEADER_BYTES:
                raise ValueError("archive header too large")
        return super()._proc_member(archive)

    def _reject_sparse(self, *args):
        # PAX may switch to sparse parsing before yielding the file header.
        raise ValueError("sparse archive members are unsupported")

    _proc_gnusparse_00 = _proc_gnusparse_01 = _proc_gnusparse_10 = _reject_sparse


def extract_gzip_tar(source, destination, *, roots):
    """Extract allowed roots into a private, initially empty staging directory."""
    total = 0
    count = 0
    with gzip.GzipFile(fileobj=_BoundedReader(source, MAX_ARCHIVE_BYTES, "compressed"), mode="rb") as decoded:
        # Leave room for tar headers and padding as well as regular file contents.
        bounded = _BoundedReader(decoded, MAX_EXTRACTED_BYTES + 128 * 1024**2, "decompressed")
        with tarfile.open(fileobj=bounded, mode="r|", tarinfo=_ImportTarInfo) as archive:
            while (member := archive.next()) is not None:
                # Pre-3.13 tarfile caches headers even in pipe mode. Imports
                # only extract regular files and never need past headers.
                archive.members.clear()
                count += 1
                rel = PurePosixPath(member.name)
                total += member.size
                if (count > MAX_ARCHIVE_MEMBERS or total > MAX_EXTRACTED_BYTES
                        or member.size < 0 or member.issparse() or not rel.parts
                        or rel.is_absolute() or ".." in rel.parts or rel.parts[0] not in roots
                        or not (member.isfile() or member.isdir())
                        or (member.isdir() and member.size)):
                    raise ValueError("unexpected archive member or archive limit exceeded")
                dest = destination / rel
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with archive.extractfile(member) as data, dest.open("xb") as out:
                        shutil.copyfileobj(data, out)
                    dest.chmod(0o600)
        # Finish the gzip stream to validate its trailer before publication.
        while bounded.read(64 * 1024):
            pass
