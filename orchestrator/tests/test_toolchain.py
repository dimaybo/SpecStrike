import hashlib
import io
import json
import zipfile

import pytest

from atg import toolchain


def zipped(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


MAVEN_ZIP = zipped({"apache-maven-3.9.11/bin/mvn.cmd": "@echo maven"})
GIT_ZIP = zipped({"cmd/git.exe": "fake", "mingw64/bin/x": ""})


class FakeWeb:
    def __init__(self, maven=MAVEN_ZIP, git=GIT_ZIP, git_digest=None):
        self.urls = []
        self.pages = {
            toolchain.MAVEN_METADATA: b"<versions><version>3.9.2</version><version>3.9.11</version><version>4.0.0</version></versions>",
            toolchain.MAVEN_FILE.format(v="3.9.11"): maven,
            toolchain.MAVEN_FILE.format(v="3.9.11") + ".sha512": hashlib.sha512(MAVEN_ZIP).hexdigest().encode() + b"  x.zip",
            toolchain.GIT_RELEASE: json.dumps({"assets": [
                {"name": "MinGit-2.51.0-busybox-64-bit.zip", "browser_download_url": "https://x/busybox.zip"},
                {"name": "MinGit-2.51.0-64-bit.zip", "browser_download_url": "https://x/mingit.zip",
                 "digest": "sha256:" + (git_digest or hashlib.sha256(GIT_ZIP).hexdigest())}]}).encode(),
            "https://x/mingit.zip": git,
        }

    def __call__(self, url):
        self.urls.append(url)
        return self.pages[url]


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """No tools on this pretend computer; the app's tools folder is empty."""
    monkeypatch.setenv("SPECSTRIKE_TOOLS", str(tmp_path / "tools"))
    monkeypatch.setattr(toolchain, "_system_candidates", lambda name: [])
    toolchain.refresh()
    yield tmp_path / "tools"
    toolchain.refresh()


def test_missing_tools_are_downloaded_checked_and_found(isolated):
    events = []
    web = FakeWeb()

    result = toolchain.install(lambda kind, **data: events.append((kind, data.get("tool"))), only=("maven", "git"),
                               fetch=web)

    assert result["maven"].source == "app"
    assert result["maven"].path.replace("\\", "/").endswith("apache-maven-3.9.11/bin/mvn.cmd")
    assert result["git"].path.replace("\\", "/").endswith("mingit/cmd/git.exe")
    assert "https://x/busybox.zip" not in web.urls  # the plain MinGit, not the busybox build
    assert ("tool_finished", "maven") in events and ("tool_finished", "git") in events
    env = toolchain.environment()
    first = env["PATH"].split(toolchain.os.pathsep)[0].replace("\\", "/")
    assert first.endswith(("apache-maven-3.9.11/bin", "mingit/cmd"))


def test_a_checksum_mismatch_installs_nothing(isolated):
    with pytest.raises(toolchain.ToolchainError, match="does not match its published sha256"):
        toolchain.install(only=("git",), fetch=FakeWeb(git_digest="0" * 64))

    assert not (isolated / "mingit").exists()
    assert toolchain.find("git").source == "missing"


def test_an_archive_that_escapes_its_folder_is_refused(isolated):
    evil = zipped({"../../evil.txt": "x"})
    web = FakeWeb(git=evil, git_digest=hashlib.sha256(evil).hexdigest())

    with pytest.raises(toolchain.ToolchainError, match="unsafe path"):
        toolchain.install(only=("git",), fetch=web)

    assert not (isolated.parent / "evil.txt").exists()


def test_tools_already_there_are_not_downloaded(isolated, monkeypatch):
    monkeypatch.setattr(toolchain, "_system_candidates", lambda name: [__file__] if name == "git" else [])
    toolchain.refresh()
    web = FakeWeb()

    toolchain.install(only=("git",), fetch=web)

    assert web.urls == []


def test_java_versions_are_read_from_both_formats(monkeypatch):
    class Done:
        def __init__(self, stderr):
            self.stderr = stderr

    for output, major in [('openjdk version "17.0.12" 2024-07-16', 17), ('java version "1.8.0_401"', 8),
                          ('openjdk version "21" 2023-09-19', 21)]:
        monkeypatch.setattr(toolchain.subprocess, "run", lambda *a, output=output, **k: Done(output))
        assert toolchain._java_version("java") == major
