# Hexagonal (Ports-and-Adapters) Architecture: Study Guide via `devflow`

This document consolidates the core theory, architectural decisions, concrete code patterns, and comparative analysis of **Hexagonal (Ports-and-Adapters) Architecture** using the `devflow` Python codebase as a real-world reference implementation.

---

## 1. Core Philosophy & The Dependency Rule

Proposed by Alistair Cockburn (2005), **Hexagonal Architecture** isolates core business logic from external technical details (CLI, Web UI, filesystems, databases, subprocesses, SSH, hardware labs, and test runners) so the core can be driven and tested independently of any delivery mechanism or infrastructure.

- **Inside (The Hexagon / Core):** Pure business models, rules, state transitions, and use-case orchestration. It never knows *who* invokes it or *how* I/O is executed.
- **Outside (External World):** Terminal, OS processes, filesystem, network protocols, third-party tools, and automated test harnesses.
- **Why "Hexagonal"?** The hexagon is a visual metaphor showing multiple symmetric sides where **Ports** (contracts) can be defined and multiple **Adapters** (implementations) can be plugged in or swapped without changing the core.

> [!IMPORTANT]
> **Inward Dependency Rule (Dependency Inversion Principle):**
> All source code imports must point strictly **from outside to inside**. Inner layers define abstract **Ports**; outer **Adapters** depend on and implement those Ports.

### Architecture Overview in `devflow`

```mermaid
flowchart LR
    subgraph Driving["Driving Side (Primary Adapters)"]
        CLI["CLI (cli/main.py)"]
        Tests["Unit Tests (tests/unit/)"]
    end

    subgraph Core["The Hexagon (Core)"]
        App["Application Services (WorkflowService, ExecutionService, ReportService)"]
        Domain["Domain (WorkItemState, StagePolicy, Exceptions)"]
        Ports["Driven Ports (StateStore, CommandRunner, ConsolePresenter, Stage Adapters)"]
        App --> Domain
        App --> Ports
    end

    subgraph Driven["Driven Side (Secondary Adapters)"]
        Store["FileStateStore (infra/store.py)"]
        Runners["Local / Ssh / Sudo / DryRun / FakeCommandRunner (infra/runner.py)"]
        Pres["Terminal / Rich / JsonPresenter (presentation/)"]
        StageAdapters["Git / Command / RemoteSsh / Netlab / Pytest Adapters (adapters/)"]
    end

    CLI --> App
    Tests --> App
    Store -.->|implements| Ports
    Runners -.->|implements| Ports
    Pres -.->|implements| Ports
    StageAdapters -.->|implements| Ports
```

---

## 2. Layer Responsibilities Mapped to `devflow`

