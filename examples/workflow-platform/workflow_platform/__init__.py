"""Backend package for the visual workflow orchestration platform.

Provides the flat-DAG Workflow IR and Chinese validator, LangGraph `StateGraph`
compiler, whitelist agent/tool registries, run executor with SSE fan-out, and a
thin FastAPI service with in-memory or Postgres storage/checkpointer backends.
"""

__version__ = "0.1.0"
