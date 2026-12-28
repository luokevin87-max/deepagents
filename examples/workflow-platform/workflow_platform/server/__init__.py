"""FastAPI thin execution service for workflow platform."""

from workflow_platform.server.app import PlatformSettings, create_app

__all__ = ["PlatformSettings", "create_app"]
