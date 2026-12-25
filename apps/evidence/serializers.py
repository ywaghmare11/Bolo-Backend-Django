from rest_framework import serializers

from apps.common.datetimes import api_datetime
from apps.common.enums import EvidenceType

# .xls (legacy binary Excel) accepted alongside .xlsx, per the 2026-08-03 upstream sync.
ALLOWED_CONTENT_TYPES = {
    "image/jpeg": EvidenceType.IMAGE,
    "image/png": EvidenceType.IMAGE,
    "image/heic": EvidenceType.IMAGE,
    "application/pdf": EvidenceType.PDF,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": EvidenceType.DOC,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": EvidenceType.DOC,
    "application/vnd.ms-excel": EvidenceType.DOC,
}

# No dedicated PRD limit for evidence attachments -- same placeholder-cap approach as
# ProfilePictureService.MAX_IMAGE_SIZE_BYTES, sized generously for the doc/pdf types
# this endpoint also accepts (larger than a typical photo).
MAX_EVIDENCE_SIZE_BYTES = 25 * 1024 * 1024


class EvidencePresignSerializer(serializers.Serializer):
    taskId = serializers.UUIDField(source="task_id")
    filename = serializers.CharField(max_length=255)
    contentType = serializers.ChoiceField(source="content_type", choices=list(ALLOWED_CONTENT_TYPES))
    fileSize = serializers.IntegerField(source="file_size", min_value=1, max_value=MAX_EVIDENCE_SIZE_BYTES)


class EvidenceConfirmSerializer(serializers.Serializer):
    evidenceId = serializers.UUIDField(source="evidence_id")
    caption = serializers.CharField(required=False, allow_blank=True, default="")


def serialize_evidence(evidence) -> dict:
    return {
        "id": str(evidence.id),
        "taskId": str(evidence.task_id),
        "uploaderId": str(evidence.uploader_id),
        "uploaderName": evidence.uploader.name,
        # App-relative path to the streaming endpoint, not a pre-signed S3 URL --
        # see docs/api/api-spec.md §5's 2026-08-03 note on why.
        "fileUrl": f"/tasks/{evidence.task_id}/evidence/{evidence.id}/file",
        "fileName": evidence.file_name,
        "fileSize": evidence.file_size,
        "fileType": evidence.file_type,
        "caption": evidence.caption,
        "createdAt": api_datetime(evidence.created_at),
    }
