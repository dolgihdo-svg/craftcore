# Architecture

```mermaid
flowchart LR
    UI[Browser React UI] --> API[FastAPI backend]
    MCP[MCP adapter with fixed Workspace binding] --> API
    API --> DB[(Dedicated PostgreSQL)]
    API --> CTX[Role and Workspace context]
    CTX --> RUN[Provider execution router]
    RUN --> BW[External confinement boundary]
    BW --> WS[Workspace and assigned provider state]
    API --> TOOLS[Registered Tool execution]
    TOOLS --> PEO[Human approval when required]
    API --> ART[Artifacts and persistent state]
```

The frontend owns project selection, conversation display and controls. The
backend owns API state, execution admission, persistence, governance snapshots,
approval and completion settlement. The optional adapter uses the same backend
and uses its fixed launch binding for chat execution. Explicitly project-scoped
discovery and memory operations retain their existing argument/ownership checks. PostgreSQL belongs only to this installation.

Public frontend selection is static at build time. Its Vite and TypeScript
profiles resolve the public entry. It does not need unpublished source files.
The provider bridge has a separate dependency lock and install location.

Installation configuration is not an edition selector. The explicit install
state path controls installation-owned toolchain identities and secret-path
protection. Configuration and mutable state live outside the immutable release.
Tools execute within their individual server-owned policies; the read-only
Docker metadata Tool is not host administration by a Product Run.

This diagram describes source responsibilities. It does not certify deployment,
network authorization, confinement or installer behavior. See [security](../SECURITY.md)
and [Run lifecycle](chat-run-lifecycle.md).
