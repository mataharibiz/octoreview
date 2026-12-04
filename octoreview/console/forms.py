"""Forms for the console's development controls (docs/operations.md "Admin console").

Every form runs the input rules the API serializers run, from their shared homes
(`core.validators`, `core.namespaces`, `entities.policy`), so the console accepts and refuses
what the API does (tests/test_validation_parity.py). Predictable mistakes are field errors with a
stable code that keep the typed values; the service still decides under its locks, and the save
trap (console.base.ServiceAdminMixin) catches what slips past.
"""

from __future__ import annotations

import uuid

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.forms.models import construct_instance
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from unfold.widgets import (
    UnfoldAdminBigIntegerFieldWidget,
    UnfoldAdminCheckboxSelectMultipleWidget,
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
    UnfoldBooleanSwitchWidget,
)

from octoreview.console.base import ENTITY_INACTIVE, REVIEW_EXISTS, entity_label
from octoreview.core.auth import SCOPES
from octoreview.core.errors import InvalidNamespaceError
from octoreview.core.media_types import ALL_CONTENT_TYPES
from octoreview.core.models import NAMESPACE_FIELD_MAX_LENGTH
from octoreview.core.namespaces import scope_from_values
from octoreview.core.validators import (
    avatar_url_error,
    entity_type_error,
    external_id_error,
    json_object_error,
    plain_text_error,
    scope_id_error,
)
from octoreview.entities.models import POLICY_FIELDS, ApplicationSettings, Entity, ModerationMode
from octoreview.entities.policy import (
    MAX_STORAGE_BYTES,
    MIN_BYTE_LIMIT,
    allowed_content_types_error,
    ceiling_errors,
    normalized_content_types,
)
from octoreview.lifecycle import transitions
from octoreview.reviews.models import Review, ReviewStatus
from octoreview.service_auth.models import ServiceClient, ServiceClientGrant

STALE_FORM = (
    "This {what} changed since you opened it; reload the page to see the current values. "
    "Nothing was saved."
)
NAMESPACE_RULE = (
    "Namespace type and id go together (both blank for global), each non-blank and at most "
    f"{NAMESPACE_FIELD_MAX_LENGTH} characters, and the type cannot be 'global'."
)


def change_link(message: str, obj) -> str:
    """`message`, then a link to `obj`'s change page; escaped by `format_html`."""

    opts = obj._meta
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[obj.pk])
    return format_html('{} <a href="{}" class="underline">Open it</a>.', message, url)


def field_error(message, code: str) -> ValidationError:
    return ValidationError(message, code=code)


def check(error: str | None, code: str = "invalid") -> None:
    if error:
        raise ValidationError(error, code=code)


class ConsoleModelForm(forms.ModelForm):
    """The base of every console form.

    A field declared here gets an Unfold widget explicitly: Unfold styles only the fields the
    admin generates from model fields, and Django's plain widgets render without a border.
    """

    @property
    def is_change(self) -> bool:
        # Not `instance.pk`: a UUID primary key has its default before the row exists.
        return not self.instance._state.adding

    def _post_clean(self):
        # The only `_post_clean` override in the console. Django's version builds the instance and
        # then runs `instance.full_clean()` and `validate_unique()`, which re-run
        # NamespaceScopedModel.clean() and the model constraints and would add a second,
        # differently worded error beside the form's own. The services never call full_clean()
        # on the API path either: this form's checks are the console's model-level validation,
        # and tests/test_validation_parity.py lists each constraint and validator they cover.
        try:
            self.instance = construct_instance(
                self, self.instance, self._meta.fields, self._meta.exclude
            )
        except ValidationError as exc:
            self._update_errors(exc)


class UntrimmedCharField(forms.CharField):
    """A text field kept as typed (the API's `trim_whitespace=False`); blank submits as None."""

    def __init__(self, **kwargs):
        kwargs.setdefault("strip", False)
        kwargs.setdefault("required", False)
        kwargs.setdefault("empty_value", None)
        kwargs.setdefault("widget", UnfoldAdminTextInputWidget)
        super().__init__(**kwargs)


