from django.apps import AppConfig


class ServiceAuthConfig(AppConfig):
    name = "octoreview.service_auth"
    label = "service_auth"
    # The app crumb and the /admin/service_auth/ page read "Service clients", the models' own
    # word, instead of the label "Service_Auth".
    verbose_name = "Service clients"
