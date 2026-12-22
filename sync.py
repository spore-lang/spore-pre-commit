# /// script
# requires-python = ">=3.13"
# dependencies = ["packaging>=24.0"]
# ///
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import tomllib
from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parent
PYPROJECT = ROOT / "pyproject.toml"
README = ROOT / "README.md"

PACKAGE_NAME = os.environ.get("SPORE_PACKAGE_NAME", "spore-lang")
TARGET_BRANCH = os.environ.get("TARGET_BRANCH", "main")
REMOTE_NAME = os.environ.get("TARGET_REMOTE", "origin")
PYPI_JSON_URL = os.environ.get(
    "SPORE_PYPI_JSON_URL",
    f"https://pypi.org/pypi/{PACKAGE_NAME}/json",
)
MIRROR_SOURCE_URL_TEMPLATE = os.environ.get(
    "SPORE_MIRROR_SOURCE_URL_TEMPLATE",
    f"https://pypi.org/project/{PACKAGE_NAME}/{{version}}/",
)

BOOTSTRAP_VERSION = Version("0.0.0")
PRE_TAG_MAP = {"a": "alpha", "b": "beta", "rc": "rc"}


def main() -> None:
    current_version = read_current_version()
    maybe_publish_current_tag(current_version)
    stable_versions, prerelease_versions = find_new_versions(current_version)
    if not stable_versions and not prerelease_versions:
        print("No new releases to mirror.")
        return

    for index, version in enumerate(stable_versions):
        full_tag = full_tag_name(version)
        if remote_tag_exists(full_tag):
            print(f"Skipping existing tag {full_tag}.")
            continue

        changed_paths = update_files(version)
        if not changed_paths:
            print(f"No file changes for {full_tag}; skipping.")
            continue

        git(["add", *changed_paths])
        git(["commit", "-m", f"🔄 chore: mirror {PACKAGE_NAME} {full_tag}"])
        publish_stable_tag_set_and_release(
            version,
            push_head=True,
            latest=index == len(stable_versions) - 1,
        )

    for version in prerelease_versions:
        full_tag = full_tag_name(version)
        if remote_tag_exists(full_tag):
            print(f"Skipping existing prerelease tag {full_tag}.")
            continue
        publish_prerelease_tag_and_release(version)


def read_current_version(pyproject_path: Path = PYPROJECT) -> Version:
    with pyproject_path.open("rb") as handle:
        pyproject = tomllib.load(handle)

    requirement = Requirement(pyproject["project"]["dependencies"][0])
    specifier = next(iter(requirement.specifier), None)
    if specifier is None or specifier.operator != "==":
        raise RuntimeError(f"Expected an exact {PACKAGE_NAME} pin in pyproject.toml.")
    return Version(specifier.version)


def is_active_release(files: list[dict]) -> bool:
    return bool(files) and any(not item.get("yanked", False) for item in files)


def is_supported_prerelease(version: Version) -> bool:
    return (
        version.is_prerelease
        and not version.is_devrelease
        and not version.is_postrelease
        and len(version.release) == 3
        and version.pre is not None
        and version.pre[0] in PRE_TAG_MAP
    )


def find_new_versions(
    current_version: Version,
    *,
    fetcher=None,
    tag_exists=None,
) -> tuple[list[Version], list[Version]]:
    fetch = fetcher or fetch_text
    exists = tag_exists or remote_tag_exists
    try:
        payload = json.loads(fetch(PYPI_JSON_URL))
    except HTTPError as error:
        if error.code == 404 and current_version == BOOTSTRAP_VERSION:
            print(f"{PACKAGE_NAME} is not on PyPI yet; bootstrap state unchanged.")
            return [], []
        raise

    stable: list[Version] = []
    prereleases: list[Version] = []
    for raw_version, files in payload.get("releases", {}).items():
        if not is_active_release(files):
            continue
        version = Version(raw_version)
        if version.is_devrelease or version.is_postrelease or len(version.release) != 3:
            continue
        if version.is_prerelease:
            if is_supported_prerelease(version) and not exists(full_tag_name(version)):
                prereleases.append(version)
        elif version > current_version and not exists(full_tag_name(version)):
            stable.append(version)
    return sorted(stable), sorted(prereleases)


def update_files(
    version: Version,
    *,
    pyproject_path: Path = PYPROJECT,
    readme_path: Path = README,
) -> tuple[str, ...]:
    changed_paths: list[str] = []
    tag = full_tag_name(version)

    pyproject_before = pyproject_path.read_text(encoding="utf-8")
    pyproject_after = replace_exact(
        pyproject_before,
        r'(?m)^version = ".*"$',
        f'version = "{version}"',
    )
    pyproject_after = replace_exact(
        pyproject_after,
        rf'"{re.escape(PACKAGE_NAME)}==[^"]+"',
        f'"{PACKAGE_NAME}=={version}"',
    )
    if pyproject_after != pyproject_before:
        pyproject_path.write_text(pyproject_after, encoding="utf-8")
        changed_paths.append(pyproject_path.name)

    readme_before = readme_path.read_text(encoding="utf-8")
    readme_after = replace_exact(
        readme_before,
        r"rev: v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?",
        f"rev: {tag}",
        allow_multiple=True,
    )
    if readme_after != readme_before:
        readme_path.write_text(readme_after, encoding="utf-8")
        changed_paths.append(readme_path.name)

    return tuple(changed_paths)


