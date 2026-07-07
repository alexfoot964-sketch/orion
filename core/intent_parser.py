"""
core/intent_parser.py — Classification d'intention brute.

Comprend la demande sans IA: patterns, mots-clés, heuristiques.
Le Brain utilise ça AVANT de toucher un LLM.

Scoring pondéré: longueur, position, contexte, exclusion greetings.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List


@dataclass(slots=True)
class ParsedIntent:
    """Résultat du parsing d'intention."""
    type: str = "chat"           # chat | code | research | system | analysis | mission
    complexity: float = 0.0      # 0.0 (trivial) → 1.0 (complexe)
    risk: float = 0.0            # 0.0 (safe) → 1.0 (dangereux)
    needs_sources: bool = False
    needs_tools: bool = False
    needs_model: bool = True
    keywords: List[str] = field(default_factory=list)
    language: str = "fr"


# ── Greeting / chat banal — priorité sur tout le reste ──────────────────────

_GREETING_PATTERNS = re.compile(
    r"^(salut|bonjour|bonsoir|hey|hello|hi|coucou|yo|wesh|slt|re|"
    r"comment (ça|tu|vas)|ça va|quoi de neuf|how are you|what'?s up|"
    r"merci|thanks|thank you|ok|oui|non|d'accord|cool|nice|"
    r"bonne nuit|bonne journée|à plus|bye|ciao|au revoir)"
    r"[.!?\s]*$",
    re.IGNORECASE,
)

# Phrases courtes conversationnelles (< 8 mots, pas de verbe d'action technique)
_CASUAL_QUESTION = re.compile(
    r"^(comment (ça|tu) vas?|ça va|tu vas bien|t'es là|"
    r"quoi de neuf|how are you|what'?s up|you there|"
    r"c'est quoi ton nom|quel est ton nom|who are you|"
    r"tu fais quoi|que fais.tu|what do you do)\s*[.!?]*$",
    re.IGNORECASE,
)

# ── Patterns de classification (affinés) ─────────────────────────────────────

# Code — termes très spécifiques, pas ambigus
_CODE_PATTERNS = re.compile(
    r"\b(code|bug|fix|debug|compile|refactor|function|fonction|class|import|"
    r"erreur de syntaxe|exception|traceback|variable|boucle for|boucle while|"
    r"python|javascript|rust|typescript|golang|java\b|"
    r"endpoint|script|module|package|library|framework|"
    r"écrire? (?:du |un |une |le )?(?:code|fonction|script|programme)|write code|"
    r"créer un fichier|create file|"
    r"modifier le code|edit code|patch|pull request|commit|"
    r"écris|programme|algorithm[eé]?|implémente[r]? (?:une?|la|le))\b",
    re.IGNORECASE,
)

# Research — termes de recherche intentionnelle (pas "comment ça va")
_RESEARCH_PATTERNS = re.compile(
    r"\b(cherch[eé]|search for|find info|trouv[eé] des|"
    r"research|explorer? les|documentation sur|"
    r"article|paper|référence|source sur|"
    r"c'est quoi (?:un|une|le|la|les)|qu'est.ce qu[eu]|"
    r"explain (?:how|what|why)|expliqu[eé](?:r| moi| nous)|"
    r"how (?:does|do|to|can)|comment (?:faire|fonctionne|marche|utiliser)|"
    r"pourquoi (?:est|sont|le|la)|why (?:does|is|are))\b",
    re.IGNORECASE,
)

_SYSTEM_PATTERNS = re.compile(
    r"\b(systemctl|restart|service|config(?:ure|uration)|"
    r"install(?:er|ation)?|uninstall|update|upgrade|"
    r"process|kill|stop the|start the|status du|health check|"
    r"monitor(?:er|ing)?|log(?:s|file)?|"
    r"cpu|gpu|vram|disk|réseau|network|"
    r"sudo|chmod|chown|rm\b|mkdir|docker|"
    r"git (?:commit|push|pull|merge|branch|rebase|reset))\b",
    re.IGNORECASE,
)

_ANALYSIS_PATTERNS = re.compile(
    r"\b(analy[sz](?:er?|e)|résumé|summary|summarize|"
    r"rapport|report|statistiqu|stats?\b|"
    r"métriq|metric|performance|benchmark|"
    r"évaluer|evaluat|comparer|compare|diff(?:érence)?|"
    r"tendance|trend|audit(?:er)?)\b",
    re.IGNORECASE,
)

_MISSION_PATTERNS = re.compile(
    r"\b(mission|objectif|objective|plan(?:ifier|ning)?|"
    r"étape|step by step|projet|project|"
    r"tâche|task|goal|but final|"
    r"implémente[r]?|implement|construi[rst]|build|"
    r"déployer|deploy|livrer|deliver|roadmap)\b",
    re.IGNORECASE,
)

_DANGER_PATTERNS = re.compile(
    r"\b(rm\s+-rf|sudo\s+rm|drop\s+table|delete all|supprimer tout|détruire|destroy|"
    r"format(?:er)?|reset\s+--hard|force\s+push|kill\s+-9|shutdown|reboot)\b",
    re.IGNORECASE,
)

