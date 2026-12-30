"""Runtime helper module reserved for batch B1 internal helpers."""

from __future__ import annotations

RUN_STATUSES_ACTIVE = ("pending", "running")
RUN_STATUSES_RESUMABLE = ("pending", "running", "interrupted")
