"""`atg sync`: parse the spec, store a snapshot, and update each endpoint's lifecycle status."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from atg.repository import SqliteRepository
from atg.spec import load_spec


@dataclass
class SyncReport:
    new: list[str] = field(default_factory=list)
    """Endpoints seen for the first time."""
    stale: list[str] = field(default_factory=list)
    """Definition changed since its tests were generated."""
    updated: list[str] = field(default_factory=list)
    """Definition changed, but no tests exist yet; only the stored definition is refreshed."""
    removed: list[str] = field(default_factory=list)
    """In the previous sync, missing from this one."""
    restored: list[str] = field(default_factory=list)
    """Marked removed earlier, back in the spec now."""
    unchanged: list[str] = field(default_factory=list)
    possible_renames: list[tuple[str, str]] = field(default_factory=list)
    """(removed key, new key) pairs with identical definitions; the user decides."""


def sync(source: str | Path, repo: SqliteRepository) -> SyncReport:
    spec = load_spec(source)
    repo.save_snapshot(str(source), spec.endpoints)
    report = SyncReport()

    for endpoint in spec.endpoints:
        existing = repo.endpoint(endpoint.key)
        if existing is None:
            repo.upsert_endpoint(endpoint, status="new")
            report.new.append(endpoint.key)
        elif existing.status == "removed":
            repo.upsert_endpoint(endpoint, status=_status_against_tests(endpoint.hash, existing.generated_hash))
            report.restored.append(endpoint.key)
        elif existing.hash == endpoint.hash:
            report.unchanged.append(endpoint.key)
        elif existing.generated_hash is None:
            repo.upsert_endpoint(endpoint, status=existing.status)
            report.updated.append(endpoint.key)
        else:
            status = _status_against_tests(endpoint.hash, existing.generated_hash)
            repo.upsert_endpoint(endpoint, status=status)
            if status == "stale":
                report.stale.append(endpoint.key)
            else:
                report.unchanged.append(endpoint.key)

    present = {e.key for e in spec.endpoints}
    removed_records = []
    for record in repo.endpoints():
        if record.key not in present and record.status != "removed":
            repo.set_status(record.key, "removed")
            report.removed.append(record.key)
            removed_records.append(record)

    _flag_possible_renames(spec.endpoints, report, removed_records, repo)
    return report


def _flag_possible_renames(endpoints, report: SyncReport, removed_records, repo: SqliteRepository) -> None:
    """A removed and a new endpoint with the same method and the same definition are probably one endpoint renamed."""
    new_endpoints = [e for e in endpoints if e.key in set(report.new)]
    for old in removed_records:
        method = old.key.split(" ", 1)[0]
        for candidate in new_endpoints:
            if candidate.key.split(" ", 1)[0] == method and candidate.hash == old.hash:
                repo.upsert_endpoint(candidate, status="new", rename_of=old.key)
                report.possible_renames.append((old.key, candidate.key))
                break


def _status_against_tests(current_hash: str, generated_hash: str | None) -> str:
    """Status relative to the definition the endpoint's tests were written for."""
    if generated_hash is None:
        return "new"
    return "generated" if current_hash == generated_hash else "stale"
