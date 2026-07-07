"""
core/predict_verify_adapt.py — Boucle PVA (Predict-Verify-Adapt).

Avant d'exécuter:
  - Prédire le résultat attendu (type, mots-clés, critères de succès)
Après exécution:
  - Vérifier sémantiquement si le résultat correspond à la prédiction
  - Vérifier l'état réel du système (fichier existe? processus vivant? exit code?)
  - Si écart: adapter la stratégie et retenter (max N tentatives)
  - Apprendre de l'écart pour améliorer les prédictions futures

Pas de vérification naïve (success=true). Vérification sémantique + réelle.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_log = logging.getLogger("orion.pva")

# ── Fichier de persistance des patterns appris ──────────────────────────────
_PVA_LEARN_FILE = Path("data/pva_learned.jsonl")


@dataclass
class OutcomePrediction:
    """Prédiction du résultat attendu AVANT exécution."""
    action_name: str = ""
    expected_type: str = ""            # "text", "file", "media", "data", "confirmation"
    expected_keywords: List[str] = field(default_factory=list)  # mots attendus dans output
    success_criteria: str = ""         # description humaine du succès
    expected_duration_ms: int = 5000   # durée estimée
    confidence: float = 0.5            # confiance dans la prédiction
    fallback_action: str = ""          # action alternative si échec
    fallback_params: Dict[str, Any] = field(default_factory=dict)
    adapt_strategies: List[str] = field(default_factory=list)  # stratégies de retry


@dataclass
class VerificationResult:
    """Résultat de la vérification sémantique post-exécution."""
    matches_prediction: bool = False
    semantic_score: float = 0.0        # 0.0 à 1.0 — degré de correspondance
    issues: List[str] = field(default_factory=list)
    should_retry: bool = False
    retry_strategy: str = ""           # comment adapter pour le retry
    adapted_params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PVARecord:
    """Un enregistrement complet d'un cycle PVA pour l'apprentissage."""
    timestamp: float = 0.0
    prompt: str = ""
    action_name: str = ""
    prediction: Optional[OutcomePrediction] = None
    actual_output: str = ""
    verification: Optional[VerificationResult] = None
    attempts: int = 1
    final_success: bool = False


# ── Patterns de prédiction par type d'action ────────────────────────────────

_ACTION_PROFILES = {
    "web_search": {
        "type": "text",
        "keywords_from_prompt": True,
        "success_criteria": "résultats pertinents avec URLs",
        "expected_ms": 8000,
        "fallback": None,
        "adapt": ["reformuler la requête", "ajouter contexte", "chercher en anglais"],
    },
    "play_media": {
        "type": "media",
        "keywords_from_prompt": False,
        "success_criteria": "média en lecture avec audio HDMI",
        "expected_ms": 30000,
        "success_keywords": ["Lecture", "Audio", "Décodage"],
        "fallback": "web_search",
        "adapt": ["simplifier le titre", "ajouter artiste/genre", "chercher version officielle"],
    },
    "media_control": {
        "type": "confirmation",
        "keywords_from_prompt": False,
        "success_criteria": "action de contrôle exécutée",
        "expected_ms": 1000,
        "fallback": None,
        "adapt": [],
    },
    "run_command": {
        "type": "data",
        "keywords_from_prompt": True,
        "success_criteria": "commande exécutée avec sortie pertinente",
        "expected_ms": 5000,
        "fallback": None,
        "adapt": ["corriger la syntaxe", "utiliser sudo", "commande alternative"],
    },
    "read_file": {
        "type": "text",
        "keywords_from_prompt": True,
        "success_criteria": "contenu du fichier lisible",
        "expected_ms": 2000,
        "fallback": "run_command",
        "adapt": ["vérifier le chemin", "chercher le fichier"],
    },
    "open_app": {
        "type": "confirmation",
        "keywords_from_prompt": False,
        "success_criteria": "application ouverte",
        "expected_ms": 3000,
        "success_keywords": ["Ouvert"],
        "fallback": "run_command",
        "adapt": ["utiliser xdg-open", "chercher le binaire"],
    },
    "run_code": {
        "type": "data",
        "keywords_from_prompt": True,
        "success_criteria": "code exécuté avec résultat correct",
        "expected_ms": 10000,
        "fallback": None,
        "adapt": ["corriger la syntaxe", "ajouter imports", "simplifier"],
    },
}


class PredictEngine:
    """Prédit le résultat attendu d'une action avant exécution."""

    def __init__(self, llm_predict_fn: Optional[Callable] = None):
        """
        Args:
            llm_predict_fn: async (prompt, action_name, params) → dict
                Optionnel — utilise LLM pour prédictions fines.
        """
        self._llm_predict = llm_predict_fn
        self._history: List[PVARecord] = []

    def predict(self, prompt: str, action_name: str, params: Dict[str, Any],
                meta_score: Optional[float] = None) -> OutcomePrediction:
        """Prédit le résultat attendu — heuristique + profil + MetaRouter.

        Args:
            meta_score: Score EMA du MetaRouter pour cette action (0.0-1.0).
                        Si fourni, influence la confiance de prédiction et les
                        stratégies d'adaptation. Un score bas déclenche l'adaptation
                        plus tôt dans la boucle PVA.
        """
        pred = OutcomePrediction(action_name=action_name)
        profile = _ACTION_PROFILES.get(action_name, {})

        # Type attendu
        pred.expected_type = profile.get("type", "text")
        pred.expected_duration_ms = profile.get("expected_ms", 5000)
        pred.success_criteria = profile.get("success_criteria", "action réussie")

        # Mots-clés attendus
        if profile.get("success_keywords"):
            pred.expected_keywords = list(profile["success_keywords"])
        if profile.get("keywords_from_prompt"):
            words = [w for w in prompt.lower().split() if len(w) > 3]
            pred.expected_keywords.extend(words[:5])

        # Fallback
        fb = profile.get("fallback")
        if fb:
            pred.fallback_action = fb
            if fb == "web_search":
                pred.fallback_params = {"query": prompt}
            elif fb == "run_command":
                target = params.get("target", params.get("path", ""))
                pred.fallback_params = {"cmd": f"xdg-open '{target}'", "desc": prompt[:80]}

        # Stratégies d'adaptation
        pred.adapt_strategies = list(profile.get("adapt", []))

        # ── Confiance — 3 sources fusionnées ──────────────────────────────
        # 1. Historique PVA local (mémoire RAM courte)
        pva_confidence = 0.5
        similar = [r for r in self._history[-50:] if r.action_name == action_name]
        if similar:
            success_rate = sum(1 for r in similar if r.final_success) / len(similar)
            pva_confidence = 0.3 + 0.7 * success_rate

        # 2. MetaRouter (mémoire longue persistée)
        meta_confidence = meta_score if meta_score is not None else 0.5

        # Fusion: MetaRouter a plus de données → poids plus fort
        if meta_score is not None and similar:
            pred.confidence = 0.6 * meta_confidence + 0.4 * pva_confidence
        elif meta_score is not None:
            pred.confidence = meta_confidence
        else:
            pred.confidence = pva_confidence

        # ── Si confiance basse: préparer le fallback dès la prédiction ────
        if pred.confidence < 0.35 and not pred.fallback_action:
            # Action fragile sans fallback: forcer web_search comme filet de sécurité
            pred.fallback_action = "web_search"
            pred.fallback_params = {"query": prompt}
            pred.adapt_strategies.insert(0, "action fragile — basculer rapidement vers fallback")

        return pred

    def record(self, record: PVARecord):
        """Enregistre un cycle PVA terminé pour l'apprentissage."""
        self._history.append(record)
        # Garder les 200 derniers
        if len(self._history) > 200:
            self._history = self._history[-200:]
        # Persister
        try:
            _PVA_LEARN_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(_PVA_LEARN_FILE, "a") as f:
                f.write(json.dumps({
                    "ts": record.timestamp,
                    "action": record.action_name,
                    "prompt_len": len(record.prompt),
                    "attempts": record.attempts,
                    "success": record.final_success,
                    "semantic_score": record.verification.semantic_score if record.verification else 0,
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass


class RealWorldVerifier:
    """
    Vérifie l'état réel du système après une action.

    Pas juste le texte de sortie — l'état concret:
    - fichier créé? contenu correct?
    - processus vivant?
    - exit code correct?
    - souvenir retrouvable?
    """

    async def verify(self, action_name: str, params: Dict[str, Any],
                     output: str, action_success: bool) -> Dict[str, Any]:
        """
        Vérifie l'état réel. Retourne:
          {"real_verified": bool, "real_score": float, "real_issues": [...]}
        """
        handler = {
            "run_command": self._verify_command,
            "run_code": self._verify_command,
            "write_file": self._verify_file_write,
            "read_file": self._verify_file_read,
            "play_media": self._verify_media,
            "open_app": self._verify_process,
            "web_search": self._verify_search,
        }.get(action_name)

        if handler is None:
            return {"real_verified": action_success, "real_score": 0.7 if action_success else 0.2,
                    "real_issues": []}

        try:
            return await handler(params, output, action_success)
        except Exception as e:
            _log.warning("RealWorldVerifier error for %s: %s", action_name, e)
            return {"real_verified": action_success, "real_score": 0.5, "real_issues": [str(e)]}

    async def _verify_command(self, params: Dict, output: str, success: bool) -> Dict:
        """Vérifie: exit code + output non vide + pas d'erreur."""
        issues = []
        score = 1.0

        if not success:
            score = 0.2
            issues.append("exit code non-zero")

        if not output or len(output.strip()) < 2:
            score -= 0.3
            issues.append("output vide")

        error_markers = ("command not found", "permission denied", "no such file",
                         "not found", "segfault", "killed")
        output_low = output.lower() if output else ""
        for m in error_markers:
            if m in output_low:
                score -= 0.3
                issues.append(f"erreur détectée: {m}")
                break

        score = max(0.0, min(1.0, score))
        return {"real_verified": score >= 0.6, "real_score": score, "real_issues": issues}

    async def _verify_file_write(self, params: Dict, output: str, success: bool) -> Dict:
        """Vérifie: fichier existe + taille > 0."""
        issues = []
        path = params.get("path", "")
        if not path:
            return {"real_verified": success, "real_score": 0.5, "real_issues": ["pas de path"]}

        p = Path(path).expanduser()
        if not p.exists():
            return {"real_verified": False, "real_score": 0.1,
                    "real_issues": [f"fichier non trouvé: {path}"]}

        size = p.stat().st_size
        if size == 0:
            return {"real_verified": False, "real_score": 0.3,
                    "real_issues": ["fichier vide"]}

        return {"real_verified": True, "real_score": 1.0, "real_issues": []}

    async def _verify_file_read(self, params: Dict, output: str, success: bool) -> Dict:
        """Vérifie: fichier existe + output contient du contenu."""
        path = params.get("path", "")
        if path:
            p = Path(path).expanduser()
            if not p.exists():
                return {"real_verified": False, "real_score": 0.1,
                        "real_issues": [f"fichier source n'existe pas: {path}"]}
        if not output or len(output.strip()) < 5:
            return {"real_verified": False, "real_score": 0.2,
                    "real_issues": ["contenu lu vide"]}
        return {"real_verified": True, "real_score": 1.0, "real_issues": []}

    async def _verify_media(self, params: Dict, output: str, success: bool) -> Dict:
        """Vérifie: processus ffplay/mpv actif."""
        issues = []
        try:
            # pgrep -f supporte les regex, contrairement à -a qui cherche un nom exact
            result = subprocess.run(["pgrep", "-f", "ffplay|mpv"], capture_output=True,
                                    text=True, timeout=3)
            if result.returncode == 0 and result.stdout.strip():
                return {"real_verified": True, "real_score": 1.0, "real_issues": []}
            issues.append("aucun processus ffplay/mpv actif")
        except Exception:
            issues.append("impossible de vérifier le processus média")

        return {"real_verified": False, "real_score": 0.2, "real_issues": issues}

    async def _verify_process(self, params: Dict, output: str, success: bool) -> Dict:
        """Vérifie: processus lancé est actif."""
        target = params.get("target", params.get("app", ""))
        if not target:
            return {"real_verified": success, "real_score": 0.5 if success else 0.2,
                    "real_issues": ["pas de target pour vérification"]}
        try:
            result = subprocess.run(["pgrep", "-f", target], capture_output=True,
                                    text=True, timeout=3)
            if result.returncode == 0:
                return {"real_verified": True, "real_score": 1.0, "real_issues": []}
            return {"real_verified": False, "real_score": 0.3,
                    "real_issues": [f"processus '{target}' non trouvé"]}
        except Exception:
            return {"real_verified": success, "real_score": 0.5, "real_issues": ["pgrep échoué"]}

    async def _verify_search(self, params: Dict, output: str, success: bool) -> Dict:
        """Vérifie: résultats contiennent des URLs ou sources."""
        if not output:
            return {"real_verified": False, "real_score": 0.1, "real_issues": ["pas de résultats"]}

        has_urls = bool(re.search(r'https?://', output))
        has_content = len(output.strip()) > 50

        if has_urls and has_content:
            return {"real_verified": True, "real_score": 1.0, "real_issues": []}
        issues = []
        score = 0.5
        if not has_urls:
            issues.append("pas d'URLs dans les résultats")
            score -= 0.2
        if not has_content:
            issues.append("résultats trop courts")
            score -= 0.2
        return {"real_verified": score >= 0.5, "real_score": max(0.1, score), "real_issues": issues}


class SemanticVerifier:
    """Vérifie sémantiquement si le résultat correspond à la prédiction."""

    def __init__(self, llm_verify_fn: Optional[Callable] = None,
                 real_world_verifier: Optional[RealWorldVerifier] = None):
        """
        Args:
            llm_verify_fn: async (prompt, prediction, actual_output) → dict {score, issues, retry_hint}
                Optionnel — utilise LLM pour vérification sémantique fine.
            real_world_verifier: RealWorldVerifier pour vérification état réel.
        """
        self._llm_verify = llm_verify_fn
        self._real = real_world_verifier or RealWorldVerifier()

    async def verify(
        self,
        prompt: str,
        prediction: OutcomePrediction,
        actual_output: str,
        action_success: bool,
        attempt: int = 1,
        max_attempts: int = 3,
        params: Optional[Dict[str, Any]] = None,
    ) -> VerificationResult:
        """Vérifie si le résultat correspond à la prédiction (sémantique + état réel)."""
        vr = VerificationResult()
        score = 1.0

        # 1. Échec brut
        if not action_success or not actual_output:
            score = 0.1
            vr.issues.append("action échouée ou output vide")
            vr.should_retry = attempt < max_attempts
            if prediction.adapt_strategies:
                vr.retry_strategy = prediction.adapt_strategies[min(attempt - 1, len(prediction.adapt_strategies) - 1)]
            vr.semantic_score = score
            vr.matches_prediction = False
            return vr

        output_lower = actual_output.lower()

        # 2. Vérification des mots-clés attendus
        if prediction.expected_keywords:
            found = sum(1 for kw in prediction.expected_keywords if kw.lower() in output_lower)
            kw_ratio = found / len(prediction.expected_keywords)
            if kw_ratio < 0.3:
                score -= 0.3
                vr.issues.append(f"seulement {found}/{len(prediction.expected_keywords)} mots-clés trouvés")

        # 3. Vérification par type
        if prediction.expected_type == "media":
            # Pour media: on vérifie que la lecture a démarré
            if not any(w in output_lower for w in ("lecture", "playing", "audio", "pid")):
                score -= 0.4
                vr.issues.append("pas de confirmation de lecture média")
        elif prediction.expected_type == "data":
            # Pour data: on vérifie qu'il y a du contenu substantiel
            if len(actual_output.strip()) < 10:
                score -= 0.3
                vr.issues.append("output trop court pour du data")
        elif prediction.expected_type == "text":
            # Pour text: on vérifie la pertinence par rapport au prompt
            prompt_words = {w for w in prompt.lower().split() if len(w) > 3}
            output_words = set(output_lower.split())
            if prompt_words:
                relevance = len(prompt_words & output_words) / len(prompt_words)
                if relevance < 0.15:
                    score -= 0.25
                    vr.issues.append("output possiblement hors sujet")

        # 4. Détection de résultats erronés connus
        _error_markers = ("erreur", "error", "failed", "échec", "introuvable", "not found",
                          "timeout", "permission denied", "command not found")
        if any(m in output_lower for m in _error_markers):
            score -= 0.3
            vr.issues.append("marqueurs d'erreur dans l'output")

        # 5. Vérification LLM si disponible et score bas
        if self._llm_verify and score < 0.7:
            try:
                llm_result = await self._llm_verify(prompt, prediction, actual_output)
                if isinstance(llm_result, dict):
                    llm_score = llm_result.get("score", 0.5)
                    score = 0.4 * score + 0.6 * llm_score
                    if llm_result.get("issues"):
                        vr.issues.extend(llm_result["issues"])
                    if llm_result.get("retry_hint"):
                        vr.retry_strategy = llm_result["retry_hint"]
            except Exception as e:
                _log.debug("LLM verify failed: %s", e)

        # 6. Vérification état réel — le score réel pèse 40% du score final
        real_result = await self._real.verify(
            prediction.action_name, params or {}, actual_output, action_success,
        )
        real_score = real_result.get("real_score", 0.5)
        real_verified = real_result.get("real_verified", action_success)
        real_issues = real_result.get("real_issues", [])
        if real_issues:
            vr.issues.extend([f"[réel] {i}" for i in real_issues])
        # Combiner: 60% sémantique + 40% réel
        score = 0.6 * score + 0.4 * real_score
        if not real_verified and score > 0.5:
            score = min(score, 0.5)  # Si le réel échoue, cap à 0.5

        # Clamp
        score = max(0.0, min(1.0, score))
        vr.semantic_score = score
        vr.matches_prediction = score >= 0.6

        # Décision de retry
        if not vr.matches_prediction and attempt < max_attempts:
            vr.should_retry = True
            if not vr.retry_strategy and prediction.adapt_strategies:
                idx = min(attempt - 1, len(prediction.adapt_strategies) - 1)
                vr.retry_strategy = prediction.adapt_strategies[idx]

        return vr


class AdaptEngine:
    """Adapte les paramètres d'une action en fonction de la stratégie de retry."""

    def __init__(self, llm_adapt_fn: Optional[Callable] = None):
        """
        Args:
            llm_adapt_fn: async (prompt, action_name, params, strategy, prev_output) → dict {action_name, params}
        """
        self._llm_adapt = llm_adapt_fn

    async def adapt(
        self,
        prompt: str,
        action_name: str,
        params: Dict[str, Any],
        strategy: str,
        prev_output: str,
        prediction: OutcomePrediction,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Adapte l'action/params selon la stratégie.
        Retourne (new_action_name, new_params).
        """
        # 1. Si LLM disponible, lui demander l'adaptation
        if self._llm_adapt:
            try:
                result = await self._llm_adapt(prompt, action_name, params, strategy, prev_output)
                if isinstance(result, dict) and result.get("action_name"):
                    return result["action_name"], result.get("params", params)
            except Exception as e:
                _log.debug("LLM adapt failed: %s", e)

        # 2. Adaptation heuristique
        new_params = dict(params)

        if action_name == "web_search":
            query = params.get("query", prompt)
            if "anglais" in strategy.lower() or "english" in strategy.lower():
                # Traduire basiquement (les mots-clés suffisent)
                new_params["query"] = query  # LLM ferait mieux
            elif "reformuler" in strategy.lower():
                # Simplifier: garder les 4 mots les plus longs
                words = sorted(query.split(), key=len, reverse=True)[:4]
                new_params["query"] = " ".join(words)
            elif "contexte" in strategy.lower():
                new_params["query"] = query + " explications détails"

        elif action_name == "play_media":
            query = params.get("query", "")
            if "simplifier" in strategy.lower():
                # Garder les 3 premiers mots significatifs
                words = [w for w in query.split() if len(w) > 2][:3]
                new_params["query"] = " ".join(words)
            elif "officielle" in strategy.lower():
                new_params["query"] = query + " official"
            elif "artiste" in strategy.lower() or "genre" in strategy.lower():
                new_params["query"] = query + " music"

        elif action_name == "run_command":
            if "sudo" in strategy.lower():
                cmd = params.get("cmd", "")
                if not cmd.startswith("sudo "):
                    new_params["cmd"] = f"sudo {cmd}"
            elif "alternative" in strategy.lower():
                # Pas grand-chose à faire sans LLM
                pass

        elif action_name == "read_file":
            if "chercher" in strategy.lower():
                path = params.get("path", "")
                name = Path(path).name if path else ""
                if name:
                    return "run_command", {"cmd": f"find / -name '{name}' -type f 2>/dev/null | head -5", "desc": f"chercher {name}"}

        # 3. Fallback vers une autre action
        if prediction.fallback_action and not any(w in strategy.lower() for w in ("reformuler", "simplifier", "corriger")):
            return prediction.fallback_action, prediction.fallback_params or new_params

        return action_name, new_params


class PVALoop:
    """
    Boucle complète Predict → Verify → Adapt.
    S'insère dans le runtime entre classification et réponse finale.
    """

    MAX_ATTEMPTS = 3

    def __init__(
        self,
        predict: PredictEngine,
        verify: SemanticVerifier,
        adapt: AdaptEngine,
    ):
        self.predict = predict
        self.verify = verify
        self.adapt = adapt
        self._total_cycles = 0
        self._total_retries = 0
        self._total_adapted = 0

    async def execute_with_pva(
        self,
        prompt: str,
        action_name: str,
        params: Dict[str, Any],
        execute_fn: Callable,       # async (action_name, params) → (success, output, error)
        max_attempts: int = 0,
        meta_score: Optional[float] = None,  # score EMA du MetaRouter
    ) -> Tuple[bool, str, str, int, OutcomePrediction, VerificationResult]:
        """
        Exécute une action avec la boucle PVA.

        Args:
            meta_score: Score MetaRouter (0.0-1.0) — influence la confiance
                        de prédiction. Score bas = adaptation plus agressive.

        Returns:
            (success, output, error, attempts, prediction, verification)
        """
        if max_attempts <= 0:
            max_attempts = self.MAX_ATTEMPTS
        self._total_cycles += 1

        # ── PREDICT — utilise MetaRouter pour calibrer la confiance ───────
        prediction = self.predict.predict(prompt, action_name, params, meta_score=meta_score)
        _log.info("PVA predict: %s — type=%s, criteria=%s, confidence=%.2f",
                   action_name, prediction.expected_type, prediction.success_criteria,
                   prediction.confidence)

        current_action = action_name
        current_params = params
        last_output = ""
        last_error = ""
        last_verification = VerificationResult()

        for attempt in range(1, max_attempts + 1):
            # ── EXECUTE ──────────────────────────────────────────────────────
            success, output, error = await execute_fn(current_action, current_params)
            last_output = output or ""
            last_error = error or ""

            # ── VERIFY (sémantique + état réel) ─────────────────────────────
            verification = await self.verify.verify(
                prompt, prediction, last_output, success,
                attempt=attempt, max_attempts=max_attempts,
                params=current_params,
            )
            last_verification = verification
            _log.info("PVA verify attempt %d/%d: score=%.2f, match=%s, issues=%s",
                       attempt, max_attempts, verification.semantic_score,
                       verification.matches_prediction, verification.issues[:2])

            # Si le résultat est bon, on sort
            if verification.matches_prediction:
                # Enregistrer le succès
                record = PVARecord(
                    timestamp=time.time(), prompt=prompt, action_name=action_name,
                    prediction=prediction, actual_output=last_output[:500],
                    verification=verification, attempts=attempt, final_success=True,
                )
                self.predict.record(record)
                return True, last_output, "", attempt, prediction, verification

            # Si on ne doit pas retenter, on sort
            if not verification.should_retry:
                break

            # ── ADAPT ────────────────────────────────────────────────────────
            self._total_retries += 1
            _log.info("PVA adapt: strategy='%s'", verification.retry_strategy)
            new_action, new_params = await self.adapt.adapt(
                prompt, current_action, current_params,
                verification.retry_strategy, last_output, prediction,
            )
            if new_action != current_action or new_params != current_params:
                self._total_adapted += 1
                current_action = new_action
                current_params = new_params
                _log.info("PVA adapted → action=%s, params=%s", new_action,
                           {k: str(v)[:50] for k, v in new_params.items()})

        # Toutes les tentatives épuisées
        record = PVARecord(
            timestamp=time.time(), prompt=prompt, action_name=action_name,
            prediction=prediction, actual_output=last_output[:500],
            verification=last_verification, attempts=max_attempts,
            final_success=last_verification.matches_prediction,
        )
        self.predict.record(record)
        return last_verification.matches_prediction, last_output, last_error, max_attempts, prediction, last_verification

    def stats(self) -> Dict[str, Any]:
        return {
            "total_cycles": self._total_cycles,
            "total_retries": self._total_retries,
            "total_adapted": self._total_adapted,
            "retry_rate": self._total_retries / self._total_cycles if self._total_cycles > 0 else 0,
        }
