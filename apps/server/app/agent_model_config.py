"""Shared runtime model resolution for agent-specific environment overrides."""

import os


def resolve_agent_model(env_name: str, default_model: str) -> str:
    """Return an agent-specific model override or its static default."""
    value = os.getenv(env_name)
    if value:
        return value
    return default_model
