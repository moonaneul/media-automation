"""Bind local worship reviews to the exact bytes produced by the generator."""
import hashlib
import json
from pathlib import Path


class ArtifactChanged(ValueError):
    def __init__(self):
        super().__init__("제작 파일이 변경됐거나 검수 기록과 일치하지 않습니다. 다시 제작한 뒤 검수해 주세요.")


def check_digest(actual, expected):
    if expected is not None and actual != expected:
        raise ArtifactChanged()
    return actual


def file_digest(path, expected=None):
    with Path(path).open("rb") as source:
        return check_digest(hashlib.file_digest(source, "sha256").hexdigest(), expected)


def record_artifact(store, path, report, *, revision):
    """Keep a server-side copy independent of editable work data and report files."""
    digest = file_digest(path)
    report["artifact_sha256"] = digest
    metadata = path.with_suffix(".json")
    try:
        metadata.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        with store.connect() as db:
            # Only lock while publishing the finished artifact, never while rendering.
            db.execute("BEGIN IMMEDIATE")
            work = db.execute("SELECT revision FROM works WHERE date=? AND service=?",
                              (report["date"], report["service"])).fetchone()
            if (work[0] if work else 0) != revision:
                raise ValueError("제작 중 입력이 변경됐습니다. 최신 입력으로 다시 제작하세요.")
            if report["format"] == "pdf":
                settings = db.execute("SELECT revision FROM bulletin_settings WHERE id=1").fetchone()
                if (settings[0] if settings else 0) != report["settings_revision"]:
                    raise ValueError("제작 중 주보 기본 설정이 변경됐습니다. 최신 설정으로 다시 제작하세요.")
            db.execute("INSERT INTO generated_artifacts (file_id, format, sha256) VALUES (?, ?, ?)",
                       (path.stem, report["format"], digest))
    except Exception:
        metadata.unlink(missing_ok=True)
        raise


def expected_digest(store, path, report=None):
    """Old files without a recorded digest remain accessible, without a verification claim."""
    with store.connect() as db:
        row = db.execute("SELECT format, sha256 FROM generated_artifacts WHERE file_id=?",
                         (path.stem,)).fetchone()
    if row and path.suffix != "." + row[0]:
        raise ArtifactChanged()
    if report is None and not row:
        # An exported file and its report can predate this copy of the database.
        try:
            report = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (ValueError, OSError) as exc:
            raise ArtifactChanged() from exc
    if report is not None:
        if not isinstance(report, dict):
            raise ArtifactChanged()
        if row and report.get("artifact_sha256") != row[1]:
            raise ArtifactChanged()
        if "artifact_sha256" in report:
            digest = report["artifact_sha256"]
            if not isinstance(digest, str) or len(digest) != 64 or path.suffix != "." + str(report.get("format")):
                raise ArtifactChanged()
            return digest
    return row[1] if row else None
