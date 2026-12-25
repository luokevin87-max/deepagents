"""Backend package for the visual workflow orchestration platform.

The package is assembled incrementally: the workflow IR, compiler, executor,
FastAPI server, and storage subpackages land in the tickets that follow this
skeleton. Only the reusable call-limit guardrails in :mod:`workflow_platform.limits`
are implemented here.
"""

__version__ = "0.1.0"
