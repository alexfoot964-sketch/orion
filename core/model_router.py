"""Model Router — choisit le meilleur modèle pour chaque tâche."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .model_adapters.base import ModelAdapter, ModelResponse
from .model_registry import ModelRegistry, ModelSpec
from .resource_manager import ResourceManager

_log = logging.getLogger("orion.model_router")


class RouteDecision:
    """Décision de routage avec justification."""

    __slots__ = ("model_id", "provider", "adapter", "reason", "score", "fallbacks")

    def __init__(
        self, model_id: str = "", provider: str = "", adapter: Optional[ModelAdapter] = None,
        reason: str = "", score: float = 0.0, fallbacks: Optional[List[str]] = None,
    ):
        self.model_id = model_id
        self.provider = provider
        self.adapter = adapter
        self.reason = reason
        self.score = score
        self.fallbacks = fallbacks or []

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id, "provider": self.provider,
            "reason": self.reason, "score": round(self.score, 4),
            "fallbacks": self.fallbacks,
        }


class ModelRouter:
    """Routeur intelligent de modèles.

    Modes:
    - observe_only: log la recommandation sans l'appliquer
    - active: choisit et utilise le modèle recommandé
    """

    def __init__(
        self,
        registry: ModelRegistry,
        resource_manager: ResourceManager,
        adapters: Optional[Dict[str, ModelAdapter]] = None,
        mode: str = "observe_only",
        log_path: Optional[Path] = None,
    ):
        self._registry = registry
        self._resources = resource_manager
        self._adapters: Dict[str, ModelAdapter] = adapters or {}
        self._mode = mode
        self._log_path = log_path or Path(__file__).resolve().parent.parent / "data" / "models" / "routing_log.jsonl"
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._recent_failures: Dict[str, float] = {}

    @property
    def mode(self) -> str:
        return self._mode

    @mode.setter
    def mode(self, value: str):
        if value in ("observe_only", "active"):
            self._mode = value

    def register_adapter(self, provider: str, adapter: ModelAdapter):
        self._adapters[provider] = adapter

    def route(self, task_type: str, *, prefer_local: bool = False,
              prefer_fast: bool = False, context_tokens: int = 0) -> RouteDecision:
        """Choisit le meilleur modèle pour une tâche."""
        candidates = self._registry.enabled()
        if not candidates:
            return RouteDecision(reason="aucun modèle disponible")

        scored: List[tuple[float, ModelSpec]] = []
        res = self._resources.get_current_resources()

        for spec in candidates:
            s = self._score_model(spec, task_type, prefer_local, prefer_fast,
                                  context_tokens, res)
            scored.append((s, spec))

        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best = scored[0]

        adapter = self._adapters.get(best.provider)
        fallbacks = [spec.id for _, spec in scored[1:4]]

        decision = RouteDecision(
            model_id=best.id, provider=best.provider, adapter=adapter,
            reason=self._explain(best, task_type, best_score),
            score=best_score, fallbacks=fallbacks,
        )

        self._log_decision(task_type, decision)
        return decision

    def route_for_strategy(self, model_hint: str, *,
                           prefer_local: bool = False,
                           prefer_fast: bool = False,
                           context_tokens: int = 0) -> RouteDecision:
        """Sélection pilotée par le Brain via model_hint.

        model_hint: "fast" | "code" | "reasoning" | "safe" | "" (general)
        """
        # Mapper hint → task_type existant
        hint_map = {
            "fast": "chat",
            "code": "code",
            "reasoning": "reasoning",
            "safe": "instruction",
            "": "general",
        }
        task_type = hint_map.get(model_hint, model_hint or "general")

        # Forcer prefer_fast si hint = fast
        if model_hint == "fast":
            prefer_fast = True

        return self.route(
            task_type,
            prefer_local=prefer_local,
            prefer_fast=prefer_fast,
            context_tokens=context_tokens,
        )

    async def route_and_generate(
        self, task_type: str, prompt: str, *,
        system: str = "", timeout: float = 30.0, prefer_local: bool = False,
        prefer_fast: bool = False,
    ) -> ModelResponse:
        """Route + exécute avec fallback automatique."""
        decision = self.route(task_type, prefer_local=prefer_local, prefer_fast=prefer_fast)

        if self._mode == "observe_only" or not decision.adapter:
            return ModelResponse(
                provider=decision.provider, model=decision.model_id,
                error="observe_only mode" if self._mode == "observe_only" else "no adapter",
                metadata={"route_decision": decision.to_dict()},
            )

        resp = await decision.adapter.generate(
            prompt=prompt, model=decision.model_id,
            system=system, timeout=timeout,
        )

        if resp.ok:
            self._record_success(decision.model_id)
            return resp

        # Fallback
        for fb_id in decision.fallbacks:
            fb_spec = self._registry.get(fb_id)
            if not fb_spec:
                continue
            fb_adapter = self._adapters.get(fb_spec.provider)
            if not fb_adapter:
                continue
            _log.info("router fallback: %s → %s", decision.model_id, fb_id)
            fb_resp = await fb_adapter.generate(
                prompt=prompt, model=fb_id, system=system, timeout=timeout,
            )
            if fb_resp.ok:
                self._record_success(fb_id)
                fb_resp.metadata["fallback_from"] = decision.model_id
                return fb_resp
            self._record_failure(fb_id)

        resp.metadata["fallback_exhausted"] = True
        return resp

    def _score_model(
        self, spec: ModelSpec, task_type: str,
        prefer_local: bool, prefer_fast: bool,
        context_tokens: int, res,
    ) -> float:
        score = 0.0

        # Matching type/strengths (35%)
        if spec.matches_task(task_type):
            score += 0.35
        elif any(s in spec.strengths for s in ("general", "chat")):
            score += 0.10

        # Benchmark score (25%)
        score += spec.score * 0.25

        # Speed preference (15%)
        if prefer_fast:
            if "fast" in spec.strengths or spec.type == "fast":
                score += 0.15
            elif not spec.local:
                score += 0.10
        else:
            score += 0.08

        # Local preference (10%)
        if prefer_local and spec.local:
            score += 0.10
        elif not prefer_local and not spec.local:
            score += 0.05

        # Resource feasibility (10%)
        if spec.local:
            if spec.ram_required_gb <= res.ram_available_gb:
                score += 0.10
            elif spec.ram_required_gb <= res.ram_total_gb:
                score += 0.03
        else:
            score += 0.10  # Cloud toujours faisable

        # Context tokens suffisants (5%)
        if context_tokens > 0 and spec.context_tokens >= context_tokens:
            score += 0.05
        elif context_tokens == 0:
            score += 0.05

        # Pénalité échec récent
        last_fail = self._recent_failures.get(spec.id, 0)
        if last_fail > 0 and (time.monotonic() - last_fail) < 300:
            score *= 0.5

        return score

    def _explain(self, spec: ModelSpec, task_type: str, score: float) -> str:
        parts = [f"best for '{task_type}'"]
        if spec.matches_task(task_type):
            parts.append("task match")
        if spec.score > 0:
            parts.append(f"bench={spec.score:.2f}")
        parts.append(f"provider={spec.provider}")
        return ", ".join(parts)

    def _record_success(self, model_id: str):
        self._recent_failures.pop(model_id, None)

    def _record_failure(self, model_id: str):
        self._recent_failures[model_id] = time.monotonic()

    def _log_decision(self, task_type: str, decision: RouteDecision):
        entry = {
            "task_type": task_type, "mode": self._mode,
            **decision.to_dict(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def stats(self) -> Dict[str, Any]:
        total_routes = 0
        if self._log_path.exists():
            try:
                total_routes = sum(1 for _ in open(self._log_path, encoding="utf-8"))
            except Exception:
                pass
        return {
            "mode": self._mode,
            "adapters_registered": list(self._adapters.keys()),
            "registry_models": self._registry.stats(),
            "total_routes": total_routes,
            "recent_failures": list(self._recent_failures.keys()),
        }
