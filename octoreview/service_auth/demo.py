"""The demo tenant, application and key name (docs/spec.md section 14).

`manage.py seed` mints the demo key for them, and the console's add forms start with them while
the development controls are on (a `?tenant_id=` / `?application_id=` value wins).
"""

from __future__ import annotations

DEMO_TENANT = "demo"
DEMO_APPLICATION = "storefront"
DEMO_CLIENT_NAME = "octoreview-demo"
