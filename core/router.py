"""
core/router.py — Classification prompt → modèle LLM.

QueryRouter prend un OrionConfig et des callbacks optionnels injectés
pour éviter les dépendances sur les globaux d'orion.py :
    weights_file     : Path vers le fichier JSON des poids dynamiques
    log_decision_fn  : callable(dict) pour journaliser les mises à jour de poids
    log_error_fn     : callable(kind, detail) pour les erreurs
    route_override_fn: callable(prompt) → Optional[str] pour surcharge adaptive
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import OrionConfig, ModelSpec, RouteRule


@dataclass
class RouteResult:
    model_key: str
    model_name: str
    reason: str
    confidence: str


# ── Normalisation SMS français ─────────────────────────────────────────────────

_SMS_ABBREVS: Dict[str, str] = {
    "stp": "s'il te plait",   "svp": "s'il vous plait",
    "mtn": "maintenant",      "mm": "même",
    "bcp": "beaucoup",        "tjs": "toujours",
    "jsp": "je sais pas",     "jpp": "j'en peux plus",
    "jvp": "j'en veux pas",   "jsuis": "je suis",
    "pk": "pourquoi",         "pkoi": "pourquoi",
    "pcq": "parce que",       "psk": "parce que",
    "koi": "quoi",            "quoi2neuf": "quoi de neuf",
    "qdn": "quoi de neuf",    "kesako": "c'est quoi",
    "tt": "tout",             "tkt": "t'inquiète",
    "tlm": "tout le monde",   "ac": "avec",
    "ss": "sans",             "pr": "pour",
    "dc": "donc",             "ms": "mais",
    "ct": "c'était",          "cé": "c'est",
    "ke": "que",              "ki": "qui",
    "g": "j'ai",              "ya": "il y a",
    "ya pas": "il n'y a pas", "nan": "non",
    "ouai": "oui",            "ouais": "oui",
    "wé": "oui",              "nop": "non",
    "oki": "ok",              "dac": "d'accord",
    "kan": "quand",           "cmb": "combien",
    "cmt": "comment",         "kkch": "quelque chose",
    "qql": "quelques",        "msg": "message",
    "info": "information",    "pb": "problème",
    "ptdr": "je rigole",      "lol": "je rigole",
    "mdr": "je rigole",       "xd": "je rigole",
    "gg": "bien joué",        "wsh": "salut",
    "yo": "salut",            "bjr": "bonjour",
    "bsr": "bonsoir",         "cc": "coucou",
    "re": "bonjour de retour","bb": "au revoir",
}

_SMS_RE = re.compile(
    r'\b(' + '|'.join(re.escape(k) for k in sorted(_SMS_ABBREVS, key=len, reverse=True)) + r')\b',
    re.IGNORECASE,
)


def expand_sms(text: str) -> str:
    """Remplace les abréviations SMS par leur forme longue."""
    if len(text) > 300:
        return text
    return _SMS_RE.sub(lambda m: _SMS_ABBREVS[m.group(0).lower()], text)


def normalize_text(text: str) -> str:
    """Minuscules + supprime les accents pour une correspondance robuste."""
    return "".join(
        c for c in unicodedata.normalize("NFD", text.lower())
        if unicodedata.category(c) != "Mn"
    )


_SMALLTALK_PATTERNS = [
    re.compile(r"^(salut|bonjour|bonsoir|hello|hi|yo|coucou|hey)[\s!.?]*$", re.I),
    re.compile(r"^(merci|thanks|parfait|super|ok|okay|cool|nickel|bonne\s+journee?)[\s!.?]*$", re.I),
    re.compile(r"^(qui\s+es?\s+tu|tu\s+es\s+qui|who\s+are\s+you|ton\s+nom|tu\s+t.appelles?\s+comment|t.appelles?\s+comment)[\s!.?]*$", re.I),
    re.compile(r"^(que\s+fais\s+tu|tu\s+fais\s+quoi|what\s+can\s+you\s+do|tu\s+peux\s+faire\s+quoi)[\s!.?]*$", re.I),
    re.compile(r"^(comment\s+(tu\s+vas|ca\s+va|vous\s+allez)|ca\s+va|t.es\s+la|tu\s+reponds?)[\s!.?]*$", re.I),
    re.compile(r"^(au\s*revoir|bye|a\s+bientot|bonne\s+nuit|bonne\s+soiree?)[\s!.?]*$", re.I),
]

_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")


# ── Router ────────────────────────────────────────────────────────────────────

class QueryRouter:
    def __init__(
        self,
        config: OrionConfig,
        weights_file: Optional[Path] = None,
        log_decision_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
        log_error_fn: Optional[Callable[..., None]] = None,
        route_override_fn: Optional[Callable[[str], Optional[str]]] = None,
    ):
        self._config = config
        self._weights_file = weights_file
        self._log_decision = log_decision_fn or (lambda d: None)
        self._log_error = log_error_fn or (lambda *a, **kw: None)
        self._route_override = route_override_fn
        self._norm_rules: List[tuple] = []
        self._dynamic_weights: Dict[str, float] = {}
        self._rebuild()
        self._load_dynamic_weights()

    def _rebuild(self) -> None:
        compiled: List[tuple] = []
        for rule in self._config.rules:
            norm_kws = [normalize_text(kw).strip() for kw in rule.keywords if normalize_text(kw).strip()]
            combined = (
                re.compile(
                    r"(?<!\w)(?:" + "|".join(re.escape(kw) for kw in norm_kws) + r")(?!\w)"
                )
                if norm_kws
                else None
            )
            compiled.append((rule, norm_kws, combined))
        self._norm_rules = compiled
        self._sanitize_weights()

    @staticmethod
    def _clamp_weight(value: float) -> float:
        return max(0.5, min(1.5, round(float(value), 3)))

    def _allowed_weight_keys(self) -> set:
        return {rule.model for rule in self._config.rules}

    def _sanitize_weights(self) -> None:
        allowed = self._allowed_weight_keys()
        self._dynamic_weights = {
            k: self._clamp_weight(v)
            for k, v in self._dynamic_weights.items()
            if k in allowed
        }

    def _load_dynamic_weights(self) -> None:
        if not self._weights_file:
            self._dynamic_weights = {}
            return
        try:
            if not self._weights_file.exists():
                self._dynamic_weights = {}
                return
            raw = json.loads(self._weights_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("weights"), dict):
                weights = raw.get("weights", {})
            elif isinstance(raw, dict):
                weights = raw
            else:
                weights = {}
            self._dynamic_weights = {
                str(k): self._clamp_weight(v)
                for k, v in weights.items()
                if isinstance(k, str)
            }
            self._sanitize_weights()
        except Exception:
            self._dynamic_weights = {}

    def _save_dynamic_weights(self) -> None:
        if not self._weights_file:
            return
        try:
            payload = {
                "version": 1,
                "updated": datetime.now(timezone.utc).isoformat(),
                "weights": self._dynamic_weights,
            }
            tmp = self._weights_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._weights_file)
        except Exception as e:
            self._log_error("save_dynamic_weights", f"{type(e).__name__}: {e}")

    def reload(self) -> None:
        self._rebuild()
        self._load_dynamic_weights()

    def dynamic_weight_for(self, route_key: str) -> float:
        key = route_key.strip()
        return self._dynamic_weights.get(key, 1.0) if key else 1.0

    def all_dynamic_weights(self) -> Dict[str, float]:
        self._sanitize_weights()
        return dict(sorted(self._dynamic_weights.items()))

    def apply_feedback_score(self, route_key: str, score_avg: float) -> float:
        key = route_key.strip()
        if not key or key not in self._allowed_weight_keys():
            return 1.0
        current = self.dynamic_weight_for(key)
        if score_avg < -0.3:
            updated = self._clamp_weight(current - 0.05)
        elif score_avg > 0.7:
            updated = self._clamp_weight(current + 0.03)
        else:
            updated = current
        if updated != current:
            self._dynamic_weights[key] = updated
            self._save_dynamic_weights()
            self._log_decision({
                "type": "routing_weight_update",
                "route_key": key,
                "score_avg": round(float(score_avg), 3),
                "from": current,
                "to": updated,
            })
        return updated

    @staticmethod
    def _fuzzy_match_token(token: str, keyword: str) -> bool:
        if len(token) < 4 or len(keyword) < 4:
            return False
        if token[0] != keyword[0]:
            return False
        if abs(len(token) - len(keyword)) > 2:
            return False
        return SequenceMatcher(a=token, b=keyword).ratio() >= 0.82

    def _classify_fuzzy(self, norm_prompt: str) -> Optional[RouteResult]:
        tokens = _ALNUM_TOKEN_RE.findall(norm_prompt)
        if not tokens:
            return None
        best_score = 0
        best_rule: Optional[RouteRule] = None
        best_hits: List[str] = []
        for rule, norm_kws, _ in self._norm_rules:
            fuzzy_hits: List[str] = []
            for kw in norm_kws:
                if " " in kw:
                    continue
                for tok in tokens:
                    if self._fuzzy_match_token(tok, kw):
                        fuzzy_hits.append(f"{tok}~{kw}")
                        break
            score = len(fuzzy_hits) * rule.priority * self.dynamic_weight_for(rule.model)
            if score > best_score:
                best_score = score
                best_rule = rule
                best_hits = fuzzy_hits
        if best_rule is None or best_score == 0:
            return None
        spec = self._config.get_model(best_rule.model)
        return RouteResult(best_rule.model, spec.name, f"fuzzy: {', '.join(best_hits[:4])}", "low")

    def classify(self, prompt: str) -> RouteResult:
        raw = prompt.strip()
        expanded = expand_sms(raw)
        norm = normalize_text(expanded)

        best_score = 0
        best_rule: Optional[RouteRule] = None
        best_hits: List[str] = []

        for rule, norm_kws, combined in self._norm_rules:
            if combined is None:
                continue
            hits = combined.findall(norm)
            if not hits:
                continue
            score = len(hits) * rule.priority * self.dynamic_weight_for(rule.model)
            if score > best_score:
                best_score = score
                best_rule = rule
                best_hits = hits

        if best_rule is None or best_score == 0:
            if self._route_override:
                adaptive_key = self._route_override(raw)
                if adaptive_key and any(p.search(raw) for p in _SMALLTALK_PATTERNS):
                    spec = self._config.get_model(adaptive_key)
                    return RouteResult(adaptive_key, spec.name, "adaptive_high_load", "medium")
            fuzzy = self._classify_fuzzy(norm)
            if fuzzy is not None:
                return fuzzy
            if raw and any(p.search(raw) for p in _SMALLTALK_PATTERNS):
                if "lightweight" in self._config.models:
                    key = "lightweight"
                elif "conversational" in self._config.models:
                    key = "conversational"
                else:
                    key = self._config.default_model
                spec = self._config.get_model(key)
                return RouteResult(key, spec.name, "smalltalk", "medium")
            if len(raw.strip()) < 80:
                if "lightweight" in self._config.models:
                    spec = self._config.get_model("lightweight")
                    return RouteResult("lightweight", spec.name, "fallback_short", "low")
                if "conversational" in self._config.models:
                    spec = self._config.get_model("conversational")
                    return RouteResult("conversational", spec.name, "fallback_short", "low")
            key = self._config.default_model
            spec = self._config.get_model(key)
            return RouteResult(key, spec.name, "fallback", "low")

        spec = self._config.get_model(best_rule.model)
        hits_str = ", ".join(best_hits[:4])
        confidence = "high" if best_score >= best_rule.priority * 2 else "medium"
        return RouteResult(best_rule.model, spec.name, f"keywords: {hits_str}", confidence)
