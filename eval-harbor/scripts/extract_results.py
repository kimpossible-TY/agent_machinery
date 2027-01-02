"""Import regular results for a single job, without trusting VM archive paths or modes."""
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runner" / "src"))
from omb_runner.archive import extract_gzip_tar, receive_archive


def extract(source: Path, job: Path) -> None:
    with source.open("rb") as stream:
        extract_stream(stream, job)


def extract_stream(stream, job):
    check_destination(job)
    with tempfile.TemporaryDirectory(dir=job.parent) as folder:
        extract_gzip_tar(stream, Path(folder), roots={job.name})
        root = Path(folder) / job.name
        if not root.is_dir():
            raise ValueError("missing job directory")
        root.rename(job)


def check_destination(job):
    if job.exists() or job.is_symlink() or job.parent.is_symlink():
        raise ValueError("require a new job in a regular output directory")


def download(job, argv):
    check_destination(job)
    with tempfile.TemporaryFile(dir=job.parent) as stream:
        receive_archive(argv, stream, timeout=300)
        extract_stream(stream, job)


if __name__ == "__main__":
    if sys.argv[2:3] == ["--"]:
        try:
            download(Path(sys.argv[1]), sys.argv[3:])
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            sys.exit(f"Results transfer failed: {exc}\n{(exc.stderr or b'').decode(errors='replace')}")
    else:
        extract(Path(sys.argv[1]), Path(sys.argv[2]))
