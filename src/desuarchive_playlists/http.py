"""Public authenticated loopback HTTP companion seam.

The implementation lives in :mod:`http_server` for compatibility with the
earlier slice; this module is the stable public import used by the companion
CLI and downstream callers.
"""

from .http_server import (
    INTAKE_PATH,
    MANIFEST_PATH,
    MANIFESTS_PATH,
    CompanionHTTPServer,
    CompanionRequestHandler,
)

__all__ = [
    "CompanionHTTPServer",
    "CompanionRequestHandler",
    "MANIFESTS_PATH",
    "MANIFEST_PATH",
    "INTAKE_PATH",
]
