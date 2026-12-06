import json

from atg import updates


def test_versions_compare_with_prereleases_before_releases():
    order = ["0.1.0a1", "v0.1.0-alpha.2", "0.1.0-beta.1", "0.1.0rc1", "0.1.0", "v0.1.1-alpha.1", "0.2.0"]
    assert sorted(order, key=updates.version_key) == order


def test_a_newer_release_is_reported_and_cached(monkeypatch):
    monkeypatch.setattr(updates, "RELEASES_REPO", "someone/specstrike")
    monkeypatch.setattr(updates, "__version__", "0.1.0a1")
    updates._cache.clear()
    calls = []

    def fetch(url):
        calls.append(url)
        return json.dumps([{"tag_name": "v0.1.0-alpha.2", "html_url": "https://github.com/x/r/a2", "draft": False},
                           {"tag_name": "v0.2.0", "html_url": "https://github.com/x/r/draft", "draft": True},
                           {"tag_name": "v0.1.0-alpha.1", "html_url": "https://github.com/x/r/a1", "draft": False}])

    found = updates.check(fetch, now=1000)
    again = updates.check(fetch, now=2000)

    assert found["newer"] and found["latest"] == "v0.1.0-alpha.2" and found["url"].endswith("/a2")
    assert again == found and len(calls) == 1


def test_offline_says_nothing(monkeypatch):
    monkeypatch.setattr(updates, "RELEASES_REPO", "someone/specstrike")
    updates._cache.clear()

    def offline(url):
        raise OSError("no network")

    assert updates.check(offline)["latest"] is None
