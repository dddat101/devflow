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
from devflow.adapters.deploy_command import (
    CommandDeployAdapter,
    CommandDeployOptions,
)
from devflow.adapters.deploy_netlab_dut import (
    NetlabDutDeployAdapter,
    NetlabDutDeployOptions,
)
from devflow.adapters.deploy_noop import (
    NoopDeployAdapter,
    NoopDeployOptions,
)
from devflow.adapters.registry import AdapterRegistry, create_default_registry
from devflow.adapters.report_standard import (
    StandardReportOptions,
    StandardReportRenderer,
)
from devflow.adapters.source_git import (
    GitSourceAdapter,
    GitSourceOptions,
    GitSourceSnapshot,
    find_destructive_git_reason,
)
from devflow.adapters.verify_command import (
    CommandVerifyAdapter,
    CommandVerifyOptions,
)
from devflow.adapters.verify_netlab import (
    NetlabArtifacts,
    NetlabVerifyAdapter,
    NetlabVerifyOptions,
    discover_netlab_artifacts,
)
from devflow.adapters.verify_pytest import (
    PytestVerifyAdapter,
    PytestVerifyOptions,
)

__all__ = [
    "AdapterRegistry",
    "CommandBuildAdapter",
    "CommandBuildOptions",
    "CommandDeployAdapter",
    "CommandDeployOptions",
    "CommandVerifyAdapter",
    "CommandVerifyOptions",
    "GitSourceAdapter",
    "GitSourceOptions",
    "GitSourceSnapshot",
    "NetlabArtifacts",
    "NetlabDutDeployAdapter",
    "NetlabDutDeployOptions",
    "NetlabVerifyAdapter",
    "NetlabVerifyOptions",
    "NoopDeployAdapter",
    "NoopDeployOptions",
    "PytestVerifyAdapter",
    "PytestVerifyOptions",
    "RemoteSshBuildAdapter",
    "RemoteSshBuildOptions",
    "StandardReportOptions",
    "StandardReportRenderer",
    "TriageReport",
    "create_default_registry",
    "discover_netlab_artifacts",
    "find_destructive_git_reason",
    "parse_triage_output",
]