_TOOL_PATTERNS = re.compile(
    r"\b(lance|run|exécute|ouvre|open|navigue|browse|envoie|send|"
    r"télécharge|download|upload|scan|crawl|scrape|ping|curl|wget|"
    r"quelle heure|quel(?:le)? (?:date|jour|temp[sé]rature|météo|meteo)|"
    r"prix (?:du|de|des)|cherche|search|joue|mets|play)\b",
    re.IGNORECASE,
)


class IntentParser:
    """Parse une entrée brute en intention structurée.

    Scoring pondéré:
    - Greetings/casual → chat immédiat (bypass)
    - Messages courts sans action → chat
    - Score brut pondéré par densité (matches / mots)
    - Seuil minimum pour sortir de "chat"
    """

    def parse(self, text: str) -> ParsedIntent:
        text_clean = text.strip()
        if not text_clean:
            return ParsedIntent(type="chat")

        intent = ParsedIntent()
        intent.language = self._detect_language(text_clean)

        # ── Fast path: greetings et questions casual ────────────────────
        if _GREETING_PATTERNS.match(text_clean) or _CASUAL_QUESTION.match(text_clean):
            intent.type = "chat"
            intent.complexity = 0.02
            intent.needs_sources = False
            intent.needs_tools = False
            return intent

        word_count = len(text_clean.split())

        # ── Compter les matches par catégorie ───────────────────────────
        raw_scores = {
            "code": len(_CODE_PATTERNS.findall(text_clean)),
            "research": len(_RESEARCH_PATTERNS.findall(text_clean)),
            "system": len(_SYSTEM_PATTERNS.findall(text_clean)),
            "analysis": len(_ANALYSIS_PATTERNS.findall(text_clean)),
            "mission": len(_MISSION_PATTERNS.findall(text_clean)),
        }

        # ── Pondérer par densité (matches / mots) ──────────────────────
        weighted_scores = {}
        for cat, count in raw_scores.items():
            if count == 0:
                weighted_scores[cat] = 0.0
                continue
            density = count / max(word_count, 1)
            # density_boost: 1.0 si >= 0.10 (raisonnable), 0.5 si très faible
            density_boost = 1.0 if density >= 0.10 else 0.5
            weighted_scores[cat] = count * density_boost

        # ── Le type dominant gagne — mais seulement si significatif ─────
        best_type = max(weighted_scores, key=weighted_scores.get)  # type: ignore[arg-type]
        best_weighted = weighted_scores[best_type]

        # Seuil minimum pour sortir de "chat": 0.8
        # Mais 2+ matches dans la même catégorie = toujours significatif
        if best_weighted < 0.8 and raw_scores.get(best_type, 0) < 2:
            intent.type = "chat"
        else:
            intent.type = best_type

        # Messages très courts (< 5 mots) avec un seul match faible → chat
        # SAUF si un verbe d'action (ouvre, lance, envoie...) est détecté
        if word_count < 5 and sum(raw_scores.values()) <= 1:
            if not _TOOL_PATTERNS.search(text_clean):
                intent.type = "chat"

        # ── Escalade tool → system ─────────────────────────────────────
        # Si aucune catégorie forte mais un verbe d'action clair → system
        if intent.type == "chat" and _TOOL_PATTERNS.search(text_clean):
            intent.type = "system"

        # ── Complexité ──────────────────────────────────────────────────
        total_matches = sum(raw_scores.values())
        intent.complexity = min(1.0, (word_count / 80) * 0.4 + (total_matches / 8) * 0.6)

        # ── Risque ──────────────────────────────────────────────────────
        danger_count = len(_DANGER_PATTERNS.findall(text_clean))
        intent.risk = min(1.0, danger_count * 0.3)
        if intent.type == "system":
            intent.risk = min(1.0, intent.risk + 0.2)

        # ── Besoin de sources ───────────────────────────────────────────
        intent.needs_sources = (
            intent.type in ("research", "analysis")
            or (raw_scores["research"] >= 2 and intent.type != "chat")
        )

        # ── Besoin d'outils ─────────────────────────────────────────────
        intent.needs_tools = (
            intent.type in ("system", "code")
            or bool(_TOOL_PATTERNS.search(text_clean))
        )

        # ── Mots-clés ──────────────────────────────────────────────────
        intent.keywords = self._extract_keywords(text_clean, raw_scores)

        return intent

    def _detect_language(self, text: str) -> str:
        fr_markers = len(re.findall(
            r"\b(je|tu|il|nous|vous|est|sont|les|des|une|dans|pour|avec|sur|pas|que|qui)\b",
            text, re.IGNORECASE,
        ))
        en_markers = len(re.findall(
            r"\b(the|is|are|have|has|was|were|been|this|that|with|from|for|not|but)\b",
            text, re.IGNORECASE,
        ))
        return "fr" if fr_markers >= en_markers else "en"

    def _extract_keywords(self, text: str, scores: dict) -> list:
        keywords = []
        for pattern_name, count in sorted(scores.items(), key=lambda x: x[1], reverse=True):
            if count > 0:
                keywords.append(pattern_name)
        for word in text.split():
            clean = word.strip(".,!?:;\"'()[]{}").lower()
            if len(clean) > 4 and clean not in keywords and not clean[0].isdigit():
                if any(c in clean for c in ("_", ".", "/", "::")):
                    keywords.append(clean)
        return keywords[:10]
