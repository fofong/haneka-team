"""Compatibility imports for the Team Worker adapter. Use `haneka-team` as the CLI."""
from haneka_team.host_agent import (
    HostAgentError,
    HostAgentRunner,
    complete_delegation,
)

__all__ = ["HostAgentError", "HostAgentRunner", "complete_delegation"]
