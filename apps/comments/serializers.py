from rest_framework import serializers

from apps.common.datetimes import api_datetime


class CommentCreateSerializer(serializers.Serializer):
    text = serializers.CharField()


class CommentUpdateSerializer(serializers.Serializer):
    text = serializers.CharField()


def serialize_comment(comment) -> dict:
    return {
        "id": str(comment.id),
        "authorId": str(comment.author_id),
        "authorName": comment.author.name,
        "text": comment.text,
        "isEdited": comment.is_edited,
        "createdAt": api_datetime(comment.created_at),
        "updatedAt": api_datetime(comment.updated_at),
    }
