# tests/conftest.py
#
# Explicit test-only Firebase mock.
#
# app/core/firebase.py runs module-level initialization that calls
# credentials.Certificate(settings.FIREBASE_CREDENTIALS) and
# firebase_admin.initialize_app(cred).  Without a real credentials file
# this crashes at import time.  Production keeps the crash-on-missing
# behaviour; tests opt in here by mocking both calls before any app
# module imports firebase.py.

from unittest.mock import MagicMock, patch

_firebase_init_patch = patch("firebase_admin.initialize_app", return_value=None)
_credentials_cert_patch = patch(
    "firebase_admin.credentials.Certificate", return_value=MagicMock()
)

_firebase_init_patch.start()
_credentials_cert_patch.start()
