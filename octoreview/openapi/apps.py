from django.apps import AppConfig


class OpenapiConfig(AppConfig):
    name = "octoreview.openapi"
    label = "openapi"

    def ready(self) -> None:
        from octoreview.openapi import checks  # noqa: F401  (registers the system checks)
