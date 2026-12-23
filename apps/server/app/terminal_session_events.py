TERMINAL_SESSION_EVENT_CREATED = "session_created"
TERMINAL_SESSION_EVENT_STARTED = "session_started"
TERMINAL_SESSION_EVENT_TERMINATED = "session_terminated"
TERMINAL_SESSION_EVENT_DANGEROUS_COMMAND_DETECTED = "dangerous_command_detected"
# Execution Safety State Foundation Phase 1A: published when the session's
# only WebSocket observer disconnects while the PTY process is still
# running (session_interrupted), and when the user explicitly reattaches
# to that same still-running process (session_resumed). Neither event
# implies the process itself changed -- see terminal_sessions.py's
# mark_interrupted()/resume().
TERMINAL_SESSION_EVENT_INTERRUPTED = "session_interrupted"
TERMINAL_SESSION_EVENT_RESUMED = "session_resumed"
TERMINAL_SESSION_EVENT_RESOURCE_WARNING = "resource_warning_reached"
TERMINAL_SESSION_EVENT_RESOURCE_CPU_CRITICAL = "resource_cpu_critical_observed"
TERMINAL_SESSION_EVENT_RESOURCE_CRITICAL = "resource_critical_confirmed"
TERMINAL_SESSION_EVENT_RESOURCE_TERMINATION = "resource_termination_requested"
TERMINAL_SESSION_EVENT_RESOURCE_MEASUREMENT_FAILED = "resource_measurement_failed"
TERMINAL_SESSION_EVENT_RESOURCE_ESCALATED = "resource_termination_escalated"
TERMINAL_SESSION_EVENT_RESOURCE_CLEANUP_INCOMPLETE = "resource_cleanup_incomplete"
TERMINAL_SESSION_EVENT_RESOURCE_PERSISTENCE_FAILED = "resource_persistence_failed"
TERMINAL_SESSION_EVENT_RESOURCE_SHUTDOWN_WORKER_TIMEOUT = "resource_shutdown_worker_timeout"
