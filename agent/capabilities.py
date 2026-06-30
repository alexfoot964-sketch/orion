"""
agent/capabilities.py — Boucle de capacités générique pour Orion.

Objectif:
  percevoir -> comprendre -> décider -> agir -> vérifier -> apprendre

Cette couche reste volontairement légère et déterministe:
elle structure les échanges, influence le style de réponse et expose une
trace exploitable par l'API sans imposer un workflow métier spécifique.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


_QUESTION_HINTS = {
    "quoi", "pourquoi", "comment", "quand", "ou", "où", "qui",
    "quel", "quelle", "quels", "quelles", "est-ce", "peux-tu",
}

# Regex pré-compilée pour les hints d'action — évite les faux positifs par substring
# (ex: "va" dans "travaille", "met" dans "mettre", etc.)
_ACTION_HINTS_RE = re.compile(
    r'\b(' + '|'.join(re.escape(h) for h in sorted(
        {"fais", "faire", "cree", "crée", "genere", "génère", "applique",
         "execute", "exécute", "corrige", "modifie", "ajoute", "supprime",
         "diagnostique", "planifie", "cherche", "trouve",
         "organise", "classe", "telecharge", "télécharge",
         "ouvre", "ouvrir", "lance", "lancer", "demarre", "démarre",
         "ferme", "fermer", "installe", "installer", "envoie", "envoyer",
         "copie", "copier", "colle", "coller", "clique", "cliquer",
         "tape", "taper", "ecris", "écris", "ecrire", "écrire",
         "arrete", "arrête", "stoppe", "stopper",
         "connecte", "connecter", "deconnecte", "déconnecte",
         "prend", "prends", "prendre",
         "affiche", "afficher", "montre", "montrer", "liste", "lister",
         "teste", "tester", "verifie", "vérifie", "verifier", "vérifier",
         "active", "activer", "desactive", "désactive",
         "configure", "configurer", "change", "changer",
         "télécharge", "telecharge",
         "agis", "agir", "demontre", "démontre", "prouve", "montre-moi",
         # verbes de navigation/usage — couvrent "aller sur X", "utilise Y", "accède à Z"
         "aller", "navigue", "naviguer", "accède", "acceder", "accéder",
         "utilise", "utiliser", "emploie", "employer",
         "demarre", "démarrer", "demarrer"},
        key=len, reverse=True  # longer first to avoid partial matches
    )) + r')\b',
    re.IGNORECASE,
)
_ACTION_HINTS = {
    "fais", "faire", "cree", "crée", "genere", "génère", "applique",
    "execute", "exécute", "corrige", "modifie", "ajoute", "supprime",
    "diagnostique", "planifie", "cherche", "trouve",
    "organise", "classe", "telecharge", "télécharge",
    # verbes d'action courants
    "ouvre", "ouvrir", "lance", "lancer", "demarre", "démarre", "demarrer", "démarrer",
    "ferme", "fermer", "installe", "installer", "envoie", "envoyer",
    "copie", "copier", "colle", "coller", "clique", "cliquer",
    "tape", "taper", "ecris", "écris", "ecrire", "écrire",
    "arrete", "arrête", "arreter", "arrêter", "stoppe", "stopper",
    "connecte", "connecter", "deconnecte", "déconnecte",
    "met", "mets", "mettre", "va", "aller", "prend", "prends", "prendre",
    "affiche", "afficher", "montre", "montrer", "liste", "lister",
    "test", "teste", "tester", "verifie", "vérifie", "verifier", "vérifier",
    "active", "activer", "desactive", "désactive", "desactiver", "désactiver",
    "configure", "configurer", "change", "changer",
}
_PLAN_HINTS = {
    "plan", "etapes", "étapes", "procedure", "procédure", "strategie",
    "stratégie", "organise", "structure",
}
_EXPLAIN_HINTS = {
    "explique", "resume", "résume", "decris", "décris",
    "analyse", "compare", "évalue", "evalue", "détaille", "detaille",
}
_MODALITY_HINTS = {
    "image": ["image", "photo", "capture", "screenshot", "visuel"],
    "audio": ["audio", "son", "voix", "micro", "bruit"],
    "file": ["fichier", "document", "pdf", "docx", "xlsx", "pptx", "piece jointe", "pièce jointe"],
    "code": ["code", "script", "fonction", "bug", "erreur", "stacktrace"],
    "url": ["http://", "https://", "url", "site", "lien"],
}
_RISK_HINTS = {
    "credentials": ["mot de passe", "password", "token", "api key", "cle privee", "clé privée", "secret"],
    "destructive": ["supprime", "efface", "detruit", "détruit", "format", "reset", "drop"],
    "system": ["sudo", "root", "systeme", "système", "service", "daemon", "desktop", "shell"],
    "financial": ["payer", "acheter", "commande", "virement", "crypto", "wallet"],
}
_CONSTRAINT_PATTERNS = [
    re.compile(r"\bsans\s+([^,.;\n]{2,60})", re.IGNORECASE),
    re.compile(r"\bavec\s+([^,.;\n]{2,60})", re.IGNORECASE),
    re.compile(r"\bavant\s+([^,.;\n]{2,60})", re.IGNORECASE),
    re.compile(r"\bmaximum\s+([^,.;\n]{1,40})", re.IGNORECASE),
    re.compile(r"\bmax\s+([^,.;\n]{1,40})", re.IGNORECASE),
    re.compile(r"\blimite(?:e|es)?\s*[:=]?\s*([^,.;\n]{1,60})", re.IGNORECASE),
    re.compile(r"\bil faut\s+([^,.;\n]{2,80})", re.IGNORECASE),
    re.compile(r"\bne\s+pas\s+([^,.;\n]{2,60})", re.IGNORECASE),
]
_STOPWORDS = {
    "alors", "avec", "avoir", "cette", "cela", "comme", "dans", "depuis",
    "donc", "elle", "elles", "entre", "faire", "leurs", "mais", "meme",
    "même", "moins", "nous", "pour", "plus", "sans", "sera", "sont",
    "sous", "sur", "tout", "tous", "tres", "très", "une", "vous",
    "peux", "peut", "doit", "faut", "quoi", "quand", "comment",
}
_AMBIGUOUS_PROMPT_RE = re.compile(
    r"^\s*(fais(?:-le)?|applique(?:-le)?|continue|vas-y|ok|d'accord|ça|cela|ceci|tout ca|tout ça)\s*[.!?]*\s*$",
    re.IGNORECASE,
)
_KW_TOKEN_RE    = re.compile(r"[a-zA-Z0-9_+-]{4,}")
_WORD_UNICODE_RE = re.compile(r"\w+", re.UNICODE)
_LIST_MARKER_RE  = re.compile(r"(^|\n)\s*(\d+\.\s+|- )")


def _normalize_text(text: str) -> str:
    norm = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in norm if unicodedata.category(c) != "Mn")


def _dedupe_keep_order(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        clean = str(item).strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def _extract_keywords(text: str, limit: int = 8) -> List[str]:
    words = _KW_TOKEN_RE.findall(text)
    out: List[str] = []
    for word in words:
        norm = _normalize_text(word)
        if norm in _STOPWORDS:
            continue
        out.append(word[:40])
        if len(_dedupe_keep_order(out)) >= limit:
            break
    return _dedupe_keep_order(out)[:limit]


@dataclass
class CapabilityObservation:
    prompt_chars: int
    prompt_words: int
    prompt_kind: str
    modalities: List[str] = field(default_factory=list)
    intents: List[str] = field(default_factory=list)
    risk_flags: List[str] = field(default_factory=list)
    signals: List[str] = field(default_factory=list)
    attachments: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CapabilityUnderstanding:
    distilled_goal: str
    entities: List[str] = field(default_factory=list)
    constraints: List[str] = field(default_factory=list)
    missing_information: List[str] = field(default_factory=list)
    complexity: str = "low"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CapabilityDecision:
    mode: str
    response_style: str
    preferred_model_key: str
    should_use_memory: bool
    should_verify: bool
    should_learn: bool
    can_act_via_agent: bool
    justification: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CapabilityVerification:
    status: str
    checks: List[str] = field(default_factory=list)
    issues: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CapabilityTrace:
    session_id: str
    prompt_excerpt: str
    observation: CapabilityObservation
    understanding: CapabilityUnderstanding
    decision: CapabilityDecision
    context: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "prompt_excerpt": self.prompt_excerpt,
            "observation": self.observation.to_dict(),
            "understanding": self.understanding.to_dict(),
            "decision": self.decision.to_dict(),
            "context": dict(self.context),
        }


class CapabilityCycle:
    """Analyse déterministe d'une requête avant génération/exécution."""

    def observe(
        self,
        prompt: str,
        *,
        explicit_modalities: Optional[List[str]] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> CapabilityObservation:
        clean = prompt.strip()
        norm = _normalize_text(clean)
        words = _WORD_UNICODE_RE.findall(clean)
        context = context or {}

        modalities = ["text"]
        for modality, hints in _MODALITY_HINTS.items():
            if any(hint in norm for hint in hints):
                modalities.append(modality)
        for modality in explicit_modalities or []:
            clean_mod = str(modality).strip().lower()
            if clean_mod:
                modalities.append(clean_mod)

        intents: List[str] = []
        if clean.endswith("?") or any(norm.startswith(h) for h in _QUESTION_HINTS):
            intents.append("ask")
        if _ACTION_HINTS_RE.search(norm):
            intents.append("execute")
        if any(re.search(r'(?<!\w)' + re.escape(h) + r'(?!\w)', norm) for h in _PLAN_HINTS):
            intents.append("plan")
        if any(re.search(r'(?<!\w)' + re.escape(h) + r'(?!\w)', norm) for h in _EXPLAIN_HINTS):
            intents.append("explain")
        if re.search(r'(?<!\w)compare(?!\w)', norm):
            intents.append("compare")
        if re.search(r'(?<!\w)(analyse|diagnost)', norm):
            intents.append("diagnose")
        if not intents:
            intents.append("respond")

        if "execute" in intents:
            prompt_kind = "action"
        elif "ask" in intents:
            prompt_kind = "question"
        else:
            prompt_kind = "statement"

        risk_flags: List[str] = []
        for flag, hints in _RISK_HINTS.items():
            if any(re.search(r'(?<!\w)' + re.escape(h) + r'(?!\w)', norm) for h in hints):
                risk_flags.append(flag)

        signals: List[str] = []
        attachments: List[str] = []
        if len(clean) <= 40:
            signals.append("short_prompt")
        if len(words) >= 40 or len(intents) >= 3:
            signals.append("multi_factor")
        if "image" in modalities or "file" in modalities or "audio" in modalities:
            signals.append("multi_modal")
        if risk_flags:
            signals.append("sensitive")
        if _AMBIGUOUS_PROMPT_RE.match(clean):
            signals.append("ambiguous")
        if context.get("has_image"):
            attachments.append("image")
            signals.append("attached_image")
        if context.get("has_audio"):
            attachments.append("audio")
            signals.append("attached_audio")
        if context.get("has_file"):
            attachments.append("file")
            signals.append("attached_file")
        if context.get("source"):
            attachments.append(str(context.get("source"))[:40])

        return CapabilityObservation(
            prompt_chars=len(clean),
            prompt_words=len(words),
            prompt_kind=prompt_kind,
            modalities=_dedupe_keep_order(modalities),
            intents=_dedupe_keep_order(intents),
            risk_flags=_dedupe_keep_order(risk_flags),
            signals=_dedupe_keep_order(signals),
            attachments=_dedupe_keep_order(attachments),
        )

    def understand(self, prompt: str, observation: CapabilityObservation) -> CapabilityUnderstanding:
        clean = prompt.strip()
        first_sentence = re.split(r"[.!?\n]", clean, maxsplit=1)[0].strip()
        distilled_goal = first_sentence[:220] if first_sentence else clean[:220]

        constraints: List[str] = []
        for pattern in _CONSTRAINT_PATTERNS:
            for match in pattern.findall(clean):
                value = str(match).strip(" :;,.")
                if value:
                    constraints.append(value[:80])

        entities = _extract_keywords(clean, limit=8)

        missing_information: List[str] = []
        if "ambiguous" in observation.signals:
            missing_information.append("objectif exact")
        if (
            "multi_modal" in observation.signals
            and "image" in observation.modalities
            and "image" not in observation.attachments
            and "photo" not in _normalize_text(clean)
        ):
            missing_information.append("support exact à analyser")

        complexity = "low"
        if (
            observation.prompt_words >= 18
            or len(observation.intents) >= 2
            or len(constraints) >= 2
            or "multi_modal" in observation.signals
        ):
            complexity = "medium"
        if (
            observation.prompt_words >= 45
            or len(observation.risk_flags) >= 2
            or ("execute" in observation.intents and "plan" in observation.intents)
            or len(missing_information) >= 2
        ):
            complexity = "high"

        return CapabilityUnderstanding(
            distilled_goal=distilled_goal or clean[:220],
            entities=entities,
            constraints=_dedupe_keep_order(constraints)[:6],
            missing_information=_dedupe_keep_order(missing_information)[:4],
            complexity=complexity,
        )

    def decide(
        self,
        prompt: str,
        observation: CapabilityObservation,
        understanding: CapabilityUnderstanding,
        *,
        allow_actions: bool = False,
        allow_agent: bool = False,
        mode_hint: str = "auto",
    ) -> CapabilityDecision:
        forced_mode = (mode_hint or "auto").strip().lower()
        if forced_mode not in {"auto", "respond", "clarify", "plan", "act"}:
            forced_mode = "auto"

        mode = "respond"
        style = "direct"
        preferred_model_key = "general"
        justification = "Réponse directe suffisante."

        if forced_mode != "auto":
            mode = forced_mode
        elif understanding.missing_information:
            mode = "clarify"
        elif observation.prompt_kind == "action" and allow_actions and allow_agent:
            mode = "act"
        elif "plan" in observation.intents:
            mode = "plan"

        if mode == "clarify":
            style = "question"
            preferred_model_key = "reasoning"
            justification = "Des informations critiques manquent pour répondre proprement."
        elif mode == "plan":
            style = "step_by_step"
            preferred_model_key = "reasoning"
            justification = "La demande gagne en qualité si elle est structurée en étapes."
        elif mode == "act":
            style = "execution"
            preferred_model_key = "reasoning"
            justification = "La demande vise une action explicite et peut être déléguée à l'agent."

        return CapabilityDecision(
            mode=mode,
            response_style=style,
            preferred_model_key=preferred_model_key,
            should_use_memory=understanding.complexity in {"medium", "high"} or "diagnose" in observation.intents,
            should_verify=mode in {"clarify", "plan", "act"} or understanding.complexity != "low",
            should_learn=True,
            can_act_via_agent=(mode == "act" and allow_actions and allow_agent),
            justification=justification,
        )

    def analyze(
        self,
        session_id: str,
        prompt: str,
        *,
        allow_actions: bool = False,
        allow_agent: bool = False,
        mode_hint: str = "auto",
        explicit_modalities: Optional[List[str]] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> CapabilityTrace:
        observation = self.observe(
            prompt,
            explicit_modalities=explicit_modalities,
            context=context,
        )
        understanding = self.understand(prompt, observation)
        decision = self.decide(
            prompt,
            observation,
            understanding,
            allow_actions=allow_actions,
            allow_agent=allow_agent,
            mode_hint=mode_hint,
        )
        return CapabilityTrace(
            session_id=session_id[:256],
            prompt_excerpt=prompt.strip()[:240],
            observation=observation,
            understanding=understanding,
            decision=decision,
            context=dict(context or {}),
        )

    def prompt_block(self, trace: CapabilityTrace) -> str:
        obs = trace.observation
        under = trace.understanding
        decision = trace.decision
        lines = [
            "[BOUCLE_CAPACITE]",
            f"Perception: kind={obs.prompt_kind}; modalities={','.join(obs.modalities[:4])}; intents={','.join(obs.intents[:4])}",
            f"Compréhension: goal={under.distilled_goal[:180]}",
        ]
        if obs.attachments:
            lines.append("Entrées: " + ", ".join(obs.attachments[:4]))
        if under.entities:
            lines.append("Repères: " + ", ".join(under.entities[:6]))
        if under.constraints:
            lines.append("Contraintes: " + " | ".join(under.constraints[:4]))
        if decision.mode == "clarify":
            lines.append("Décision: poser une seule question de clarification utile avant toute réponse finale.")
        elif decision.mode == "plan":
            lines.append("Décision: répondre en étapes numérotées, concrètes et vérifiables.")
        elif decision.mode == "act":
            lines.append("Décision: préparer une exécution agent ou, si tu ne peux pas agir ici, fournir un plan d'action direct.")
        else:
            lines.append("Décision: répondre directement, sans détour.")
        return "\n".join(lines)

    def clarification_question(self, trace: CapabilityTrace) -> str:
        missing = trace.understanding.missing_information
        if not missing:
            return "Quel résultat exact veux-tu obtenir ?"
        target = missing[0]
        if target == "objectif exact":
            return "Quel est l'objectif exact que tu veux atteindre ?"
        if target == "résultat attendu":
            return "Quel résultat concret attends-tu de cette action ?"
        if target == "objet ciblé":
            return "Sur quel élément précis veux-tu que j'agisse ?"
        if target == "support exact à analyser":
            return "Quel support veux-tu que j'analyse exactement ?"
        return f"Quelle précision peux-tu donner sur {target} ?"

    def verify_output(self, prompt: str, reply: str, trace: CapabilityTrace) -> CapabilityVerification:
        checks: List[str] = []
        issues: List[str] = []
        clean = reply.strip()

        checks.append("reply_non_empty")
        if not clean:
            issues.append("empty_reply")

        checks.append("reply_not_error_stub")
        if clean.lower() in {"...", "erreur", "error", "pas de réponse"}:
            issues.append("degraded_reply")

        mode = trace.decision.mode
        if mode == "clarify":
            checks.append("clarifying_question_shape")
            if "?" not in clean:
                issues.append("missing_question_mark")
        elif mode in {"plan", "act"}:
            checks.append("structured_steps")
            if not _LIST_MARKER_RE.search(clean):
                issues.append("missing_structure")

        status = "ok"
        if any(issue in {"empty_reply", "degraded_reply"} for issue in issues):
            status = "retry"
        elif issues:
            status = "weak"

        return CapabilityVerification(status=status, checks=checks, issues=issues)
