"""
core/ — Modules fondamentaux d'Orion.

    config : ModelSpec, RouteRule, OrionConfig (chargement orion_config.json)
    router : RouteResult, QueryRouter (classification prompt → modèle)
"""
from .config import ModelSpec, RouteRule, OrionConfig, DEFAULT_MODELS
from .router import RouteResult, QueryRouter

__all__ = [
    "ModelSpec", "RouteRule", "OrionConfig", "DEFAULT_MODELS",
    "RouteResult", "QueryRouter",
]
