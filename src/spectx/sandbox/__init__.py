"""Copy-on-write shadow sandboxes and staged adapters for SpecTx."""

from spectx.sandbox.duckdb_shadow import DuckDBShadowSandbox
from spectx.sandbox.fs_shadow import FSDiff, FSShadowSandbox
from spectx.sandbox.http_shadow import (
    HttpShadowAdapter,
    HttpTransport,
    MockHttpTransport,
    StagedHttpRequest,
)
from spectx.sandbox.postgres_shadow import (
    PostgresCommandRunner,
    PostgresShadowSandbox,
    PsqlCommandRunner,
)

__all__ = [
    "DuckDBShadowSandbox",
    "FSDiff",
    "FSShadowSandbox",
    "HttpShadowAdapter",
    "HttpTransport",
    "MockHttpTransport",
    "PostgresCommandRunner",
    "PostgresShadowSandbox",
    "PsqlCommandRunner",
    "StagedHttpRequest",
]
