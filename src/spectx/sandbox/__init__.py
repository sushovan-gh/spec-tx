"""Copy-on-write shadow sandboxes and staged adapters for SpecTx."""

from spectx.sandbox.duckdb_shadow import DuckDBShadowSandbox
from spectx.sandbox.fs_shadow import FSDiff, FSShadowSandbox
from spectx.sandbox.http_shadow import (
    HttpShadowAdapter,
    HttpTransport,
    MockHttpTransport,
    StagedHttpRequest,
)

__all__ = [
    "DuckDBShadowSandbox",
    "FSDiff",
    "FSShadowSandbox",
    "HttpShadowAdapter",
    "HttpTransport",
    "MockHttpTransport",
    "StagedHttpRequest",
]