class PlainTextField(UntrimmedCharField):
    """Review title and body: plain text, browser CRLF line breaks stored as LF.

    Browsers submit textarea line breaks as CRLF; API clients send LF. The value becomes LF before
    the length check, and `has_changed` compares both sides normalised, so saving an untouched
    form changes nothing even when the stored text holds a CRLF an API client sent.
    """

    def to_python(self, value):
        if isinstance(value, str):
            value = value.replace("\r\n", "\n")
        return super().to_python(value)

    def validate(self, value):
        super().validate(value)
        if value is not None:
            check(plain_text_error(value))

    def has_changed(self, initial, data):
        def normal(value):
            return (value or "").replace("\r\n", "\n")

        return normal(initial) != normal(self.to_python(data))


class JsonObjectField(forms.JSONField):
    """A JSON object of at most 16 KiB and 5 levels; blank submits as `{}`, the API's default."""

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("widget", UnfoldAdminTextareaWidget)
        super().__init__(**kwargs)

    def to_python(self, value):
        value = super().to_python(value)
        return {} if value is None else value

    def prepare_value(self, value):
        # An add form gives a declared field no model default, so the value is None, which
        # Django would render as the text "null"; blank says the same ("blank stores {}").
        return "" if value is None else super().prepare_value(value)

    def validate(self, value):
        super().validate(value)
        check(json_object_error(value))


class AuthorMetadataField(JsonObjectField):
    def validate(self, value):
        super().validate(value)
        check(avatar_url_error(value))


def count_field(name: str) -> forms.IntegerField:
    is_bytes = name.endswith("_bytes")
    return forms.IntegerField(
        required=False,
        min_value=MIN_BYTE_LIMIT if is_bytes else 0,
        max_value=settings.MEDIA_POLICY_CEILINGS[name],
        widget=UnfoldAdminBigIntegerFieldWidget if is_bytes else UnfoldAdminIntegerFieldWidget,
    )


def text_field(**kwargs) -> forms.CharField:
    return forms.CharField(widget=UnfoldAdminTextInputWidget, **kwargs)


def scope_id_field() -> forms.CharField:
    return text_field(strip=False, max_length=100)


class ScopeIdsMixin:
    """Tenant and application ids follow the auth layer's pattern, or the API could not reach
    the row (it refuses other ids before any service runs)."""

    def clean_tenant_id(self):
        value = self.cleaned_data["tenant_id"]
        check(scope_id_error(value))
        return value

    def clean_application_id(self):
        value = self.cleaned_data["application_id"]
        check(scope_id_error(value))
        return value


class StaleFormMixin:
    """A change form opened earlier never overwrites newer data.

    The stored row's `updated_at` rides in a hidden field. Every save of the row moves it,
    whichever fields the save changed (a review's `version` moves only with its content), so a save
    through the API or another tab between opening and saving makes this form stale. Read without
    a lock: the sub-second window before the service locks the row is accepted for a development
    control.
    """

    # The hidden form field carrying the marker the page showed (`updated_at` is not editable, so
    # Django refuses it as a form field name).
    marker_field = "opened_at"
    stale_what = "row"

    def stored_row(self):
        # A reload by primary key still names the tenant (AGENTS.md, Backend Conventions).
        return type(self.instance).objects.filter(
            pk=self.instance.pk, tenant_id=self.instance.tenant_id
        )

    def stored_marker(self) -> str | None:
        """The stored row's marker, or None once the row is gone."""
        value = self.stored_row().values_list("updated_at", flat=True).first()
        return None if value is None else str(value)

    def set_marker(self) -> None:
        if self.is_change and self.marker_field in self.fields:
            self.initial[self.marker_field] = self.stored_marker()

    def check_stale(self) -> None:
        if not self.is_change or self.marker_field not in self.fields:
            return
        submitted = self.cleaned_data.get(self.marker_field)
        current = self.stored_marker()
        if not submitted or current is None or submitted != current:
            raise ValidationError(STALE_FORM.format(what=self.stale_what), code="stale_form")


