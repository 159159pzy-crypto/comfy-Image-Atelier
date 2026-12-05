"""Audit the exact packages in a selected Python environment against public advisories."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_TORCH_HOSTS = {"download.pytorch.org", "download-r2.pytorch.org"}
TORCH_PACKAGES = {"torch", "torchvision", "torchaudio"}
CUDA_REDIST = "https://developer.download.nvidia.com/compute/cuda/redist/"
NVJPEG_MANIFEST = f"{CUDA_REDIST}redistrib_13.4.2.json"
NVJPEG_ARCHIVE = "libnvjpeg/windows-x86_64/libnvjpeg-windows-x86_64-13.2.3.58-archive.zip"
NVJPEG_ARCHIVE_SIZE = 3_470_982
NVJPEG_ARCHIVE_SHA256 = "97f408e982fc71f704085e29fd3fb9daf9ec8a35c05e72d698ab2ca15f97f80e"
NVJPEG_ADVISORY = "https://github.com/NVIDIA/product-security/blob/main/2026/5910/5910.md"
TENSORRT_VFX_0101_SHA256 = "d261b5b7f5e7038f54c4b4f89e9cabe767cc03d96a0924758fa4672475051bab"
VFX_WITHOUT_TENSORRT_SHA256 = "cebaa12411f7e22b39293205c5c4d07b8073d14ca1e0e7727ee4375207a36445"
TENSORRT_ADVISORIES = [f"https://github.com/NVIDIA/product-security/blob/main/2026/{n}/{n}.md" for n in (5855, 5921)]
DLSS_RTX40_SIGNATURE_MISMATCH = "ceb6432f6fbdf44d886014bcd47241932bf8b67439feef9bbdd0961436662650"
DLSS_UNSIGNED_HOST = "9ec879388e573bebbf7886dccbdc885641d945420fdf4bb80bac6c657094160c"
DLSS_VENDOR = "https://www.nvidia.com/en-us/geforce/technologies/dlss/"
FFMPEG_KNOWN_ADVISORIES = (
    ("CVE-2026-135709", (9, 1, 0), ("ogg",)),
    ("CVE-2026-135710", (9, 1, 0), ("vmd",)),
    ("CVE-2026-135734", (9, 1, 0), ("deflicker",)),
    ("CVE-2026-135736", (9, 1, 0), ("deband",)),
    ("CVE-2026-135737", (9, 1, 0), ("tmidequalizer",)),
    ("CVE-2026-135733", (9, 1, 1), ("zmq", "azmq")),
)
INVENTORY = """
import importlib.metadata as metadata, json, platform, struct, sys, sysconfig
distributions = []
for distribution in metadata.distributions():
    data = distribution.read_text("direct_url.json")
    direct = json.loads(data) if data else {}
    distributions.append({
        "name": distribution.metadata["Name"], "version": distribution.version,
        "direct": direct, "location": str(distribution.locate_file("")),
        "requires": distribution.requires or [],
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


def approved_vendor_wheels(attention: bytes, nvidia: bytes) -> dict[tuple[str, str], dict]:
    optional = json.loads(attention).get("optionalAttention", {}).get("wheels", [])
    artifacts = [("mslk", row) for row in optional if row["name"] == "mslk"]
    artifacts.extend(("nvidia-vfx", row) for row in json.loads(nvidia)["vfxWheels"])
    approved = {}
    for name, artifact in artifacts:
        url = urlsplit(artifact["url"])
        digest = artifact["sha256"].lower()
        filename = unquote(url.path.rsplit("/", 1)[-1])
        if (url.scheme != "https" or url.username or url.password or url.query or url.fragment
                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or (name == "mslk" and url.hostname not in OFFICIAL_TORCH_HOSTS)
                or (name == "nvidia-vfx" and url.hostname != "pypi.nvidia.com")):
            raise ValueError("Invalid official vendor wheel identity in the launcher manifest.")
        approved[name, digest] = {"name": name, "version": artifact["version"], "sha256": digest,
                                   "filename": filename, "url": artifact["url"]}
    return approved


def advisory_versions(distributions: list[dict], approved: dict[str, dict],
                      vendors: dict[tuple[str, str], dict] | None = None) -> tuple[dict, list, list, list]:
    requested = {}
    mappings = []
    blockers = []
    vendor_wheels = []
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
        vendor = (vendors or {}).get((name, installed_hash))
        if vendor and vendor["version"] == version and vendor["filename"] == installed_filename:
            vendor_wheels.append(vendor)
            continue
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
    return requested, mappings, blockers, vendor_wheels


def vendor_read(url: str) -> str:
    with urlopen(Request(url, headers={"User-Agent": "Atelier-Installed-Dependency-Audit"}), timeout=15) as response:
        if 'rel="next"' in response.headers.get("Link", ""):
            raise ValueError(f"Vendor endpoint returned an incomplete page: {url}")
        return response.read().decode("utf-8-sig")


def ffmpeg_advisory_findings(version: str, features: set[str]) -> list[dict]:
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:$|[-+\s])", version)
    if not match:
        raise ValueError(f"Cannot identify the installed FFmpeg release: {version}")
    release = tuple(int(part or 0) for part in match.groups())
    findings = []
    for advisory, fixed_from, affected_features in FFMPEG_KNOWN_ADVISORIES:
        present = sorted(features.intersection(affected_features))
        if release < fixed_from and present:
            findings.append({"id": advisory, "features": present,
                             "advisory": f"https://www.cve.org/CVERecord?id={advisory}"})
    return findings


def scan_windows_bundled_ffmpeg(python: Path, distribution: dict) -> dict:
    name = name_key(distribution["name"])

    def probe(command: list[str]) -> str:
        return subprocess.check_output(command, timeout=30, encoding="utf-8", errors="replace")

    if name == "av":
        source = """
import av, json
print(json.dumps({'version': av.ffmpeg_version_info, 'libraries': av.library_versions,
                  'features': sorted(av.formats_available | av.filter.filters_available)}))
"""
        native = json.loads(probe([str(python), "-I", "-B", "-c", source]))
    else:
        package = Path(distribution["location"]) / "imageio_ffmpeg" / "binaries"
        files = list(package.glob("ffmpeg-win-x86_64-*.exe"))
        if len(files) != 1:
            raise ValueError("Expected one Windows x64 FFmpeg executable in the installed imageio-ffmpeg wheel.")
        executable = files[0]
        version = re.search(r"^ffmpeg version\s+(\S+)", probe([str(executable), "-version"]), re.MULTILINE)
        if not version:
            raise ValueError("The installed imageio-ffmpeg executable did not report its FFmpeg release.")
        features = set()
        for kind in ("-filters", "-formats"):
            for line in probe([str(executable), "-hide_banner", kind]).splitlines():
                parts = line.split()
                if len(parts) > 1:
                    features.update(parts[1].split(","))
        with executable.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        native = {"version": version.group(1), "executable": str(executable), "sha256": digest, "features": sorted(features)}
    features = set(native.pop("features"))
    return {"component": "FFmpeg", "distribution": name, "packageVersion": distribution["version"], **native,
            "checkedFeatures": sorted(features.intersection(feature for _, _, group in FFMPEG_KNOWN_ADVISORIES for feature in group)),
            "findings": ffmpeg_advisory_findings(native["version"], features)}


def scan_windows_nvjpeg(site_packages: Path) -> dict:
    manifest = json.loads(vendor_read(NVJPEG_MANIFEST))["libnvjpeg"]
    artifact = manifest["windows-x86_64"]
    if (manifest["version"] != "13.2.3.58" or artifact["relative_path"] != NVJPEG_ARCHIVE
            or int(artifact["size"]) != NVJPEG_ARCHIVE_SIZE or artifact["sha256"] != NVJPEG_ARCHIVE_SHA256):
        raise ValueError("Official NVIDIA manifest differs from the fixed nvJPEG archive identity.")
    archive_url = CUDA_REDIST + NVJPEG_ARCHIVE
    with urlopen(archive_url, timeout=20) as response:
        archive = response.read(NVJPEG_ARCHIVE_SIZE + 1)
    archive_hash = hashlib.sha256(archive).hexdigest()
    if len(archive) != NVJPEG_ARCHIVE_SIZE or archive_hash != NVJPEG_ARCHIVE_SHA256:
        raise ValueError("Official NVIDIA fixed nvJPEG archive failed byte and SHA-256 verification.")
    library = site_packages / "torchvision" / "nvjpeg64_13.dll"
    dll = "libnvjpeg-windows-x86_64-13.2.3.58-archive/bin/x64/nvjpeg64_13.dll"
    with ZipFile(io.BytesIO(archive)) as zipped:
        with zipped.open(dll) as fixed:
            fixed_hash = hashlib.file_digest(fixed, "sha256").hexdigest()
    with library.open("rb") as installed:
        actual_hash = hashlib.file_digest(installed, "sha256").hexdigest()
    return {"id": "CVE-2026-65160", "advisory": NVJPEG_ADVISORY, "installedPath": str(library),
            "installedSHA256": actual_hash, "fixedSHA256": fixed_hash, "fixedComponentVersion": manifest["version"],
            "fixedToolkitRelease": "CUDA Toolkit 13.4 Update 1", "manifest": NVJPEG_MANIFEST,
            "fixedArchive": archive_url, "archiveSHA256": archive_hash, "archiveMember": dll,
            "matchesFixedArchive": actual_hash == fixed_hash}


def scan_windows_vfx_tensorrt(dist: dict, vendor_wheels: list[dict], inventory: list[dict]) -> dict:
    installed_package = Path(dist["location"]) / "nvvfx"
    verified = next((item for item in vendor_wheels if item["name"] == "nvidia-vfx"), None)
    native_dependency = re.compile(r"^(?:nvidia[-_])?(?:tensorrt|nvinfer|nvonnxparser)\b", re.I)
    tensor_dependencies = [requirement for requirement in dist["requires"] if native_dependency.search(requirement)]
    separate_packages = [item["name"] for item in inventory if native_dependency.search(item["name"])]
    identities = []
    for library in sorted(installed_package.rglob("*.dll")):
        if not library.name.lower().startswith(("nvinfer", "nvonnxparser", "tensorrt")):
            continue
        with library.open("rb") as installed:
            digest = hashlib.file_digest(installed, "sha256").hexdigest()
        evidence = {"path": str(library), "sha256": digest}
        if digest == TENSORRT_VFX_0101_SHA256:
            # This exact binary was identified by NVIDIA's getInferLibVersion/getInferLibBuild exports.
            evidence.update({"version": "10.9.0", "build": 34, "affected": True})
        identities.append(evidence)
    status = "unresolved"
    if any(item.get("affected") for item in identities):
        status = "affected"
    elif (verified and verified["sha256"] == VFX_WITHOUT_TENSORRT_SHA256 and verified["version"] == "0.2.0.0"
          and (installed_package / "_ext.pyd").is_file() and (installed_package / "libs/NVVideoEffects.dll").is_file()
          and not identities and not tensor_dependencies and not separate_packages):
        status = "absent"
    return {"component": "TensorRT in NVIDIA Video Effects", "advisories": TENSORRT_ADVISORIES,
            "cves": ["CVE-2026-65167"], "libraries": identities, "sourceWheel": verified,
            "declaredTensorRTDependencies": tensor_dependencies, "separateTensorRTPackages": separate_packages,
            "status": status}


def dlss_release_provenance(manifest: bytes) -> dict:
    data = json.loads(manifest)
    rtx40 = next((item for item in data.get("dlssRuntimes", []) if item["generation"] == "rtx40"), None)
    result = {"component": "DLSS 5 native release eligibility", "vendor": DLSS_VENDOR,
              "status": "blocked", "reason": "No vetted DLSS 5 release artifact is available for the required RTX 40 environment."}
    if rtx40:
        host = data["dlssHost"]
        runtime = rtx40["dll"]
        result.update({"archive": rtx40["archive"]["url"], "archiveSHA256": rtx40["archive"]["sha256"],
                       "host": {**host, "authenticode": "NotSigned" if host["sha256"] == DLSS_UNSIGNED_HOST else "Unverified"},
                       "rtx40": {**runtime, "authenticode": "HashMismatch" if runtime["sha256"] == DLSS_RTX40_SIGNATURE_MISMATCH else "Unverified"}})
    return result


def vendor_index_match(artifact: dict, index: str) -> None:
    marker = f"{artifact['filename']}#sha256={artifact['sha256']}"
    if marker not in unquote(vendor_read(index)):
        raise ValueError("Vendor package index does not contain the exact installed wheel hash.")


def scan_mslk(artifact: dict) -> dict:
    index = "https://download.pytorch.org/whl/cu132/mslk/"
    repo = "https://api.github.com/repos/meta-pytorch/MSLK"
    version = artifact["version"].split("+", 1)[0]
    vendor_index_match(artifact, index)
    tag = f"{repo}/git/ref/tags/v{version}"
    reference = json.loads(vendor_read(tag))
    if reference["ref"] != f"refs/tags/v{version}" or not re.fullmatch(r"[a-f0-9]{40}", reference["object"]["sha"]):
        raise ValueError("MSLK tagged upstream release identity could not be verified.")
    endpoints = [f"{repo}/security-advisories?state=published&per_page=100",
                 f"https://api.github.com/advisories?ecosystem=pip&affects=mslk%40{version}&per_page=100"]
    findings = []
    for source in endpoints:
        advisories = json.loads(vendor_read(source))
        if not isinstance(advisories, list):
            raise ValueError("Invalid MSLK advisory response.")
        findings.extend({"id": item["ghsa_id"], "source": source} for item in advisories)
    return {"sources": [index, tag, *endpoints], "tagObject": reference["object"]["sha"], "findings": findings}


def scan_nvidia_vfx(artifact: dict) -> dict:
    index = "https://pypi.nvidia.com/nvidia-vfx/"
    repo = "https://api.github.com/repos/NVIDIA/product-security"
    vendor_index_match(artifact, index)
    branch = f"{repo}/branches/main"
    commit = json.loads(vendor_read(branch))["commit"]["sha"]
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Invalid commit in NVIDIA PSIRT advisory source.")
    tree = json.loads(vendor_read(f"{repo}/git/trees/{commit}?recursive=1"))
    paths = sorted(item["path"] for item in tree["tree"] if re.fullmatch(r"20[0-9]{2}/CVE_index\.csv", item["path"]))
    if tree["truncated"] or not paths or not any(path.startswith("2026/") for path in paths):
        raise ValueError("NVIDIA advisory index response is incomplete.")
    sources = [index, branch]
    findings = []
    reviewed = 0
    product_name = re.compile(r"\b(?:nvidia[-_ ]vfx|maxine|video effects|video\s*super\s*res(?:olution)?)\b", re.I)
    for path in paths:
        source = f"https://raw.githubusercontent.com/NVIDIA/product-security/{commit}/{path}"
        sources.append(source)
        reader = csv.DictReader(io.StringIO(vendor_read(source)), delimiter=";")
        columns = {"CVE", "Bulletin", "Affected Product", "Affected Version", "Fixed In"}
        if not columns.issubset(reader.fieldnames or []):
            raise ValueError("NVIDIA advisory index has an unexpected schema.")
        rows = list(reader)
        if not rows:
            raise ValueError("An NVIDIA advisory index returned no records.")
        reviewed += len(rows)
        for row in rows:
            if product_name.search(row["Affected Product"] or ""):
                findings.append({"id": row["CVE"], "product": row["Affected Product"],
                                 "affectedVersion": row["Affected Version"], "source": source})
    return {"sources": sources, "advisoryRepositoryCommit": commit, "rowsReviewed": reviewed, "findings": findings}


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
    parser.add_argument("--attention-manifest", type=Path, default=ROOT / "launcher/manifests/runtime-dependencies.json")
    parser.add_argument("--nvidia-manifest", type=Path, default=ROOT / "launcher/manifests/nvidia-runtime.json")
    parser.add_argument("--require-dlss", action="store_true", help="Include the RTX 40 DLSS 5 native release gate")
    args = parser.parse_args()
    if not args.python.is_absolute() or not args.python.is_file():
        parser.error("--python must name an existing executable by an absolute path.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = {"python": str(args.python), "scope": (
        "Public Python distribution advisories. CUDA mappings use a hash-matched wheel receipt and "
        "the upstream public package version. Listed native checks cover the identified component and advisory only.")}
    blockers = []
    try:
        manifest = args.manifest.read_bytes()
        result["manifestSHA256"] = hashlib.sha256(manifest).hexdigest()
        attention = args.attention_manifest.read_bytes()
        nvidia = args.nvidia_manifest.read_bytes()
        result["vendorManifestSHA256"] = {"attention": hashlib.sha256(attention).hexdigest(),
                                          "nvidia": hashlib.sha256(nvidia).hexdigest()}
        data = result["inventory"] = inventory(args.python)
        requested, mappings, issues, vendor_wheels = advisory_versions(data["distributions"], approved_builds(manifest),
                                                                       approved_vendor_wheels(attention, nvidia))
        result["publicVersionMappings"] = mappings
        blockers.extend(issues)
        native_reports = result["nativeAdvisories"] = []
        if args.require_dlss:
            dlss = dlss_release_provenance(nvidia)
            native_reports.append(dlss)
            blockers.append({"name": "dlss5", "reason": dlss["reason"]})
        if sys.platform == "win32":
            for item in data["distributions"]:
                name = name_key(item["name"])
                if name not in {"av", "imageio-ffmpeg"}:
                    continue
                try:
                    media = scan_windows_bundled_ffmpeg(args.python, item)
                    native_reports.append(media)
                    for finding in media["findings"]:
                        blockers.append({"name": name, "advisory": finding["id"],
                                         "reason": f"Installed FFmpeg {media['version']} exposes an affected native component."})
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                    blockers.append({"name": name, "reason": f"Installed FFmpeg advisory check did not complete: {error}"})
        vfx = next((item for item in data["distributions"] if name_key(item["name"]) == "nvidia-vfx"), None)
        if vfx and sys.platform == "win32":
            try:
                tensorrt = scan_windows_vfx_tensorrt(vfx, vendor_wheels, data["distributions"])
                native_reports.append(tensorrt)
                if tensorrt["status"] != "absent":
                    reason = ("The installed NVIDIA VFX wheel contains affected TensorRT 10.9.0 build 34."
                              if tensorrt["status"] == "affected" else "The installed NVIDIA VFX TensorRT has no fixed-build proof.")
                    blockers.append({"name": "nvidia-vfx", "advisory": tensorrt["cves"][0], "reason": reason})
            except OSError as error:
                blockers.append({"name": "nvidia-vfx", "reason": f"TensorRT fixed-build check did not complete: {error}"})
        if any(row["name"] == "torchvision" and row["filename"].endswith("-win_amd64.whl") for row in mappings):
            torchvision = next(item for item in data["distributions"] if name_key(item["name"]) == "torchvision")
            try:
                review = scan_windows_nvjpeg(Path(torchvision["location"]))
                native_reports.append(review)
                if not review["matchesFixedArchive"]:
                    blockers.append({"name": "torchvision", "advisory": review["id"],
                                     "reason": "The installed nvJPEG DLL could not be matched to the fixed NVIDIA build."})
            except (OSError, ValueError, KeyError, BadZipFile) as error:
                blockers.append({"name": "torchvision", "advisory": "CVE-2026-65160",
                                 "reason": f"The installed nvJPEG DLL fixed-build check did not complete: {error}"})
        vendor_reports = result["vendorAdvisories"] = []
        for artifact in vendor_wheels:
            try:
                review = scan_mslk(artifact) if artifact["name"] == "mslk" else scan_nvidia_vfx(artifact)
                vendor_reports.append({"artifact": artifact, **review})
                for finding in review["findings"]:
                    blockers.append({"name": artifact["name"], "version": artifact["version"], "advisory": finding})
            except (OSError, ValueError, KeyError) as error:
                blockers.append({"name": artifact["name"], "version": artifact["version"],
                                 "reason": f"Official vendor advisory lookup did not complete: {error}"})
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
