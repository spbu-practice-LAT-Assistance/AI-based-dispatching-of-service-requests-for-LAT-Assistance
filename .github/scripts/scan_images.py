"""Scan the actual Compose images without exposing the Docker socket to Trivy."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


# Trivy 0.77.0
TRIVY = "aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"


def scan(image, work, report):
    archive = work / "image.tar"
    # Keep the cache removable by the runner after the final scan.
    user = ["--user", f"{os.getuid()}:{os.getgid()}"] if os.name == "posix" else []
    subprocess.run(["docker", "save", "--output", archive, image], check=True)
    with report.open("wb") as output:
        subprocess.run([
            "docker", "run", "--rm", *user, "-v", f"{archive}:/image.tar:ro",
            "-v", f"{work / 'cache'}:/cache", TRIVY, "image", "--input", "/image.tar",
            "--cache-dir", "/cache", "--scanners", "vuln", "--severity", "HIGH,CRITICAL",
            "--no-progress", "--format", "json",
        ], stdout=output, check=True)
    results = json.loads(report.read_bytes())["Results"]
    if not results:
        raise SystemExit(f"No package inventory for {image}")
    return [item for result in results for item in result.get("Vulnerabilities", [])]


if __name__ == "__main__":
    if not sys.argv[1:]:
        raise SystemExit("Specify at least one Docker image")
    reports = Path("trivy-reports")
    reports.mkdir(exist_ok=True)
    print("## Trivy\n\n| Image | High | Critical | Fix available |\n|---|---:|---:|---:|")
    blocked = False
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "cache").mkdir()
        for image in sys.argv[1:]:
            findings = scan(image, work, reports / f"{image}.json")
            high = sum(item["Severity"] == "HIGH" for item in findings)
            critical = sum(item["Severity"] == "CRITICAL" for item in findings)
            fixable = sum(bool(item.get("FixedVersion")) for item in findings)
            print(f"| {image} | {high} | {critical} | {fixable} |")
            blocked |= fixable > 0
    if blocked:
        raise SystemExit("Trivy found fixable HIGH or CRITICAL vulnerabilities. See the JSON reports.")
