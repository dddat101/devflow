"""Built-in pluggable adapters and adapter registry for devflow."""

from devflow.adapters.build_command import (
    CommandBuildAdapter,
    CommandBuildOptions,
    TriageReport,
    parse_triage_output,
)
from devflow.adapters.build_remote_ssh import (
    RemoteSshBuildAdapter,
    RemoteSshBuildOptions,
)
from devflow.adapters.registry import AdapterRegistry, create_default_registry
from devflow.adapters.source_git import (
    GitSourceAdapter,
    GitSourceOptions,
    GitSourceSnapshot,
)

__all__ = [
    "AdapterRegistry",
    "CommandBuildAdapter",
    "CommandBuildOptions",
    "GitSourceAdapter",
    "GitSourceOptions",
    "GitSourceSnapshot",
    "RemoteSshBuildAdapter",
    "RemoteSshBuildOptions",
    "TriageReport",
    "create_default_registry",
    "parse_triage_output",
]
