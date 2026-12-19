"""Import regular results for a single job, without trusting VM archive paths or modes."""
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile


def extract(source: Path, job: Path) -> None:
    if job.exists() or job.is_symlink() or job.parent.is_symlink():
        raise ValueError("require a new job in a regular output directory")
    with tempfile.TemporaryDirectory(dir=job.parent) as folder, tarfile.open(source, "r|gz") as archive:
        total = 0
        for index, member in enumerate(archive):
            rel = PurePosixPath(member.name)
            total += member.size
            if (index >= 100_000 or total > 2**31 or member.size < 0
                    or not rel.parts or rel.parts[0] != job.name or ".." in rel.parts
                    or not (member.isfile() or member.isdir())):
                raise ValueError("unexpected job archive member")
            dest = Path(folder) / rel
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True, mode=0o700)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as data, dest.open("xb") as out:
                    shutil.copyfileobj(data, out)
                dest.chmod(0o600)
        root = Path(folder) / job.name
        if not root.is_dir():
            raise ValueError("missing job directory")
        root.rename(job)


if __name__ == "__main__":
    extract(Path(sys.argv[1]), Path(sys.argv[2]))