def stale_marker_field() -> forms.CharField:
    return forms.CharField(widget=forms.HiddenInput, required=False, strip=False)


# --- application settings -----------------------------------------------------------------------


def _types_text(types) -> str:
    return ", ".join(types)


class ApplicationSettingsForm(ScopeIdsMixin, StaleFormMixin, ConsoleModelForm):
    stale_what = "settings row"

    tenant_id = scope_id_field()
    application_id = scope_id_field()
    max_images = count_field("max_images")
    max_videos = count_field("max_videos")
    max_image_bytes = count_field("max_image_bytes")
    max_video_bytes = count_field("max_video_bytes")
    allowed_content_types = forms.MultipleChoiceField(
        choices=[(value, value) for value in ALL_CONTENT_TYPES],
        widget=UnfoldAdminCheckboxSelectMultipleWidget,
        required=False,
        help_text=(
            "No box checked: inherit the server default, all six "
            f"({_types_text(ALL_CONTENT_TYPES)})."
        ),
    )
    moderation_mode = forms.ChoiceField(
        choices=[("", "Inherit (server default: auto_publish)"), *ModerationMode.choices],
        required=False,
        widget=UnfoldAdminSelectWidget,
        help_text="Blank: the server default, auto_publish (reviews go public at once).",
    )
    max_storage_bytes = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=MAX_STORAGE_BYTES,
        widget=UnfoldAdminBigIntegerFieldWidget,
        help_text="Blank: no storage quota for the application.",
    )
    opened_at = stale_marker_field()

    class Meta:
        model = ApplicationSettings
        fields = (
            "tenant_id",
            "application_id",
            *POLICY_FIELDS,
            "allowed_content_types",
            "moderation_mode",
            "max_storage_bytes",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in POLICY_FIELDS:
            if name in self.fields:
                self.fields[
                    name
                ].help_text = f"Blank: the server default ({settings.MEDIA_POLICY_DEFAULTS[name]})."
        self.set_marker()

    def clean_allowed_content_types(self):
        values = self.cleaned_data["allowed_content_types"]
        if not values:
            return None  # inherit; the API's null (it refuses an empty list)
        check(allowed_content_types_error(values))
        return normalized_content_types(values)

    def clean_moderation_mode(self):
        return self.cleaned_data["moderation_mode"] or None

    def clean(self):
        cleaned = super().clean()
        for name, errors in ceiling_errors(cleaned).items():
            for message in errors:
                self.add_error(name, ValidationError(message, code="above_ceiling"))
        if self.is_change:
            self.check_stale()
        elif not self.errors:
            existing = ApplicationSettings.objects.filter(
                tenant_id=cleaned.get("tenant_id"), application_id=cleaned.get("application_id")
            ).first()
            if existing is not None:
                self.add_error(
                    "application_id",
                    field_error(
                        change_link(
                            "Settings for this tenant and application already exist; open them "
                            "from the Application settings list to change them.",
                            existing,
                        ),
                        "settings_exist",
                    ),
                )
        return cleaned


# --- entities -------------------------------------------------------------------------------------


class EntityForm(ScopeIdsMixin, StaleFormMixin, ConsoleModelForm):
    stale_what = "entity"

    tenant_id = scope_id_field()
    application_id = scope_id_field()
    namespace_type = UntrimmedCharField(
        max_length=NAMESPACE_FIELD_MAX_LENGTH, help_text="Blank with namespace id: global."
    )
    namespace_id = UntrimmedCharField(max_length=NAMESPACE_FIELD_MAX_LENGTH)
    # Trimmed, as DRF trims it before its pattern check.
    entity_type = text_field(max_length=100, help_text="For example product or merchant.")
    external_id = text_field(strip=False, max_length=255)
    metadata = JsonObjectField(help_text="A JSON object; blank stores {}.")
    max_images = count_field("max_images")
    max_videos = count_field("max_videos")
    max_image_bytes = count_field("max_image_bytes")
    max_video_bytes = count_field("max_video_bytes")
    opened_at = stale_marker_field()

    class Meta:
        model = Entity
        fields = (
            "tenant_id",
            "application_id",
            "namespace_type",
            "namespace_id",
            "entity_type",
            "external_id",
            "metadata",
            *POLICY_FIELDS,
            "is_active",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        app_settings = None
        if self.is_change:
            app_settings = ApplicationSettings.objects.filter(
                tenant_id=self.instance.tenant_id, application_id=self.instance.application_id
            ).first()
        self.set_marker()
        for name in POLICY_FIELDS:
            if name not in self.fields:
                continue
            default = settings.MEDIA_POLICY_DEFAULTS[name]
            if not self.is_change:
                text = f"Blank: the application's value, then the server default ({default})."
            elif getattr(app_settings, name, None) is not None:
                text = f"Blank: the application's value ({getattr(app_settings, name)})."
            else:
                text = f"Blank: the server default ({default}); the application sets none."
            self.fields[name].help_text = text

    def clean_entity_type(self):
        value = self.cleaned_data["entity_type"]
        check(entity_type_error(value))
        return value

    def clean_external_id(self):
        value = self.cleaned_data["external_id"]
        check(external_id_error(value))
        return value

    def clean(self):
        cleaned = super().clean()
        for name, errors in ceiling_errors(cleaned).items():
            for message in errors:
                self.add_error(name, ValidationError(message, code="above_ceiling"))
        if self.is_change:
            self.check_stale()
            return cleaned
        try:
            scope_from_values(cleaned.get("namespace_type"), cleaned.get("namespace_id"))
        except InvalidNamespaceError:
            self.add_error("namespace_type", field_error(NAMESPACE_RULE, "invalid_namespace"))
            return cleaned
        if self.errors:
            return cleaned
        existing = Entity.objects.filter(
            tenant_id=cleaned["tenant_id"],
            application_id=cleaned["application_id"],
            namespace_type=cleaned.get("namespace_type"),
            namespace_id=cleaned.get("namespace_id"),
            entity_type=cleaned["entity_type"],
            external_id=cleaned["external_id"],
        ).first()
        if existing is not None:
            self.add_error(
                "external_id",
                field_error(
                    change_link(
                        "An entity with this tenant, application, namespace, type and external "
                        "id already exists; open it from the Entities list.",
                        existing,
                    ),
                    "entity_exists",
                ),
            )
        return cleaned


class EntityChoiceField(forms.ModelChoiceField):
    """The review form's entity: the selected option keeps the scoped label on a re-shown form."""

    def label_from_instance(self, obj):
        return entity_label(obj)


# --- reviews --------------------------------------------------------------------------------------

EDITABLE_REVIEW_FIELDS = (
    "rating",
    "title",
    "body",
    "metadata",
    "author_metadata",
    "is_verified_purchase",
)


class ReviewForm(StaleFormMixin, ConsoleModelForm):
    stale_what = "review"

    author_id = text_field(strip=False, max_length=255)
    rating = forms.IntegerField(help_text="1 to 5.", widget=UnfoldAdminIntegerFieldWidget)
    # Two rows, so a line break in a title an API client sent survives a round trip.
    title = PlainTextField(max_length=200, widget=UnfoldAdminTextareaWidget(attrs={"rows": 2}))
    body = PlainTextField(max_length=10_000, widget=UnfoldAdminTextareaWidget)
    metadata = JsonObjectField(help_text="A JSON object; blank stores {}.")
    author_metadata = AuthorMetadataField(
        help_text='A JSON object, e.g. {"display_name": "Ana"}; avatar_url must be https.'
    )
    source_ref = UntrimmedCharField(
        max_length=255, help_text="An order or booking id; one active review per author and ref."
    )
    opened_at = stale_marker_field()

    class Meta:
        model = Review
        fields = (
            "entity",
            "author_id",
            "rating",
            "title",
            "body",
            "metadata",
            "author_metadata",
            "source_ref",
            "is_verified_purchase",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_marker()

    def stored_marker(self) -> str | None:
        # The pending revision is its own row, and the page shows it: one submitted after the page
        # opened would be replaced by this form's content edit, so it makes the form stale too.
        row = self.stored_row().values_list("updated_at", "pending_revision__id").first()
        return None if row is None else f"{row[0]} {row[1] or '-'}"

    def clean_rating(self):
        value = self.cleaned_data.get("rating")
        if value is None or not 1 <= value <= 5:
            raise ValidationError("Enter a rating from 1 to 5.", code="rating_range")
        return value

    def clean(self):
        cleaned = super().clean()
        if self.is_change:
            self._clean_change()
        else:
            self._clean_add(cleaned)
        return cleaned

    def _clean_change(self) -> None:
        current = (
            Review.objects.select_related("entity")
            .filter(pk=self.instance.pk, tenant_id=self.instance.tenant_id)
            .first()
        )
        if current is None:
            return
        # The page may have opened while the review was editable; a POST is checked against the
        # gate only, so a status change since then is this error, not a 403.
        if current.status not in transitions.EDITABLE_STATUSES:
            raise ValidationError(
                f"This review is {current.status} now; only pending and published reviews can "
                "be edited. Nothing was saved.",
                code="review_not_editable",
            )
        if not current.entity.is_active:
            raise ValidationError(ENTITY_INACTIVE, code="entity_inactive")
        self.check_stale()

    def _clean_add(self, cleaned) -> None:
        entity = cleaned.get("entity")
        if entity is None:
            return
        if not entity.is_active:
            self.add_error("entity", field_error(ENTITY_INACTIVE, "entity_inactive"))
            return
        if "author_id" not in cleaned:
            return
        existing = (
            Review.objects.filter(
                entity=entity,
                author_id=cleaned["author_id"],
                source_ref=cleaned.get("source_ref"),
            )
            .exclude(status=ReviewStatus.REMOVED)
            .first()
        )
        if existing is not None:
            self.add_error(
                "author_id", field_error(change_link(REVIEW_EXISTS, existing), "review_exists")
            )


# --- service keys ---------------------------------------------------------------------------------

# The key's client records the form token that minted it (ServiceClientForm).
FORM_TOKEN_KEY = "console_form_token"
ONE_GRANT = (
    "A console key carries one grant, as a manage.py create_service_token key does; a client "
    "that needs two grants gets two keys."
)


def client_minted_by(token: str) -> ServiceClient | None:
    """The client an add form's token already minted, if any."""

    return ServiceClient.objects.filter(**{f"metadata__{FORM_TOKEN_KEY}": token}).first()


def already_submitted(client: ServiceClient) -> str:
    return (
        f"This form was already submitted and created key {client.key_prefix} ({client.name}). "
        f"If you did not copy it, revoke {client.key_prefix} under Service clients and add a "
        "new key."
    )


class ServiceClientForm(ScopeIdsMixin, ConsoleModelForm):
    """A service key with one grant (`create_service_client_token`).

    The grant rules are `create_service_token`'s, and the grant's own `full_clean()` runs before
    the mint, so the service's grant ValidationError cannot follow a valid form
    (tests/test_validation_parity.py runs one case table through both). The id pattern and a past
    expiry are refused here only: the command still accepts them (TODOS ADM-13).

    A one-use token rides in a hidden field, issued when the form renders. The mint stores it on
    the new client in the same transaction, so the database records its use: a resubmitted form
    is refused and names the key it already made, while a mint rolled back (a failed key page)
    leaves the token unused.
    """

    tenant_id = scope_id_field()
    application_id = UntrimmedCharField(
        max_length=100, help_text="Blank: every application of the tenant."
    )
    namespace_type = UntrimmedCharField(
        max_length=NAMESPACE_FIELD_MAX_LENGTH,
        help_text=(
            "With namespace id: that one namespace (it needs an application). Both blank, and no "
            "wildcard: global rows only."
        ),
    )
    namespace_id = UntrimmedCharField(max_length=NAMESPACE_FIELD_MAX_LENGTH)
    namespace_wildcard = forms.BooleanField(
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        label="Namespace wildcard",
        help_text="Every namespace and the global rows; leave namespace type and id blank.",
    )
    scopes = forms.MultipleChoiceField(
        choices=[(scope, scope) for scope in sorted(SCOPES)],
        widget=UnfoldAdminCheckboxSelectMultipleWidget,
        help_text="At least one.",
    )
    form_token = forms.CharField(widget=forms.HiddenInput, required=False, strip=False)

    class Meta:
        model = ServiceClient
        fields = ("name", "expires_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["tenant_id"].help_text = ONE_GRANT
        if "expires_at" in self.fields:
            self.fields["expires_at"].help_text = "Blank: the key does not expire."
        if not self.is_bound:
            self.initial["form_token"] = str(uuid.uuid4())

    def clean_application_id(self):
        value = self.cleaned_data["application_id"]
        if value is not None:
            check(scope_id_error(value))
        return value

    def clean_expires_at(self):
        value = self.cleaned_data.get("expires_at")
        if value is not None and value <= timezone.now():
            raise ValidationError(
                "Enter a time in the future, or leave it blank for a key that does not expire.",
                code="expiry_in_past",
            )
        return value

    def grant(self) -> dict:
        """The one grant, as `create_service_client_token` takes it."""

        data = self.cleaned_data
        return {
            "tenant_id": data["tenant_id"],
            "application_id": data["application_id"],
            "namespace_type": data["namespace_type"],
            "namespace_id": data["namespace_id"],
            "namespace_wildcard": bool(data["namespace_wildcard"]),
            "scopes": list(data["scopes"]),
        }

    def clean(self):
        cleaned = super().clean()
        self._check_namespace(cleaned)
        if not self.errors:
            self._check_grant()
        # Last, and only for an otherwise valid form: a form re-shown for another error keeps
        # its unused token.
        if not self.errors:
            self._check_token(cleaned.get("form_token"))
        return cleaned

    def _check_namespace(self, cleaned) -> None:
        # create_service_token's checks, in its order, each on the field to change.
        namespace_type = cleaned.get("namespace_type")
        namespace_id = cleaned.get("namespace_id")
        has_namespace = namespace_type is not None or namespace_id is not None
        if cleaned.get("namespace_wildcard") and has_namespace:
            self.add_error(
                "namespace_wildcard",
                field_error(
                    "A wildcard already covers every namespace; leave namespace type and id "
                    "blank, or turn the wildcard off.",
                    "invalid_namespace",
                ),
            )
        elif (namespace_type is None) != (namespace_id is None):
            self.add_error(
                "namespace_id" if namespace_id is None else "namespace_type",
                field_error(
                    "Namespace type and id go together; fill in both, or leave both blank.",
                    "invalid_namespace",
                ),
            )
        elif namespace_type is not None and cleaned.get("application_id") is None:
            self.add_error(
                "application_id",
                field_error(
                    "A namespace grant needs an application; fill in application id.",
                    "invalid_namespace",
                ),
            )

    def _check_grant(self) -> None:
        # The grant as the service will write it, its client excluded (it does not exist yet):
        # NamespaceScopedModel.clean(), the field limits and the check constraints.
        grant = ServiceClientGrant(**self.grant())
        try:
            grant.full_clean(exclude={"service_client"})
        except ValidationError as exc:
            for name, errors in exc.update_error_dict({}).items():
                self.add_error(name if name in self.fields else None, errors)

    def _check_token(self, token) -> None:
        try:
            uuid.UUID(token or "")
        except ValueError:
            self.add_error(
                None,
                field_error(
                    "This form has no submission token; open Add service client again.",
                    "form_token_missing",
                ),
            )
            return
        used = client_minted_by(token)
        if used is not None:
            self.add_error(
                None,
                field_error(
                    change_link(format_html("{}", already_submitted(used)), used),
                    "form_already_submitted",
                ),
            )
