"""Audit managed pins or resolved source dependencies; fail on incomplete scans."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def reviewed_pillow_advisory(dependency: dict, advisory: dict, version: str) -> bool:
    # 2.0.2 does not use Pillow ImageMath. Recheck if upstream publishes a
    # fix, the workbench starts using it, or the release or package changes.
    if not (version == "2.0.2" and dependency["name"].lower() == "pillow"
            and dependency.get("version") == "13.0.0" and advisory.get("fix_versions") == []
            and {advisory["id"], *advisory.get("aliases", [])} == {"CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"}):
        return False
    sources = [ROOT / "run.py", *(ROOT / "anima_webui").rglob("*.py")]
    return not any(re.search(r"imagemath|_imagingmath", path.read_text(encoding="utf-8"), re.I) for path in sources)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source", action="store_true",
                        help="Resolve pyproject runtime dependencies including transitives")
    args = parser.parse_args()
    if args.source:
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        requirements = project["project"]["dependencies"]
    else:
        manifest = json.loads((ROOT / "launcher/manifests/launcher-manifest.json").read_text(encoding="utf-8"))
        # CUDA wheel suffixes are not PyPI versions. Audit their upstream pins.
        requirements = [line.split("+")[0] if line.startswith(("torch==", "torchvision==", "torchaudio==")) else line
                        for line in manifest["pythonConstraints"]]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "runtime.txt"
        path.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        options = [] if args.source else ["--no-deps", "--disable-pip"]
        result = subprocess.run([sys.executable, "-m", "pip_audit", *options, "-r", str(path),
                                 "--strict", "--format", "json", "--output", str(args.output)], cwd=ROOT)
    if result.returncode not in (0, 1) or not args.output.is_file():
        raise SystemExit("Dependency audit did not complete")
    report = json.loads(args.output.read_text(encoding="utf-8"))
    # Match distribution names independently of version specifiers.
    expected = {re.split(r"[\s<>=!~;\[]", line, maxsplit=1)[0].lower().replace("_", "-") for line in requirements}
    actual = {item["name"].lower().replace("_", "-") for item in report.get("dependencies", [])}
    complete = expected.issubset(actual) if args.source else actual == expected
    if not complete:
        raise SystemExit("Dependency audit is incomplete")
    version = (ROOT / "launcher/version.txt").read_text(encoding="utf-8").strip()
    blockers, reviewed = [], []
    for dependency in report.get("dependencies", []):
        if dependency.get("skip_reason"):
            blockers.append(dependency["skip_reason"])
        for advisory in dependency.get("vulns", []):
            finding = f"{dependency['name']} {dependency.get('version')} {advisory['id']}"
            if reviewed_pillow_advisory(dependency, advisory, version):
                reviewed.append(finding)
            else:
                blockers.append(finding)
    for item in reviewed:
        print(f"REVIEWED UPSTREAM LIMITATION: {item} (2.0.2 only, no workbench ImageMath use, see docs/dependencies.md)")
    if result.returncode and not (blockers or reviewed):
        raise SystemExit("Dependency audit did not report success")
    for item in blockers:
        print("BLOCKING: " + item)
    if blockers:
        raise SystemExit(1)
    scope = "resolved runtime packages" if args.source else "pinned packages"
    print(f"Audit complete: {len(report['dependencies'])} {scope}, {len(reviewed)} reviewed, no unreviewed findings.")


if __name__ == "__main__":
    main()
