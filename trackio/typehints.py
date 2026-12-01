from typing import Any, NewType, TypedDict


class FileData(TypedDict):
    path: str
    meta: dict[str, str]
    orig_name: str


Sha256Digest = NewType("Sha256Digest", str)
ETag = NewType("ETag", str)
URIStr = NewType("URIStr", str)

MEDIA_UPLOAD_KIND = "media"
ARTIFACT_BLOB_UPLOAD_KIND = "artifact_blob"


class _ManifestEntryBase(TypedDict):
    path: str
    digest: Sha256Digest | ETag | URIStr
    size: int


class ManifestEntry(_ManifestEntryBase, total=False):
    ref: str


Manifest = list[ManifestEntry]


class LogEntry(TypedDict, total=False):
    project: str
    run: str
    run_id: str | None
    metrics: dict[str, Any]
    step: int | None
    config: dict[str, Any] | None
    log_id: str | None


class SystemLogEntry(TypedDict, total=False):
    project: str
    run: str
    run_id: str | None
    metrics: dict[str, Any]
    timestamp: str
    log_id: str | None


class AlertEntry(TypedDict, total=False):
    project: str
    run: str
    run_id: str | None
    title: str
    text: str | None
    level: str
    step: int | None
    timestamp: str
    alert_id: str | None


class _UploadEntryBase(TypedDict):
    project: str
    run: str | None
    step: int | None
    relative_path: str | None
    uploaded_file: FileData


class UploadEntry(_UploadEntryBase, total=False):
    run_id: str | None


class ArtifactBlobUploadEntry(TypedDict):
    project: str
    digest: Sha256Digest
    uploaded_file: FileData