Reference: [architecture.md](architecture.md#L1-L50)

| Layer / Concept | Role | `devflow` Location & Key Symbols |
| :--- | :--- | :--- |
| **Domain (Core)** | Pure business models, invariants, state machine, typed errors; zero I/O | [models.py](../src/devflow/domain/models.py#L17-L120) (`WorkItemState`, `Stage`, `StageStatus`, `BuildResult`, `DeployResult`, `VerifyResult`), [stages.py](../src/devflow/domain/stages.py#L58-L120) (`StagePolicy`), [exceptions.py](../src/devflow/domain/exceptions.py#L9-L72) (`DevflowError`, `ExitCode`) |
| **Application (Core)** | Use-case orchestration combining Domain rules and Driven Ports | [workflow_service.py](../src/devflow/application/workflow_service.py#L28-L96) (`WorkflowService`), [execution_service.py](../src/devflow/application/execution_service.py#L179-L260) (`ExecutionService`), [report_service.py](../src/devflow/application/report_service.py#L1-L32) (`ReportService`) |
| **Driving Ports** | Entrypoint APIs invoked by callers to drive the application | Public methods on `WorkflowService`, `ExecutionService`, and `ReportService` |
| **Driven Ports** | Contracts (`typing.Protocol`, `@runtime_checkable`) required by Core from external services | [store.py](../src/devflow/ports/store.py#L12-L71) (`StateStore`), [runner.py](../src/devflow/ports/runner.py#L22-L41) (`CommandRunner`), [presenter.py](../src/devflow/ports/presenter.py#L10-L49) (`ConsolePresenter`), [adapters.py](../src/devflow/ports/adapters.py#L19-L121) (`SourceAdapter`, `BuildAdapter`, `DeployAdapter`, `VerifyAdapter`, `ReportRenderer`) |
| **Driving Adapters** | Translate external input (CLI flags, tests) into Application calls | [main.py](../src/devflow/cli/main.py#L1-L48) (`argparse` entrypoint), [test_application_services.py](../tests/unit/test_application_services.py#L1360-L1402) |
| **Driven Adapters** | Concrete implementations bridging Driven Ports to OS/tools/UI | [store.py](../src/devflow/infra/store.py#L59-L70) (`FileStateStore`), [runner.py](../src/devflow/infra/runner.py#L57-L114), [factory.py](../src/devflow/presentation/factory.py#L20-L56), [deploy_netlab_dut.py](../src/devflow/adapters/deploy_netlab_dut.py#L203-L431) |
| **Composition Root** | Single outer wiring point that instantiates concrete adapters and injects them into services | [main.py](../src/devflow/cli/main.py#L1015-L1075) |

---

## 3. End-to-End Flow Example: `devflow deploy --dry-run --json`

```mermaid
sequenceDiagram
    participant User as User / AI Agent
    participant CLI as CLI & Composition Root (cli/main.py)
    participant Exec as ExecutionService (application/)
    participant Adapter as NetlabDutDeployAdapter (adapters/)
    participant Runner as DryRunRunner -> LocalRunner (infra/)
    participant Pres as JsonPresenter (presentation/)

    User->>CLI: devflow deploy --dry-run --json
    CLI->>CLI: Wire FileStateStore, DryRunRunner, JsonPresenter, AdapterRegistry
    CLI->>Exec: deploy(dry_run=True, ...)
    Exec->>Adapter: deploy(project_root, options, target, dry_run=True)
    Adapter->>Runner: run(["netlab", ..., "dut", "upgrade", ..., "--dry-run", "--json"])
    Runner-->>Adapter: CommandResult(returncode=0, stdout="")
    Adapter-->>Exec: DeployResult(succeeded=True, summary="Dry-run ...")
    Exec-->>CLI: DeployOutcome(result=DeployResult, dry_run=True)
    CLI->>Pres: render_result("deploy", ok=True, exit_code=0, data=...)
    Pres-->>User: Single JSON object (schema_version: 1) on stdout
```

---

## 4. Deep-Dive Code Patterns in `devflow`

### Pattern 1: Minimal Ports + Selective Optional Kwargs (ISP)

- **Design Problem:** The [DeployAdapter](../src/devflow/ports/adapters.py#L64-L83) Port should stay minimal (`project_root, options, *, target, dry_run`), yet [NetlabDutDeployAdapter.deploy](../src/devflow/adapters/deploy_netlab_dut.py#L296-L310) accepts specialized flags (`netns`, `host_net`, `http_port`, `reboot`, `allow_same_bank`). Adding all of these to the Port would pollute simple adapters like `NoopDeployAdapter`.
- **Solution:** [ExecutionService.deploy](../src/devflow/application/execution_service.py#L533-L540) dispatches via [invoke_with_supported_kwargs](../src/devflow/application/_common.py#L117-L134), which inspects the callee signature and forwards only accepted optional keyword arguments:

```python
def invoke_with_supported_kwargs(
    fn: Callable[..., Any],
    *positional: Any,
    optional_kwargs: Mapping[str, Any] | None = None,
    **required_kwargs: Any,
) -> Any:
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    call_kwargs = dict(required_kwargs)
    if optional_kwargs:
        for key, value in optional_kwargs.items():
            if accepts_var_kw or key in params:
                call_kwargs[key] = value
    return fn(*positional, **call_kwargs)
```

### Pattern 2: Anti-Corruption Layer (ACL) in `NetlabDutDeployAdapter`

Located in [deploy_netlab_dut.py](../src/devflow/adapters/deploy_netlab_dut.py#L114-L186) and lines [353-430](../src/devflow/adapters/deploy_netlab_dut.py#L353-L430), the adapter translates bidirectionally so external tool contracts never leak into Core:

1. **Outbound Translation:** Converts `NetlabDutDeployOptions` into CLI `argv` (`netlab --profile ... dut upgrade <image> --netns ... --json`).
2. **Inbound Contract & Error Translation:** Enforces `schema_version == 1` and maps external JSON error kinds to Domain exceptions -- even when the subprocess returns a non-zero exit code (`CommandError`):

```python
def _raise_mapped_netlab_error(payload: Mapping[str, Any]) -> None:
    err = payload.get("error")
    if not isinstance(err, Mapping):
        raise ExecutionError("Malformed netlab error JSON payload: missing 'error' object.")
    kind = str(err.get("kind", "execution")).strip().lower()
    message = str(err.get("message", "")).strip() or f"netlab dut failed ({kind})"

    if kind == "connectivity":
        raise ConnectivityError(message)  # ExitCode.CONNECTIVITY_ERROR (4)
    if kind == "privilege":
        raise PrivilegeError(message)     # ExitCode.CONFIG_OR_PRIVILEGE_ERROR (2)
    if kind == "config":
        raise ConfigError(message)        # ExitCode.CONFIG_OR_PRIVILEGE_ERROR (2)
    raise ExecutionError(message)         # ExitCode.EXECUTION_ERROR (1)
```

3. **Inbound Model Translation:** Collapses hardware-specific JSON fields (`pre_boot`, `post_boot`, `bank_switched`, `reboot_recovery_s`) into the immutable Domain model `DeployResult`.

### Pattern 3: Adapter-Owned Strict Option Validation

Each stage adapter validates its own `options` mapping via `validate_options(raw_options)` (part of the Port contract in [ports/adapters.py](../src/devflow/ports/adapters.py#L70-L72)). In [deploy_netlab_dut.py](../src/devflow/adapters/deploy_netlab_dut.py#L229-L285), `reject_unknown_keys`, `require_port`, and `require_choice` produce a frozen `NetlabDutDeployOptions` dataclass and fail fast with `ConfigError` on typos -- keeping the central config loader completely decoupled from adapter-specific schemas.

### Pattern 4: Decorator Composition on the `CommandRunner` Port

Because `LocalRunner`, `SshRunner`, `SudoRunner`, `DryRunRunner`, and `FakeCommandRunner` all satisfy the minimal 2-method [CommandRunner](../src/devflow/ports/runner.py#L22-L41) Protocol, runners can be stacked cleanly:

- Real `--netns` execution: `NetlabDutDeployAdapter -> SudoRunner -> LocalRunner`
- Dry-run execution: `NetlabDutDeployAdapter -> DryRunRunner -> LocalRunner`
- Unit test execution: `NetlabDutDeployAdapter -> SudoRunner -> FakeCommandRunner`

Key implementation details in [SudoRunner](../src/devflow/infra/runner.py#L389-L475):
- **Injectable OS query (`euid_fn`):** Accepts `euid_fn: Callable[[], int] = os.geteuid` so tests can simulate non-root (`lambda: 1000`) or root (`lambda: 0`) without global monkeypatching.
- **Idempotent wrapping:** Skips prepending `sudo -n` if `cmd_argv[0] == "sudo"`.
- **Boundary error translation:** Catches `CommandError` from `self.inner.run(...)`, detects non-interactive sudo failures via `_is_sudo_privilege_failure(...)`, and raises a Domain `PrivilegeError` with actionable `NOPASSWD` guidance.
- **Selective elevation:** [deploy_netlab_dut.py](../src/devflow/adapters/deploy_netlab_dut.py#L345-L351) wraps with `SudoRunner` only when `requires_root=bool(effective_netns) and not is_dry`.

### Pattern 5: Null Object Pattern & Uniform Error Evidence Recording

- **Null Object for Optional Ports:** [NullPresenter](../src/devflow/application/_common.py#L20-L57) satisfies `ConsolePresenter` with no-op methods, returned by `ensure_presenter(None)` so Application services never scatter `if self._presenter is not None:` checks.
- **Uniform Failure Evidence:** [ExecutionService.deploy](../src/devflow/application/execution_service.py#L541-L554) catches `DevflowError` (excluding `ConfigError`), persists a failing `DeployResult` via `StateStore`, and updates the Domain state machine via `StagePolicy.record_execution_evidence(..., passed=False, invalidate_downstream=True)` ([lines 1068-1103](../src/devflow/application/execution_service.py#L1068-L1103)).

### Pattern 6: Zero-Mock Unit Testing & Architectural Fitness Tests

1. **In-Memory Driven Adapter Testing ([test_adapters_deploy_verify.py](../tests/unit/test_adapters_deploy_verify.py#L195-L250)):**
   Injects [FakeCommandRunner](../src/devflow/infra/runner.py#L537-L635) and `euid_fn=lambda: 1000` into `NetlabDutDeployAdapter`:

   ```python
   adapter = NetlabDutDeployAdapter(
       options,
       runner=fake_runner,
       project_root=tmp_path,
       euid_fn=lambda: 1000,
   )
   assert isinstance(adapter, DeployAdapter)  # @runtime_checkable Protocol check

   res = adapter.deploy(tmp_path, options, target="dist/firmware_update.img")
   assert res.succeeded is True
   assert fake_runner.calls[0].argv[:3] == ("sudo", "-n", explicit_netlab_bin)
   ```

   This exercises the real option validator, `SudoRunner`, CLI argv builder, JSON parser, and Domain model mapping in milliseconds with zero root privileges or hardware.

2. **Automated Boundary Enforcement via AST ([test_application_services.py](../tests/unit/test_application_services.py#L1289-L1325)):**
   `test_application_layering_and_ascii_purity()` parses every file under `src/devflow/application/*.py` using Python `ast` and asserts:
   - No `import argparse` or direct `print()` calls.
   - Internal `devflow.*` imports are restricted strictly to `devflow.domain`, `devflow.ports`, `devflow.config`, `devflow.adapters.registry`, and `devflow.application`.
   - 100% ASCII source purity.

### Pattern 7: Open/Closed Extensibility via Plugin Entry Points

[AdapterRegistry](../src/devflow/adapters/registry.py#L211-L348) resolves built-in adapters first and falls back to `importlib.metadata.entry_points(group=f"devflow.{kind}")` across five groups (`devflow.source`, `devflow.build`, `devflow.deploy`, `devflow.verify`, `devflow.report`). Third-party packages can plug in new adapters without modifying `devflow` core code.

---

## 5. Pragmatic Architectural Decisions & Observed Trade-Offs

Real-world Hexagonal implementations balance theoretical purity against maintainability:

| Area | Decision in `devflow` | Trade-Off Assessment |
| :--- | :--- | :--- |
| **Registry injection** | `ExecutionService` and `ReportService` import [AdapterRegistry](../src/devflow/adapters/registry.py#L263) directly instead of introducing a separate `AdapterRegistryPort`. | **Pragmatic win:** Avoids redundant abstraction while remaining trivial to instantiate or customize in tests. |
| **Frozen Domain Models as return values** | `WorkflowService` returns immutable `WorkItemState` directly; `ExecutionService` uses lightweight Outcome DTOs (`BuildOutcome`, `DeployOutcome`, `VerifyOutcome`) only when aggregating multiple results. | **Pragmatic win:** Avoids Clean-Architecture-style DTO explosion because `@dataclass(frozen=True)` prevents outer layers from mutating domain state. |
| **Adapter-name branching in Application** | [ExecutionService._emit_build_context](../src/devflow/application/execution_service.py#L217-L226) checks `if adapter_name == "remote_ssh":` and [ExecutionService.deploy](../src/devflow/application/execution_service.py#L482-L529) checks `adapter == "netlab_dut"` (for auto-artifact resolution and spinner vs. line streaming). | **Minor leaky abstraction:** Acceptable for a small fixed built-in set, but if third-party adapters grow, these should move onto Port metadata/methods (e.g., `describe_target()`, `streams_output: bool`, `supports_auto_artifact: bool`). |
| **Direct file write in ReportService** | [report_service.py](../src/devflow/application/report_service.py#L36-L56) defines `_atomic_write_file` directly using `os`/`tempfile` to support arbitrary `--output` directories outside `.devflow/`. | **Minor infra leak:** Could be extracted into a small `FileWriter` port or `StateStore` helper if full I/O isolation of `ReportService` is required. |

---

## 6. Comparison: Hexagonal vs. Onion vs. Clean Architecture

All three share the same foundational core (~85-90% overlap): **Domain-centric design + Inward Dependency Rule + Dependency Inversion**. They evolved chronologically:

1. **Hexagonal (Alistair Cockburn, 2005):** Defines the **inside/outside boundary** via Ports & Adapters and distinguishes **Driving (left)** vs. **Driven (right)** actors.
2. **Onion Architecture (Jeffrey Palermo, 2008):** Refines the **inside of the core** into DDD-aligned concentric rings (`Domain Model -> Domain Services -> Application Services`).
3. **Clean Architecture (Robert C. Martin, 2012):** Synthesizes both into 4 standard rings (`Entities -> Use Cases -> Interface Adapters -> Frameworks & Drivers`) and formalizes **Controller -> Interactor -> Presenter -> View** with strict boundary DTOs.

### Side-by-Side Comparison

| Dimension | Hexagonal (Ports & Adapters) | Onion Architecture | Clean Architecture |
| :--- | :--- | :--- | :--- |
| **Primary Focus** | Inside/outside boundary & swappable technology adapters | Structuring the core with DDD layers | Separating Enterprise rules (Entities) from App rules (Use Cases) & standardizing I/O flow |
| **Prescribes internal core layout?** | **No** (any internal style is valid) | **Yes** (Domain Model -> Domain Services -> App Services) | **Yes** (Entities -> Use Cases / Interactors) |
| **Driving vs. Driven symmetry** | **Explicit** (Primary/Left vs. Secondary/Right) | Implicit (grouped in outer ring) | Modeled as Controllers (in) vs. Presenters & Gateways (out) |
| **Boundary data crossing** | Flexible (frozen domain objects or simple DTOs) | Often passes domain models between inner rings | Strict (`RequestModel`, `ResponseModel`, `ViewModel` per use case) |
| **Boilerplate / Ceremony** | **Lowest** (most pragmatic) | Medium | **Highest** if applied dogmatically |

### Mapping `devflow` Across All Three Lenses

| `devflow` Module | Hexagonal Lens | Onion Lens | Clean Architecture Lens |
| :--- | :--- | :--- | :--- |
| `domain/models.py`, `exceptions.py` | Inside (Core) | Ring 1: Domain Model | Ring 1: Entities |
| `domain/stages.py` (`StagePolicy`) | Inside (Core) | Ring 2: Domain Services | Ring 1: Entities (Domain rules) |
| `application/*_service.py` | Inside (Core) | Ring 3: Application Services | Ring 2: Use Cases |
| `ports/*.py` (`Protocol`s) | Ports (Core boundary) | Ring 3: Core Interfaces | Ring 2: Input/Output Boundaries & Gateways |
| `adapters/*`, `infra/store.py` | Driven Adapters | Ring 4: Infrastructure | Ring 3: Interface Adapters (Gateways) |
| `presentation/*_presenter.py` | Driven Adapters | Ring 4: UI / Presentation | Ring 3: Interface Adapters (Presenters) |
| `cli/main.py` (parse & dispatch) | Driving Adapter | Ring 4: UI / Entrypoint | Ring 3: Interface Adapters (Controllers) |
| `argparse`, `subprocess`, `yaml`, `os` | Outside World | Ring 4: External Frameworks | Ring 4: Frameworks & Drivers |

### Practical Selection Guide

- **Default to Hexagonal** for CLIs, automation toolkits, and small-to-medium services: keep Core free of I/O via Ports, enforce inward imports, and keep ceremony low (just like `devflow`).
- **Layer in Onion (DDD)** when domain invariants become rich enough to separate Entities/Value Objects from Domain Services (`StagePolicy`) and Application orchestration.
- **Adopt full Clean Architecture ceremony** only when a large multi-team system serves multiple distinct UIs (Web, Mobile, CLI) over one shared domain and requires strict per-use-case Interactors, Input/Output Boundaries, and ViewModels.