def replace_exact(
    content: str,
    pattern: str,
    replacement: str,
    *,
    allow_multiple: bool = False,
) -> str:
    updated, count = re.subn(pattern, replacement, content)
    if count == 0:
        raise RuntimeError(f"Pattern not found: {pattern}")
    if not allow_multiple and count != 1:
        raise RuntimeError(f"Pattern matched {count} times: {pattern}")
    return updated


def maybe_publish_current_tag(current_version: Version) -> None:
    if current_version == BOOTSTRAP_VERSION:
        return
    if not has_remote():
        print(f"Skipping current-tag bootstrap because remote {REMOTE_NAME!r} is not configured.")
        return

    full_tag = full_tag_name(current_version)
    if remote_tag_exists(full_tag):
        return

    print(f"Publishing missing mirror tag {full_tag} for current repository state.")
    publish_stable_tag_set_and_release(current_version, push_head=False, latest=True)


def remote_tag_exists(tag_name: str) -> bool:
    if not has_remote():
        result = subprocess.run(
            ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag_name}"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--tags", REMOTE_NAME, f"refs/tags/{tag_name}"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 2:
        return False
    raise RuntimeError(result.stderr.strip() or f"git ls-remote failed for {tag_name}")


def full_tag_name(version: Version) -> str:
    if len(version.release) != 3:
        raise RuntimeError(f"Expected a three-part release version, got {version}.")
    major, minor, patch = version.release
    base = f"v{major}.{minor}.{patch}"
    if version.is_prerelease:
        if not is_supported_prerelease(version):
            raise RuntimeError(f"Unsupported prerelease version: {version}")
        assert version.pre is not None
        pre_kind, pre_num = version.pre
        return f"{base}-{PRE_TAG_MAP[pre_kind]}.{pre_num}"
    return base


def version_tag_names(version: Version) -> tuple[str, str, str]:
    if len(version.release) != 3 or version.is_prerelease:
        raise RuntimeError(f"Expected a stable three-part release version, got {version}.")

    major, minor, patch = version.release
    return (
        f"v{major}",
        f"v{major}.{minor}",
        f"v{major}.{minor}.{patch}",
    )


def publish_stable_tag_set_and_release(
    version: Version,
    *,
    push_head: bool,
    latest: bool,
) -> None:
    major_tag, minor_tag, full_tag = version_tag_names(version)
    git(["tag", "-f", major_tag])
    git(["tag", "-f", minor_tag])
    git(["tag", full_tag])

    push_args = ["push", REMOTE_NAME]
    if push_head:
        push_args.append(f"HEAD:refs/heads/{TARGET_BRANCH}")
    push_args.extend(
        [
            f"+refs/tags/{major_tag}:refs/tags/{major_tag}",
            f"+refs/tags/{minor_tag}:refs/tags/{minor_tag}",
            f"refs/tags/{full_tag}:refs/tags/{full_tag}",
        ]
    )
    git(push_args)

    release_cmd = [
        "gh",
        "release",
        "create",
        full_tag,
        "--title",
        full_tag,
        "--notes",
        f"Mirrors {PACKAGE_NAME} {version}: {MIRROR_SOURCE_URL_TEMPLATE.format(version=version)}",
        "--verify-tag",
    ]
    if latest:
        release_cmd.append("--latest")
    run(release_cmd)


def publish_prerelease_tag_and_release(version: Version) -> None:
    full_tag = full_tag_name(version)
    original_ref = git_output(["symbolic-ref", "--short", "HEAD"])
    original_sha = git_output(["rev-parse", "HEAD"])
    try:
        git(["checkout", "--detach", original_sha])
        changed_paths = update_files(version)
        if not changed_paths:
            print(f"No file changes for {full_tag}; skipping.")
            return
        git(["add", *changed_paths])
        git(["commit", "-m", f"🔄 chore: mirror {PACKAGE_NAME} {full_tag}"])
        git(["tag", full_tag])
        git(["push", REMOTE_NAME, f"refs/tags/{full_tag}:refs/tags/{full_tag}"])
        run(
            [
                "gh",
                "release",
                "create",
                full_tag,
                "--title",
                full_tag,
                "--notes",
                f"Mirrors prerelease {PACKAGE_NAME} {version}: "
                f"{MIRROR_SOURCE_URL_TEMPLATE.format(version=version)}",
                "--prerelease",
                "--latest=false",
                "--verify-tag",
            ]
        )
    finally:
        git(["checkout", "--force", original_ref])


def has_remote() -> bool:
    result = subprocess.run(
        ["git", "remote", "get-url", REMOTE_NAME],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def git(args: list[str]) -> None:
    run(["git", *args])


def git_output(args: list[str]) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def run(command: list[str]) -> None:
    subprocess.run(command, cwd=ROOT, check=True)


def fetch_text(url: str) -> str:
    request = Request(
        url,
        headers={
            "Accept": "application/json, text/plain;q=0.9, */*;q=0.8",
            "User-Agent": "spore-pre-commit-sync/1",
        },
    )
    with urlopen(request) as response:
        return response.read().decode("utf-8")


if __name__ == "__main__":
    main()
