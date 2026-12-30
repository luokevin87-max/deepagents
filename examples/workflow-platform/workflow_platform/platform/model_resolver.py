"""Chat model resolution skeleton owned by batch B1."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

OFFLINE_DEMO_MODEL_ID = "offline-demo"
OFFLINE_DEMO_MODEL_LABEL = "内置离线演示模型"


def resolve_chat_model(model: str) -> BaseChatModel:
    """Resolve a model identifier or offline demo model to a `BaseChatModel`."""
    _ = model
    msg = "resolve_chat_model 尚未实现(由票 04 填充)"
    raise NotImplementedError(msg)
