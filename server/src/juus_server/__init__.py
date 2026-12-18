"""Juus Companion v0.5 brain service package."""

from .app import create_app
from .bubbles import (
    Bubble,
    BubblePolicy,
    ParseResult,
    ShapedBubble,
    ShapeResult,
    compute_typing_delay_ms,
    parse_bubbles,
    shape_reply,
)
from .chat_engine import ChatEngine, EventHub, SimpleGroupSpeakerSelector
from .config import ConfigurationError, Settings
from .gateway import (
    AsyncModelGateway,
    AsyncOpenAICompatibleGateway,
    GatewayError,
    GatewayNotConfiguredError,
    UnconfiguredGateway,
)
from .personas import INITIAL_PERSONAS, PERSONA_BY_ID, CharacterPersona
from .store import ConflictError, JuusStore, NotFoundError, StoreError

__all__ = [
    "AsyncModelGateway",
    "AsyncOpenAICompatibleGateway",
    "Bubble",
    "BubblePolicy",
    "CharacterPersona",
    "ChatEngine",
    "ConflictError",
    "ConfigurationError",
    "EventHub",
    "GatewayError",
    "GatewayNotConfiguredError",
    "INITIAL_PERSONAS",
    "JuusStore",
    "NotFoundError",
    "PERSONA_BY_ID",
    "ParseResult",
    "Settings",
    "ShapeResult",
    "ShapedBubble",
    "SimpleGroupSpeakerSelector",
    "StoreError",
    "UnconfiguredGateway",
    "compute_typing_delay_ms",
    "create_app",
    "parse_bubbles",
    "shape_reply",
]
