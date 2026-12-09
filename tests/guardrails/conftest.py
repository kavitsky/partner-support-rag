# Same offline fixtures as the API tests (fake model, fakeredis, app client). Importing them here reuses, not copies.
from tests.api.conftest import *  # noqa: F401,F403
