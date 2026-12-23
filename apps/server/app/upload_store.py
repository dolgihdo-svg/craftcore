import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import UploadFile

from .models import AttachmentMetadata
from .path_safety import is_path_inside_directory


MAX_CODEX_IMAGE_BYTES = 10 * 1024 * 1024
SUPPORTED_CODEX_IMAGE_MIME_TYPES = {"image/png", "image/jpeg"}


class UploadStore:
    def __init__(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        self._root = Path(os.getenv("ADC_UPLOADS_DIR", repo_root / "storage" / "uploads")).resolve()
        self._files_dir = self._root / "files"
        self._metadata_path = self._root / "attachments.json"
        # Existing state may be mounted read-only during surface inspection.
        if not self._files_dir.is_dir():
            self._files_dir.mkdir(parents=True, exist_ok=True)

    async def save_files(self, files: list[UploadFile]) -> list[AttachmentMetadata]:
        attachments: list[AttachmentMetadata] = []
        for file in files:
            attachments.append(await self._save_file(file))

        if attachments:
            self._append_metadata(attachments)

        return attachments

    @property
    def files_dir(self) -> Path:
        return self._files_dir

    def get_attachments_by_ids(self, attachment_ids: list[str]) -> list[AttachmentMetadata]:
        if not attachment_ids:
            return []

        by_id = {attachment.id: attachment for attachment in self._read_metadata()}
        return [by_id[attachment_id] for attachment_id in attachment_ids if attachment_id in by_id]

    def validated_image_path(self, attachment: AttachmentMetadata) -> Path | None:
        if attachment.mime_type not in SUPPORTED_CODEX_IMAGE_MIME_TYPES:
            return None
        if attachment.size > MAX_CODEX_IMAGE_BYTES:
            return None

        try:
            image_path = Path(attachment.local_path).expanduser().resolve()
        except (OSError, RuntimeError):
            return None

        if not is_path_inside_directory(image_path, self._files_dir.resolve()):
            return None
        if not image_path.exists() or not image_path.is_file():
            return None

        try:
            actual_size = image_path.stat().st_size
        except OSError:
            return None

        if actual_size > MAX_CODEX_IMAGE_BYTES:
            return None

        try:
            header = image_path.read_bytes()[:16]
        except OSError:
            return None

        if not _magic_bytes_match(attachment.mime_type, header):
            return None

        return image_path

    async def _save_file(self, file: UploadFile) -> AttachmentMetadata:
        attachment_id = str(uuid.uuid4())
        original_filename = Path(file.filename or "attachment").name
        suffix = Path(original_filename).suffix
        stored_filename = f"{attachment_id}{suffix}"
        local_path = self._files_dir / stored_filename

        content = await file.read()
        local_path.write_bytes(content)

        return AttachmentMetadata(
            id=attachment_id,
            original_filename=original_filename,
            stored_filename=stored_filename,
            mime_type=file.content_type or "application/octet-stream",
            size=len(content),
            uploaded_at=datetime.now(UTC).isoformat(),
            local_path=str(local_path),
        )

    def _read_metadata(self) -> list[AttachmentMetadata]:
        if not self._metadata_path.exists():
            return []

        try:
            raw = json.loads(self._metadata_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []

        if not isinstance(raw, list):
            return []

        attachments: list[AttachmentMetadata] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                attachments.append(AttachmentMetadata.model_validate(item))
            except ValueError:
                continue

        return attachments

    def _append_metadata(self, attachments: list[AttachmentMetadata]) -> None:
        existing: list[dict[str, object]] = []
        if self._metadata_path.exists():
            try:
                raw = json.loads(self._metadata_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    existing = raw
            except json.JSONDecodeError:
                existing = []

        payload = [*existing, *[attachment.model_dump() for attachment in attachments]]
        self._metadata_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _magic_bytes_match(mime_type: str, header: bytes) -> bool:
    if mime_type == "image/png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/jpeg":
        return header.startswith(b"\xff\xd8\xff")
    return False
