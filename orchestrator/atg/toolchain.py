"""Java 17+, Maven and Git: found on the computer, or downloaded once into the app's tools folder.

Every external command atg runs goes through `command()` and `environment()`, so a computer without them
works after `install()`: Eclipse Temurin JDK 17 (Adoptium), Apache Maven 3.9 (Maven Central) and MinGit
(Git for Windows). Each download is checked against the checksum its publisher lists before it is unpacked.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

from atg.paths import tools_dir

USER_AGENT = "SpecStrike"
TOOLS = ("java", "maven", "git")
MIN_JAVA = 17
ADOPTIUM = ("https://api.adoptium.net/v3/assets/latest/17/hotspot"
            "?architecture=x64&image_type=jdk&os=windows&vendor=eclipse")
MAVEN_METADATA = "https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/maven-metadata.xml"
MAVEN_FILE = "https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/{v}/apache-maven-{v}-bin.zip"
GIT_RELEASE = "https://api.github.com/repos/git-for-windows/git/releases/latest"


class ToolchainError(RuntimeError):
    pass


@dataclass
class Tool:
    name: str
    path: str | None
    """The executable, or None when missing."""
    source: str
    """`system`, `app` (downloaded by SpecStrike) or `missing`."""
    version: str = ""
    problem: str = ""


# --- finding --------------------------------------------------------------------------------

def _app_candidates(name: str) -> list[Path]:
    root = tools_dir()
    patterns = {"java": "jdk*/bin/java.exe", "maven": "apache-maven-*/bin/mvn.cmd", "git": "mingit/cmd/git.exe"}
    return sorted(root.glob(patterns[name]), reverse=True) if root.exists() else []


def _system_candidates(name: str) -> list[str]:
    found = []
    if name == "java" and os.environ.get("JAVA_HOME"):
        found.append(str(Path(os.environ["JAVA_HOME"]) / "bin" / ("java.exe" if os.name == "nt" else "java")))
    executables = {"java": ["java"], "maven": ["mvn.cmd", "mvn"], "git": ["git"]}[name]
    found += [p for p in (shutil.which(e) for e in executables) if p]
    return [p for p in found if Path(p).exists()]


def _java_version(java: str) -> int | None:
    try:
        output = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=30).stderr
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r'version "(\d+)(?:\.(\d+))?', output)
    if not match:
        return None
    major = int(match.group(1))
    return int(match.group(2)) if major == 1 and match.group(2) else major


@lru_cache(maxsize=None)
def find(name: str) -> Tool:
    """Cached for the process; `refresh()` forgets it."""
    if name == "java":
        too_old = ""
        for source, candidates in (("system", _system_candidates("java")), ("app", [str(p) for p in _app_candidates("java")])):
            for path in candidates:
                version = _java_version(path)
                if version is not None and version >= MIN_JAVA:
                    return Tool("java", path, source, str(version))
                if version is not None:
                    too_old = f"Java {version} at {path} is too old; tests need Java {MIN_JAVA} or newer"
        return Tool("java", None, "missing", problem=too_old)
    system = _system_candidates(name)
    if system:
        return Tool(name, system[0], "system")
    app = _app_candidates(name)
    return Tool(name, str(app[0]), "app") if app else Tool(name, None, "missing")


def refresh() -> None:
    find.cache_clear()


def status() -> dict[str, Tool]:
    return {name: find(name) for name in TOOLS}


def command(name: str) -> str:
    """The executable to run for `java`, `maven` or `git`; the bare name when none is found (the call then fails
    with the system's own message)."""
    tool = find(name)
    return tool.path or {"java": "java", "maven": "mvn", "git": "git"}[name]


def environment() -> dict[str, str]:
    """The process environment with the app's tools first on PATH and JAVA_HOME set to the Java in use."""
    env = dict(os.environ)
    extra = []
    for name in TOOLS:
        tool = find(name)
        if tool.source == "app" and tool.path:
            extra.append(str(Path(tool.path).parent))
        if name == "java" and tool.path:
            env["JAVA_HOME"] = str(Path(tool.path).parent.parent)
            extra.append(str(Path(tool.path).parent))
    if extra:
        env["PATH"] = os.pathsep.join(dict.fromkeys(extra)) + os.pathsep + env.get("PATH", "")
    return env


# --- installing -------------------------------------------------------------------------------------

Report = Callable[..., None]


def install(report: Report = lambda kind, **data: None, only: tuple[str, ...] = TOOLS,
            fetch: Callable[[str], bytes] | None = None) -> dict[str, Tool]:
    """Download whatever of `only` is missing; returns the new status."""
    fetch = fetch or _fetch
    refresh()
    root = tools_dir()
    root.mkdir(parents=True, exist_ok=True)
    for name in only:
        if find(name).source != "missing":
            continue
        report("tool_started", tool=name)
        url, digest, algorithm, folder = _RESOLVE[name](fetch)
        report("tool_downloading", tool=name, url=url)
        data = fetch(url)
        actual = hashlib.new(algorithm, data).hexdigest()
        if actual.lower() != digest.lower():
            raise ToolchainError(f"{name}: the download from {url} does not match its published {algorithm} "
                                 f"checksum; nothing was installed")
        _unpack(data, root, folder)
        refresh()
        tool = find(name)
        if tool.source == "missing":
            raise ToolchainError(f"{name} was unpacked into {root} but cannot be run")
        report("tool_finished", tool=name, path=tool.path, version=tool.version)
    return status()


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response:
        return response.read()


def _resolve_java(fetch) -> tuple[str, str, str, str | None]:
    assets = json.loads(fetch(ADOPTIUM))
    package = next(a["binary"]["package"] for a in assets if a["binary"]["package"]["name"].endswith(".zip"))
    return package["link"], package["checksum"], "sha256", None


def _resolve_maven(fetch) -> tuple[str, str, str, str | None]:
    metadata = fetch(MAVEN_METADATA).decode("utf-8")
    versions = re.findall(r"<version>(3\.9\.\d+)</version>", metadata)
    if not versions:
        raise ToolchainError("no Maven 3.9 release found on Maven Central")
    version = max(versions, key=lambda v: tuple(int(x) for x in v.split(".")))
    url = MAVEN_FILE.format(v=version)
    return url, fetch(url + ".sha512").decode("utf-8").split()[0], "sha512", None


def _resolve_git(fetch) -> tuple[str, str, str, str | None]:
    release = json.loads(fetch(GIT_RELEASE))
    asset = next((a for a in release.get("assets", []) if re.fullmatch(r"MinGit-[\d.]+(\.windows\.\d+)?-64-bit\.zip", a["name"])), None)
    if asset is None:
        raise ToolchainError("no MinGit 64-bit zip in the latest Git for Windows release")
    digest = (asset.get("digest") or "").removeprefix("sha256:")
    if not digest:  # older API answers: the release notes list SHA-256 sums
        match = re.search(re.escape(asset["name"]) + r"\s*\|\s*([0-9a-f]{64})", release.get("body") or "")
        if not match:
            raise ToolchainError("the Git for Windows release lists no checksum for MinGit")
        digest = match.group(1)
    return asset["browser_download_url"], digest, "sha256", "mingit"


_RESOLVE = {"java": _resolve_java, "maven": _resolve_maven, "git": _resolve_git}


def _unpack(data: bytes, root: Path, folder: str | None) -> None:
    """Unpack a zip into `root` (its top folder kept), or into `root/folder` for archives without one."""
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        archive = Path(temporary) / "download.zip"
        archive.write_bytes(data)
        target = Path(temporary) / "unpacked"
        with zipfile.ZipFile(archive) as zipped:
            for member in zipped.namelist():
                resolved = (target / member).resolve()
                if not str(resolved).startswith(str(target.resolve())):
                    raise ToolchainError(f"unsafe path in archive: {member}")
            zipped.extractall(target)
        if folder:
            destination = root / folder
            if destination.exists():
                shutil.rmtree(destination)
            shutil.move(str(target), destination)
        else:
            for child in target.iterdir():
                destination = root / child.name
                if destination.exists():
                    shutil.rmtree(destination)
                shutil.move(str(child), destination)
