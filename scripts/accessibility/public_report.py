"""Project verified Docusaurus evidence into a sanitized public accessibility report."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.accessibility import evidence_gate
from scripts.accessibility.package_integrity import (
    inventory,
    parse_time,
    read_json,
    validate_sha,
    write_json,
)
from scripts.accessibility.package_integrity import (
    require as _require,
)

_SCHEMA_VERSION = "1.0.0"
_REPORT_FILENAME = "accessibility-report.json"
_PUBLIC_LIMITATIONS = [
    "Automated checks do not decide every accessibility success criterion.",
    "Qualified human evidence is limited to the reviewed journey and method scope.",
    "Provider-hosted behavior is outside the retained local documentation build.",
]
_STATUSES = ("PASS", "FAIL", "CANT_TELL", "NOT_ASSESSED", "INAPPLICABLE")
_VALIDATION_FIELDS = {
    "schemaVersion",
    "sourceRevision",
    "buildDigest",
    "bundleDigest",
    "priorBundleDigest",
    "reviewRegistryDigest",
    "reviewerRevision",
    "collectionRunId",
    "collectionArtifactId",
    "promotionRunId",
    "hveRevision",
    "hveTree",
    "releaseEvidence",
    "attestation",
    "evaluatedAt",
}


def _status_counts(bundle: dict[str, Any]) -> dict[str, int]:
    results = bundle.get("evidenceResults")
    _require(isinstance(results, list) and bool(results), "Release evidence results are unavailable")
    counts = {status: 0 for status in _STATUSES}
    current_cells: set[str] = set()
    for result in results:
        _require(isinstance(result, dict), "Release evidence result must be an object")
        if result.get("current") is False:
            continue
        _require(
            not result.get("quarantined") and not result.get("conflict"),
            "Release evidence contains quarantined or unresolved-conflict data",
        )
        status = result.get("status")
        _require(status in counts, "Release evidence status is invalid")
        cell_id = result.get("cellId")
        _require(isinstance(cell_id, str) and bool(cell_id), "Release evidence cell identity is invalid")
        _require(cell_id not in current_cells, "Release evidence has ambiguous current cells")
        current_cells.add(cell_id)
        counts[status] += 1
    _require(bool(current_cells), "Release evidence has no current cells")
    _require(
        counts["FAIL"] == counts["CANT_TELL"] == counts["NOT_ASSESSED"] == 0,
        "Release evidence does not support a passing public report",
    )
    return counts


def project_public_report(
    *,
    validation: dict[str, Any],
    bundle: dict[str, Any],
    scope: dict[str, Any],
    validation_manifest: bytes,
    valid_until: str,
    release_verdict: str,
    now: datetime,
) -> dict[str, Any]:
    """Create the exact privacy-minimized public report from verified release inputs."""
    _require(set(validation) == _VALIDATION_FIELDS, "Promotion validation fields are invalid")
    _require(validation["schemaVersion"] == "1.0.0", "Unsupported promotion validation schema")
    _require(validation["releaseEvidence"] == "complete", "Release evidence is incomplete")
    _require(validation["attestation"] is False, "A public report must not claim attestation")
    _require(release_verdict == "PASS", "A public report requires a passing release verdict")
    source_revision = validate_sha(validation["sourceRevision"], length=40)
    build_digest = validate_sha(validation["buildDigest"], length=64)
    bundle_digest = validate_sha(validation["bundleDigest"], length=64)
    review_registry_digest = validate_sha(validation["reviewRegistryDigest"], length=64)
    _require(
        bundle.get("bundleDigest") == bundle_digest
        and (bundle.get("runManifest") or {}).get("sourceRevision") == source_revision
        and (bundle.get("runManifest") or {}).get("buildDigest") == build_digest,
        "Public report identity differs from the promoted release",
    )
    _require(
        (bundle.get("scopeCompleteness") or {}).get("releaseEvidence") == "complete",
        "Promoted evidence bundle is incomplete",
    )
    evaluated_at = parse_time(validation["evaluatedAt"], label="Report")
    deadline = parse_time(valid_until, label="Report")
    current = now.astimezone(UTC)
    _require(
        evaluated_at <= current < deadline and deadline > evaluated_at,
        "Public report is expired, future-dated, or invalid",
    )
    _require(
        scope.get("schemaVersion") == "1.0.0" and scope.get("cadenceClass") == "release",
        "Public report requires release scope",
    )
    selectors = scope.get("selectors")
    journey_ids = (selectors or {}).get("journeyIds") if isinstance(selectors, dict) else None
    _require(
        isinstance(journey_ids, list)
        and bool(journey_ids)
        and journey_ids == sorted(set(journey_ids))
        and all(isinstance(item, str) and re.fullmatch(r"DCS[0-9]{2}", item) for item in journey_ids),
        "Public report journey scope is invalid",
    )
    return {
        "schemaVersion": _SCHEMA_VERSION,
        "attestation": False,
        "sourceRevision": source_revision,
        "buildDigest": build_digest,
        "evaluatedAt": evaluated_at.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "validUntil": deadline.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "scope": {
            "cadence": "release",
            "journeyIds": journey_ids,
            "limitations": _PUBLIC_LIMITATIONS,
        },
        "status": {
            "verdict": "PASS",
            "counts": _status_counts(bundle),
        },
        "evidence": {
            "bundleDigest": bundle_digest,
            "validationManifestDigest": hashlib.sha256(validation_manifest).hexdigest(),
            "reviewRegistryDigest": review_registry_digest,
        },
    }


def validate_public_report(
    report: dict[str, Any],
    *,
    validation: dict[str, Any],
    bundle: dict[str, Any],
    scope: dict[str, Any],
    validation_manifest: bytes,
    valid_until: str,
    release_verdict: str,
    now: datetime,
) -> None:
    """Fail unless a retained report equals the approved public projection."""
    expected = project_public_report(
        validation=validation,
        bundle=bundle,
        scope=scope,
        validation_manifest=validation_manifest,
        valid_until=valid_until,
        release_verdict=release_verdict,
        now=now,
    )
    _require(report == expected, "Public report differs from the verified release projection")


def _prefixed_digest(root: Path, excluded: set[str] | None = None) -> str:
    digest = hashlib.sha256()
    prefix = Path("docs/docusaurus/build")
    excluded = excluded or set()
    for path in sorted(root.rglob("*")):
        _require(not path.is_symlink() and not path.is_junction(), "Build symlinks and junctions are forbidden")
        if path.is_dir():
            continue
        _require(path.is_file(), "Build entries must be ordinary files")
        relative = path.relative_to(root).as_posix()
        if relative in excluded:
            continue
        digest.update((prefix / relative).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _build_digest(root: Path) -> str:
    return _prefixed_digest(root)


def stage_publication(package: Path, output: Path, manifest_path: Path, *, now: datetime) -> dict[str, Any]:
    """Copy exact reviewed build bytes beside one validated report payload."""
    root = package.resolve()
    publication = output.resolve()
    manifest_file = manifest_path.resolve()
    _require(root.is_dir(), "Promoted package is unavailable")
    _require(not publication.exists(), "Publication output must be fresh")
    _require(not manifest_file.exists(), "Publication manifest must be fresh")
    _require(
        not publication.is_relative_to(root) and not manifest_file.is_relative_to(root),
        "Publication outputs must remain outside the promoted package",
    )
    _require(not manifest_file.is_relative_to(publication), "Publication manifest must remain outside site bytes")

    validation_path = root / "promotion" / "validation-manifest.json"
    bundle_path = root / "promotion" / "evidence-bundle.json"
    scope_path = root / "collection" / "artifacts/accessibility/docusaurus/inputs/evidence-scope.json"
    report_path = root / "promotion" / _REPORT_FILENAME
    validation = read_json(validation_path)
    bundle = read_json(bundle_path)
    scope = read_json(scope_path)
    report = read_json(report_path)
    valid_until = report.get("validUntil")
    validation_manifest = validation_path.read_bytes()
    validate_public_report(
        report,
        validation=validation,
        bundle=bundle,
        scope=scope,
        validation_manifest=validation_manifest,
        valid_until=valid_until,
        release_verdict="PASS",
        now=now,
    )

    build = root / "collection" / "docs" / "docusaurus" / "build"
    build_digest = _build_digest(build)
    _require(build_digest == validation["buildDigest"] == report["buildDigest"], "Retained build digest drifted")
    _require(
        not (build / _REPORT_FILENAME).exists(),
        "Retained build already contains a report payload; publication would overwrite reviewed bytes",
    )

    shutil.copytree(build, publication)
    shutil.copy2(report_path, publication / _REPORT_FILENAME)
    _require(
        evidence_gate._digest_paths(
            [path for path in build.rglob("*") if path.is_file()], root / "collection"
        )
        == build_digest,
        "Copied publication changed the retained build",
    )
    copied_digest = _prefixed_digest(publication, {_REPORT_FILENAME})
    _require(copied_digest == build_digest, "Publication build bytes differ from the retained build")
    payload_digest = hashlib.sha256((publication / _REPORT_FILENAME).read_bytes()).hexdigest()
    manifest = {
        "schemaVersion": _SCHEMA_VERSION,
        "sourceRevision": validation["sourceRevision"],
        "originalBuildDigest": build_digest,
        "publicationBuildDigest": build_digest,
        "reportPayloadDigest": payload_digest,
        "reportSchemaVersion": report["schemaVersion"],
        "bundleDigest": report["evidence"]["bundleDigest"],
        "validationManifestDigest": report["evidence"]["validationManifestDigest"],
        "files": inventory(publication, label="Publication"),
    }
    write_json(manifest_file, manifest)
    return manifest


def main(argv: list[str] | None = None) -> int:
    """Run the bounded public-report publication operation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["stage-publication"])
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.operation == "stage-publication":
            stage_publication(args.package, args.output, args.manifest, now=datetime.now(UTC))
            return 0
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        parser.error(str(error))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
