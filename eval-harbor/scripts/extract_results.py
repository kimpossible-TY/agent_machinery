"""Import regular results for a single job, without trusting VM archive paths or modes."""
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runner" / "src"))
from omb_runner.archive import extract_gzip_tar


def extract(source: Path, job: Path) -> None:
    if job.exists() or job.is_symlink() or job.parent.is_symlink():
        raise ValueError("require a new job in a regular output directory")
    with source.open("rb") as stream, tempfile.TemporaryDirectory(dir=job.parent) as folder:
        extract_gzip_tar(stream, Path(folder), roots={job.name})
        root = Path(folder) / job.name
        if not root.is_dir():
            raise ValueError("missing job directory")
        root.rename(job)


if __name__ == "__main__":
    extract(Path(sys.argv[1]), Path(sys.argv[2]))
