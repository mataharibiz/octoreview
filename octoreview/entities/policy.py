"""Effective media policy for a review (docs/spec.md section 6.1).

Each field resolves on its own: entity override, then the application settings, then the server
default. Ceilings bound every value at write time, so a resolved value is always within them.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings

from octoreview.core.media_types import ALL_CONTENT_TYPES
from octoreview.entities.models import POLICY_FIELDS, ApplicationSettings, Entity

# 2^53 - 1: inside the bigint column, and exact in every SDK language (JS numbers are doubles).
MAX_STORAGE_BYTES = 2**53 - 1
# The lowest max_image_bytes / max_video_bytes. A byte limit of 0 would refuse every upload of
# that kind behind a size error; max_images / max_videos = 0 (their minimum) says it directly.
MIN_BYTE_LIMIT = 1


@dataclass(frozen=True)
class MediaPolicy:
    max_images: int
    max_videos: int
    max_image_bytes: int
    max_video_bytes: int
    allowed_content_types: tuple[str, ...]
    sources: dict[str, str]

    def limit_for(self, kind: str) -> int:
        return self.max_images if kind == "image" else self.max_videos

    def max_bytes_for(self, kind: str) -> int:
        return self.max_image_bytes if kind == "image" else self.max_video_bytes


def effective_policy(entity: Entity, app_settings: ApplicationSettings | None) -> MediaPolicy:
    values: dict[str, int] = {}
    sources: dict[str, str] = {}
    for field in POLICY_FIELDS:
        entity_value = getattr(entity, field)
        app_value = getattr(app_settings, field, None) if app_settings is not None else None
        if entity_value is not None:
            values[field], sources[field] = entity_value, "entity"
        elif app_value is not None:
            values[field], sources[field] = app_value, "application"
        else:
            values[field], sources[field] = settings.MEDIA_POLICY_DEFAULTS[field], "server"
    allowed = (
        tuple(app_settings.allowed_content_types)
        if app_settings is not None and app_settings.allowed_content_types is not None
        else ALL_CONTENT_TYPES
    )
    return MediaPolicy(**values, allowed_content_types=allowed, sources=sources)


def allowed_content_types_error(values) -> str | None:
    """An `allowed_content_types` list names at least one known type; null (all six) is not a
    list and never reaches this check."""

    if not isinstance(values, (list, tuple)) or not values:
        return "Name at least one content type, or null for all six."
    unknown = [value for value in values if value not in ALL_CONTENT_TYPES]
    if unknown:
        return f"Unknown content type: {unknown[0]!r}."
    return None


def normalized_content_types(values) -> list[str]:
    """Each type once, in `ALL_CONTENT_TYPES` order, so equal sets store and compare equal."""

    return sorted(set(values), key=ALL_CONTENT_TYPES.index)


def ceiling_errors(values: dict) -> dict[str, list[str]]:
    """Field errors for any policy value above its ceiling (400 validation_error)."""

    errors: dict[str, list[str]] = {}
    for field in POLICY_FIELDS:
        value = values.get(field)
        if value is None:
            continue
        ceiling = settings.MEDIA_POLICY_CEILINGS[field]
        if value > ceiling:
            errors[field] = [f"Ensure this value is at most {ceiling} (the server ceiling)."]
    return errors
