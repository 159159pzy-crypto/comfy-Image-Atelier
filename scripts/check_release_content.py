"""Reject local state and internal notes from the files selected for release."""
from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_MARKDOWN = {
    "README.md", "CHANGELOG.md", "RELEASE_NOTES.md",
    "launcher/README.md", "docs/guide.md", "docs/dependencies.md",
    "launcher/docs/architecture.md",
    "CONTRIBUTING.md", "SECURITY.md", ".github/pull_request_template.md",
}
LOCAL_PARTS = {
    ".git", ".codex-local", ".claude", ".launcher", ".anima-temp", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".ruff_cache", ".playwright-cli",
    "node_modules", "bin", "obj", "test-results", "playwright-report",
}
LOCAL_ROOTS = {"data", "output", "dist", "tools", "anima_natural", "anima_studio"}
VENDORED_ARCHIVES = {
    # Embedded by the launcher; retain the reviewed source archive in source releases.
    "launcher/vendor/packaging-26.0.zip": "e5b1dfcdf8311b0c161ddda81ed7c1db9216ed42d4740a5460b42a03075cf56c",
}
MACHINE_PATH = re.compile(r"(?i)(?:(?<![a-z0-9])[a-z]:[\\/]|/Users/|/home/)")
# Launchers through 2.0.2 scan the raw release body as a download payload, including Markdown punctuation.
LEGACY_HTTPS_URL = re.compile(r'https://[^\s"<>]+', re.IGNORECASE)


def check_path(name: str) -> None:
    path = PurePosixPath(name)
    if set(path.parts) & LOCAL_PARTS or path.parts[0] in LOCAL_ROOTS:
        raise ValueError(f"Local directory selected for release: {name}")
    if path.name.startswith(".env") or (path.suffix.lower() in {".pyc", ".log", ".lnk", ".exe", ".dll", ".pdb", ".zip"}
                                        and name not in VENDORED_ARCHIVES):
        raise ValueError(f"Local or generated file selected for release: {name}")
    if path.suffix.lower() == ".md" and name not in PUBLIC_MARKDOWN:
        raise ValueError(f"Unapproved Markdown selected for release: {name}")


def check_release_content() -> None:
    # Include new source files during local development too. A clean release
    # checkout has no untracked files, but developers should be able to run
    # the same gate before staging a new document or regression test.
    names = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT,
    ).decode("utf-8").split("\0")
    names = [name for name in names if name]
    # Match GitHub's source archives: keep internal evidence in Git without
    # publishing it or weakening the public-document allowlist.
    attributes = subprocess.check_output(
        ["git", "check-attr", "-z", "--stdin", "export-ignore"],
        input=("\0".join(names) + "\0").encode("utf-8"), cwd=ROOT,
    ).decode("utf-8").split("\0")
    excluded = {attributes[i] for i in range(0, len(attributes) - 2, 3)
                if attributes[i + 2] == "set"}
    names = [name for name in names if name not in excluded]
    for name in names:
        check_path(name)
        path = ROOT / name
        if not path.is_file():
            raise ValueError(f"Tracked release file is missing: {name}")
        if name in VENDORED_ARCHIVES and hashlib.sha256(path.read_bytes()).hexdigest() != VENDORED_ARCHIVES[name]:
            raise ValueError(f"Vendored archive checksum mismatch: {name}")
        if name in PUBLIC_MARKDOWN:
            content = path.read_text(encoding="utf-8")
            if MACHINE_PATH.search(content):
                raise ValueError(f"Machine-specific path in public documentation: {name}")
            if name == "RELEASE_NOTES.md" and any("#" in url for url in LEGACY_HTTPS_URL.findall(content)):
                raise ValueError(
                    "RELEASE_NOTES.md contains an HTTPS fragment that blocks updates in legacy launchers. "
                    "Remove the fragment and use [guide](<https://example.org/guide>)."
                )
            for target in re.findall(r"\]\(([^)]+)\)", content):
                if "://" not in target and not target.startswith("#"):
                    linked = (path.parent / target.split("#", 1)[0]).resolve()
                    relative = linked.relative_to(ROOT).as_posix()
                    if relative not in names:
                        raise ValueError(f"Documentation link is absent from release: {name} -> {target}")
    print(f"Release content: {len(names)} source files; public documentation and local-state exclusions verified.")


if __name__ == "__main__":
    check_release_content()
