#!/usr/bin/env python3
import argparse
import hashlib
import json
import re
import statistics
import subprocess
import tempfile
import uuid
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Check ClamAV with a harmless custom signature")
    parser.add_argument("--image", required=True, help="Pinned ClamAV image or local image ID")
    args = parser.parse_args()
    if args.image.startswith("-"):
        parser.error("expected an image reference")

    with tempfile.TemporaryDirectory(prefix="ovm-clamav-") as temporary:
        root = Path(temporary)
        root.chmod(0o755)
        sample = b"overmindv harmless scanner fixture\n"
        # Формат HDB использует MD5 для поиска сигнатуры, не для защиты данных.
        checksum = hashlib.md5(sample, usedforsecurity=False).hexdigest()
        (root / "fixture.hdb").write_text(
            f"{checksum}:{len(sample)}:Overmindv.Test.Sample\n", encoding="ascii",
        )
        (root / "sample.txt").write_bytes(sample)
        (root / "clean.txt").write_bytes(b"clean scanner fixture\n")
        (root / "large.bin").write_bytes(b"x" * (1024 * 1024))
        for path in root.iterdir():
            path.chmod(0o644)
        script = """
            clamscan --version
            clamscan --no-summary --database=/probe/fixture.hdb /probe/clean.txt
            status=0
            detected=$(clamscan --no-summary --database=/probe/fixture.hdb /probe/sample.txt) || status=$?
            test "$status" = 1
            case "$detected" in
                *Overmindv.Test.Sample.UNOFFICIAL*FOUND*) ;;
                *) exit 1 ;;
            esac
            for run in 1 2 3; do
                clamscan --database=/probe/fixture.hdb /probe/large.bin
            done
        """
        name = f"ovm-clamav-{uuid.uuid4().hex}"
        try:
            result = subprocess.run([
                "docker", "run", "--rm", "--name", name, "--cpus", "1", "--memory", "256m",
                "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--user", "clamav",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
                "--mount", f"type=bind,source={root},target=/probe,readonly",
                "--entrypoint", "/bin/sh", args.image, "-ec", script,
            ], capture_output=True, text=True, timeout=120, check=False)
        finally:
            subprocess.run(
                ["docker", "stop", "--time", "1", name], capture_output=True, timeout=10, check=False,
            )
        if result.returncode:
            raise RuntimeError(f"ClamAV smoke failed with exit {result.returncode}")
        samples = [float(value) for value in re.findall(r"^Time:\s+([0-9.]+)\s+sec", result.stdout, re.M)]
        if len(samples) != 3:
            raise RuntimeError("ClamAV did not report all three scan times")
        print(json.dumps({
            "version": result.stdout.splitlines()[0], "clean": "passed", "signature": "detected",
            "bytes_per_scan": 1024 * 1024, "seconds": samples,
            "median_seconds": statistics.median(samples),
            "database": "one harmless HDB signature, not production throughput",
        }))


if __name__ == "__main__":
    main()
