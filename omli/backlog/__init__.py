"""Backlog processing — give every ingested project a real, durable work chain."""

from omli.backlog.processor import STEP_KINDS, process_backlog

__all__ = ["process_backlog", "STEP_KINDS"]
