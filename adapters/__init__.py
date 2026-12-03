"""Runtime adapters for executing local coding/research CLI agents."""
from __future__ import annotations

from adapters.base import AdapterResult
from adapters.cli_adapter import run_adapter

__all__ = ["AdapterResult", "run_adapter"]
