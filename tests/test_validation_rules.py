"""The shared input rules the API and the operator console both call (issue #83, PR 1).

Each rule moved out of the API layer with no behaviour change; these tests pin the moved copy and
hold it to the API serializer's verdicts.
"""

import pytest

from octoreview.api.entities import SettingsSerializer
from octoreview.api.reviews import ReviewCreateSerializer
from octoreview.core.errors import InvalidNamespaceError
from octoreview.core.media_types import ALL_CONTENT_TYPES
from octoreview.core.namespaces import GLOBAL_SCOPE, scope_from_values
from octoreview.core.validators import avatar_url_error, scope_id_error
from octoreview.entities.policy import (
    MAX_STORAGE_BYTES,
    MIN_BYTE_LIMIT,
    allowed_content_types_error,
    normalized_content_types,
)

# --- namespaces --------------------------------------------------------------------------------


def test_both_values_absent_is_the_global_scope():
    assert scope_from_values(None, None) is GLOBAL_SCOPE


def test_a_namespace_pair_is_kept_untrimmed():
    scope = scope_from_values(" merchant", "m-1 ")
    assert (scope.namespace_type, scope.namespace_id) == (" merchant", "m-1 ")


@pytest.mark.parametrize(
    ("namespace_type", "namespace_id"),
    [
        ("merchant", None),
        (None, "m-1"),
        ("", ""),
        ("", None),
        (" ", "m-1"),
        ("merchant", "\t"),
        ("merchant", "x" * 101),
        ("x" * 101, "m-1"),
        ("global", "m-1"),
    ],
)
def test_refused_namespace_pairs(namespace_type, namespace_id):
    with pytest.raises(InvalidNamespaceError):
        scope_from_values(namespace_type, namespace_id)


def test_the_longest_namespace_parts_are_accepted():
    scope = scope_from_values("t" * 100, "i" * 100)
    assert len(scope.namespace_type) == len(scope.namespace_id) == 100


# --- tenant and application ids ----------------------------------------------------------------


@pytest.mark.parametrize("value", ["tenant-a", "A", "a.b_c-d", "a" * 100])
def test_scope_ids_accepted(value):
    assert scope_id_error(value) is None


@pytest.mark.parametrize("value", ["", "-a", ".a", "a b", "a/b", "a" * 101, None, 7])
def test_scope_ids_refused(value):
    assert scope_id_error(value)


# --- author metadata ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "metadata",
    [{}, {"display_name": "A"}, {"avatar_url": None}, {"avatar_url": "https://cdn.example/a.png"}],
)
def test_avatar_url_accepted(metadata):
    assert avatar_url_error(metadata) is None


@pytest.mark.parametrize(
    "avatar", ["http://cdn.example/a.png", "cdn.example/a.png", "", 5, ["https://x"]]
)
def test_avatar_url_refused(avatar):
    assert avatar_url_error({"avatar_url": avatar}) == "avatar_url must be an https URL."


@pytest.mark.parametrize(
    ("avatar", "valid"),
    [("https://cdn.example/a.png", True), ("http://cdn.example/a.png", False), (5, False)],
)
def test_review_serializer_uses_the_avatar_rule(avatar, valid):
    serializer = ReviewCreateSerializer(
        data={
            "application_id": "app-1",
            "entity_type": "product",
            "external_id": "sku-1",
            "author_id": "u-1",
            "rating": 5,
            "author_metadata": {"avatar_url": avatar},
        }
    )
    assert serializer.is_valid() is valid
    assert ("author_metadata" in serializer.errors) is not valid


# --- media policy ------------------------------------------------------------------------------


def settings_payload(**values):
    payload = dict.fromkeys(
        [
            "max_images",
            "max_videos",
            "max_image_bytes",
            "max_video_bytes",
            "allowed_content_types",
            "moderation_mode",
            "max_storage_bytes",
        ]
    )
    payload.update(values)
    return payload


@pytest.mark.parametrize(
    "types",
    [
        [],
        ["image/jpeg"],
        ["video/webm", "image/jpeg", "video/webm"],
        list(ALL_CONTENT_TYPES),
        ["text/plain"],
        ["image/png", "image/gif"],
    ],
)
def test_content_type_rule_matches_the_settings_serializer(types):
    serializer = SettingsSerializer(data=settings_payload(allowed_content_types=types))
    accepted = allowed_content_types_error(types) is None
    assert serializer.is_valid() is accepted
    if accepted:
        assert serializer.validated_data["allowed_content_types"] == normalized_content_types(types)


def test_content_types_are_normalised_once_each_in_table_order():
    assert normalized_content_types(["video/webm", "image/jpeg", "video/webm"]) == [
        "image/jpeg",
        "video/webm",
    ]


@pytest.mark.parametrize("field", ["max_image_bytes", "max_video_bytes"])
def test_byte_limit_minimum(field):
    assert MIN_BYTE_LIMIT == 1
    below = SettingsSerializer(data=settings_payload(**{field: MIN_BYTE_LIMIT - 1}))
    at = SettingsSerializer(data=settings_payload(**{field: MIN_BYTE_LIMIT}))
    assert not below.is_valid()
    assert field in below.errors
    assert at.is_valid(), at.errors


def test_storage_bytes_ceiling():
    assert MAX_STORAGE_BYTES == 2**53 - 1
    at = SettingsSerializer(data=settings_payload(max_storage_bytes=MAX_STORAGE_BYTES))
    above = SettingsSerializer(data=settings_payload(max_storage_bytes=MAX_STORAGE_BYTES + 1))
    assert at.is_valid(), at.errors
    assert not above.is_valid()
    assert "max_storage_bytes" in above.errors
