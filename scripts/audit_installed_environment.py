"""Audit the exact packages in a selected Python environment against public advisories."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_TORCH_HOSTS = {"download.pytorch.org", "download-r2.pytorch.org"}
TORCH_PACKAGES = {"torch", "torchvision", "torchaudio"}
INVENTORY = """
import importlib.metadata as metadata, json, platform, struct, sys, sysconfig
distributions = []
for distribution in metadata.distributions():
    data = distribution.read_text("direct_url.json")
    direct = json.loads(data) if data else {}
    distributions.append({
        "name": distribution.metadata["Name"], "version": distribution.version,
        "direct": direct, "location": str(distribution.locate_file("")),
    })
print(json.dumps({"executable": sys.executable, "prefix": sys.prefix,
    "basePrefix": sys.base_prefix, "version": platform.python_version(),
    "machine": platform.machine(), "bits": struct.calcsize("P") * 8,
    "gilDisabled": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
    "distributions": distributions}))
"""


def name_key(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def inventory(python: Path) -> dict:
    output = subprocess.check_output(
        [str(python), "-I", "-B", "-c", INVENTORY], encoding="utf-8", timeout=45
    )
    result = json.loads(output)
    result["distributions"].sort(key=lambda dist: name_key(dist["name"]))
    for dist in result["distributions"]:
        direct = dist["direct"]
        if direct.get("url"):
            parsed = urlsplit(direct["url"])
            direct["url"] = parsed._replace(netloc=parsed.hostname or "", query="", fragment="").geturl()
    return result


def approved_builds(manifest: bytes) -> dict[str, dict]:
    artifacts = json.loads(manifest)["torchWheels"]
    result = {}
    for artifact in artifacts:
        name = name_key(artifact["id"])
        url = urlsplit(artifact["url"])
        filename = unquote(url.path.rsplit("/", 1)[-1])
        if (name not in TORCH_PACKAGES or name in result or url.scheme != "https"
                or url.hostname not in OFFICIAL_TORCH_HOSTS or url.username or url.password
                or not re.fullmatch(r"[a-fA-F0-9]{64}", artifact["sha256"])):
            raise ValueError("Invalid official GPU wheel identity in the launcher manifest.")
        result[name] = {"url": artifact["url"], "filename": filename, "sha256": artifact["sha256"].lower()}
    return result


def published_archive(name: str, version: str, filename: str, digest: str) -> bool:
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or not filename:
        return False
    try:
        with urlopen(f"https://pypi.org/pypi/{name}/{quote(version, safe='')}/json", timeout=15) as response:
            release = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return False
        raise
    return any(artifact["filename"] == filename and artifact["digests"]["sha256"] == digest
               and not artifact["yanked"] for artifact in release["urls"])


def advisory_versions(distributions: list[dict], approved: dict[str, dict]) -> tuple[dict, list, list]:
    requested = {}
    mappings = []
    blockers = []
    seen = set()
    for dist in distributions:
        name = name_key(dist["name"])
        version = dist["version"]
        if (name in seen or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*", version)):
            blockers.append({"name": name, "version": version, "reason": "Duplicate or invalid installed metadata."})
            continue
        seen.add(name)
        direct = dist["direct"]
        if direct.get("vcs_info") or direct.get("dir_info"):
            blockers.append({"name": name, "version": version,
                "reason": "Source or editable install has no verified public advisory version."})
            continue
        archive = direct.get("archive_info", {})
        installed_hash = (archive.get("hashes", {}).get("sha256") or
                          archive.get("hash", "").removeprefix("sha256=")).lower()
        installed_filename = unquote(urlsplit(direct.get("url", "")).path.rsplit("/", 1)[-1])
        if "+" in version:
            build = approved.get(name)
            if (build is None or installed_hash != build["sha256"] or installed_filename != build["filename"]
                    or not installed_filename.startswith(f"{name}-{version}-")):
                blockers.append({"name": name, "version": version,
                    "reason": "Local version is not a hash-matched official CUDA wheel from the supplied manifest."})
                continue
            public_version = version.split("+", 1)[0]
            mappings.append({"name": name, "installedVersion": version, "advisoryVersion": public_version, **build})
            requested[name] = public_version
        else:
            if direct:
                try:
                    matches = published_archive(name, version, installed_filename, installed_hash)
                except (OSError, ValueError) as error:
                    blockers.append({"name": name, "version": version,
                        "reason": f"Could not verify direct archive against the upstream PyPI release: {error}"})
                    continue
                if not matches:
                    blockers.append({"name": name, "version": version,
                        "reason": "Direct archive has no verified published PyPI file with that hash."})
                    continue
            requested[name] = version
    return requested, mappings, blockers


def run_audit(requested: dict, work: Path, cache: Path) -> tuple[dict, list]:
    if not requested:
        return {}, [{"reason": "No installed package could be submitted for advisory lookup."}]
    requirements = work / "advisory-versions.txt"
    requirements.write_text("\n".join(f"{name}=={version}" for name, version in sorted(requested.items())) + "\n",
                            encoding="utf-8")
    output = work / "pip-audit.json"
    process = subprocess.run(
        [sys.executable, "-B", "-m", "pip_audit", "--no-deps", "--disable-pip", "--format", "json",
         "--progress-spinner", "off", "--timeout", "15", "--cache-dir", str(cache), "-r", str(requirements),
         "--output", str(output)], encoding="utf-8", errors="replace", capture_output=True, timeout=600
    )
    if process.returncode not in (0, 1) or not output.is_file():
        return {"stderr": process.stderr, "exit": process.returncode}, [{"reason": "Public advisory lookup failed."}]
    report = json.loads(output.read_text(encoding="utf-8"))
    blockers = []
    answered = set()
    for item in report.get("dependencies", []):
        name = name_key(item["name"])
        version = item.get("version")
        skip = item.get("skip_reason")
        if name in answered or name not in requested or (not skip and requested[name] != version):
            blockers.append({"name": name, "version": version, "reason": "Advisory response identity mismatch."})
        answered.add(name)
        if skip:
            blockers.append({"name": name, "version": requested.get(name), "reason": skip})
        for advisory in item.get("vulns", []):
            blockers.append({"name": name, "version": version, "advisory": advisory["id"]})
    for missing in sorted(set(requested) - answered):
        blockers.append({"name": missing, "version": requested[missing], "reason": "No advisory response."})
    if process.returncode != 0 and not blockers:
        blockers.append({"reason": "Audit process signaled failure despite an empty finding list."})
    return report, blockers


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True, type=Path, help="Absolute path to the Python being audited")
    parser.add_argument("--output", required=True, type=Path, help="Full JSON evidence report")
    parser.add_argument("--manifest", type=Path, default=ROOT / "launcher/manifests/launcher-manifest.json",
                        help="Manifest of exact official CUDA wheel hashes, used only for public version mapping")
    args = parser.parse_args()
    if not args.python.is_absolute() or not args.python.is_file():
        parser.error("--python must name an existing executable by an absolute path.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = {"python": str(args.python), "scope": (
        "Public Python distribution advisories. CUDA mappings use a hash-matched wheel receipt and "
        "the upstream public package version. Native bundled libraries and drivers require independent review.")}
    blockers = []
    try:
        manifest = args.manifest.read_bytes()
        result["manifestSHA256"] = hashlib.sha256(manifest).hexdigest()
        data = result["inventory"] = inventory(args.python)
        requested, mappings, issues = advisory_versions(data["distributions"], approved_builds(manifest))
        result["publicVersionMappings"] = mappings
        blockers.extend(issues)
        check = subprocess.run([str(args.python), "-I", "-B", "-m", "pip", "check"], timeout=120, encoding="utf-8",
                               errors="replace", capture_output=True)
        result["pipCheck"] = {"exit": check.returncode, "stdout": check.stdout, "stderr": check.stderr}
        if check.returncode:
            blockers.append({"reason": "Installed interpreter failed pip check."})
        with tempfile.TemporaryDirectory() as directory:
            audit, issues = run_audit(requested, Path(directory), args.output.parent / "advisory-cache")
        result["advisories"] = audit
        blockers.extend(issues)
        result["unchangedInventory"] = data == inventory(args.python)
        if not result["unchangedInventory"]:
            blockers.append({"reason": "Installed inventory changed during the audit."})
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        blockers.append({"reason": f"Installed dependency audit did not complete: {error}"})
    result["blockers"] = blockers
    with tempfile.NamedTemporaryFile(dir=args.output.parent, mode="w", encoding="utf-8", delete=False) as output:
        temporary_report = Path(output.name)
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write("\n")
    try:
        temporary_report.replace(args.output)
    finally:
        temporary_report.unlink(missing_ok=True)
    count = len(result.get("inventory", {}).get("distributions", []))
    print(f"Audited {count} installed distributions. Blocking findings or coverage gaps: {len(blockers)}.")
    return int(bool(blockers))


if __name__ == "__main__":
    sys.exit(main())
