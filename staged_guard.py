"""Run before every final commit; inspect staged blobs, including deletions."""

import subprocess
from pathlib import Path


def check(root):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args])

    rows = []
    for raw in git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR").split(
        b"\0"
    ):
        if not raw:
            continue
        path = raw.decode()
        size = int(git("cat-file", "-s", ":" + path))
        if (
            size > 2 * 1024**2
            or Path(path).suffix in (".ckpt", ".pt", ".pth", ".npy", ".npz", ".zip")
            or any(
                p in ("runs", "artifacts", "code_versions", ".env")
                for p in Path(path).parts
            )
        ):
            raise ValueError("unsafe staged file: " + path)
        rows.append((path, size))
    return rows


if __name__ == "__main__":
    for path, size in check(Path(__file__).parent):
        print(f"{size:9} {path}")
