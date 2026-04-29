"""
memory/ — Mémoire persistante d'Orion.

    preferences : PreferencesStore (préférences de style par session)
    profile     : UserProfile (faits utilisateur et adresse de livraison)
    semantic    : SemanticMemory (index vectoriel ChromaDB)
    relational  : RelationalMemory (contexte relationnel)
    store       : ConversationStore (historique SQLite long-terme)
"""
from .preferences import PreferencesStore, PREF_DETECT, PREF_RESET, PREF_LABELS, COMM_STYLE_ONBOARDING_AT, HESITATION_RE, detect_hesitation
from .profile import UserProfile, PROFILE_PATTERNS

__all__ = [
    "PreferencesStore",
    "PREF_DETECT", "PREF_RESET", "PREF_LABELS",
    "COMM_STYLE_ONBOARDING_AT", "HESITATION_RE", "detect_hesitation",
    "UserProfile", "PROFILE_PATTERNS",
]
