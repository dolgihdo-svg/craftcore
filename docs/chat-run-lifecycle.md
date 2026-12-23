# Chat and Run lifecycle

```mermaid
flowchart TD
    INPUT[Browser or bound MCP request] --> ADMIT[Validate request and admit Run]
    ADMIT --> CONTEXT[Resolve provider role and Workspace context]
    CONTEXT --> SNAPSHOT[Capture trusted governance identity]
    SNAPSHOT --> LAUNCH[Prepare native session and confined launch]
    LAUNCH --> TURN[Provider turn and streamed events]
    TURN --> DECL[Parse Tool and Artifact declarations]
    DECL --> EFFECT{Pending human approval}
    EFFECT -->|yes| WAIT[Persist boundary and pause]
    WAIT --> HUMAN[Human Approve or Reject]
    HUMAN --> CHECK[Revalidate persisted continuation and governance]
    CHECK --> CONTINUE[Resume same logical Run]
    EFFECT -->|no| RESULT{Result-bearing Tool execution}
    RESULT -->|yes| TOOL[Execute registered action under its policy]
    TOOL --> CONTINUE
    CONTINUE --> TURN
    RESULT -->|no| FINAL[Evaluate final reply and outcome]
    FINAL --> VALID{Usable final completion evidence}
    VALID -->|missing and eligible| RECOVER[Request bounded completion declaration turn]
    RECOVER --> TURN
    VALID -->|successful| SETTLE[Persist report Artifact and terminal settlement]
    SETTLE --> NOTIFY[Backend schedules configured completion notification]
    VALID -->|question or blocked| END[End turn without genuine success]
    TURN -->|failure timeout or cancellation| FAIL[Record failure or cancellation]
```

A Chat retains conversation state; a Run retains execution identity across Tool
continuation and PEO approval pauses. Native session continuity is provider-
and delivery-mode-specific, not guaranteed by merely reusing a Chat ID.
Continuation uses stored boundary evidence; an inconsistent governance identity
fails closed rather than silently resuming under different instructions.

Tools and produced Artifacts are processed through server-owned declaration
contracts. Required human approval precedes protected external execution.
Approve and Reject continue the same logical execution according to the stored
boundary. Interruptions and failures take terminal paths ahead of normal
success settlement; they do not become success because an HTTP request ended.

The final terminating reply is the report. Backend completion policy evaluates
the declared outcome and usable report evidence. A completion-declaration turn
is bounded and only eligible on supported native continuity paths. Genuine
success is resolved or no_changes_required, never status completed alone.
The backend durably associates the canonical report Artifact with successful
settlement, then owns notification scheduling. The agent must not create a
second completion Artifact or send a completion/pause notification itself.
A PEO pause is not genuine completion. Questions and blocked outcomes do not
produce the success completion effects.

This is a source-level description. Installed execution, real provider behavior,
approval authorization and notification delivery need their separate evidence.
