"""Prepare a hash-checked offline installer for the build host's OS and Python."""

import argparse
import hashlib
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    destination = args.output.resolve()
    if destination.exists():
        parser.error("Choose a new directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        root = Path(temporary)
        bundle = root / "wheels"
        bundle.mkdir()
        uv = ["uv", "--native-tls"]
        subprocess.run([*uv, "venv", "--seed", "--python", "3.12", root / "tools"], check=True)
        requirements = bundle / "requirements.txt"
        subprocess.run(
            [
                *uv,
                "export",
                "--locked",
                "--no-dev",
                "--all-extras",
                "--no-emit-project",
                "--output-file",
                requirements,
            ],
            cwd=ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                root / "tools/bin/python",
                "-m",
                "pip",
                "download",
                "--require-hashes",
                "--only-binary=:all:",
                "-r",
                requirements,
                "-d",
                bundle,
            ],
            check=True,
        )
        subprocess.run([*uv, "build", "--wheel", "--out-dir", bundle], cwd=ROOT, check=True)
        (wheel,) = bundle.glob("segretrace-*.whl")
        sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
        with requirements.open("a") as out:
            out.write(f"\nsegretrace=={wheel.name.split('-')[1]} --hash=sha256:{sha}\n")
        bundle.rename(destination)
    print(f"Offline bundle ready at {destination}")


if __name__ == "__main__":
    main()
