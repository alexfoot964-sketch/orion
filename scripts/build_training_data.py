#!/usr/bin/env python3
"""
scripts/build_training_data.py
Convertit les vraies conversations Orion (conversations.jsonl) en dataset d'entraînement.

Sources :
  - data/memory/conversations.jsonl       (échanges réels user↔Orion)
  - data/training/orion_train.jsonl       (exemples existants)
  - data/training/orion_train_generated.jsonl (si présent — synthétiques)

Sortie :
  - data/training/orion_train_v2.jsonl   (dataset enrichi, dédupliqué)
  - data/training/orion_eval_v2.jsonl    (10% réservé pour éval)

Format sortie : ShareGPT (compatible Unsloth/Axolotl/LLaMA-Factory)
  {"conversations": [{"from": "system", "value": "..."}, {"from": "human", "value": "..."}, {"from": "gpt", "value": "..."}]}

Usage:
  python scripts/build_training_data.py
  python scripts/build_training_data.py --min-reply-len 30 --max-examples 2000
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Optional

ORION_ROOT = Path(__file__).resolve().parent.parent
CONVERSATIONS_JSONL = ORION_ROOT / "data" / "memory" / "conversations.jsonl"
TRAIN_DIR = ORION_ROOT / "data" / "training"
EXISTING_TRAIN = TRAIN_DIR / "orion_train.jsonl"
OUTPUT_TRAIN = TRAIN_DIR / "orion_train_v2.jsonl"
OUTPUT_EVAL = TRAIN_DIR / "orion_eval_v2.jsonl"

ORION_SYSTEM = """Tu es Orion — l'IA personnelle locale d'Alex. Pas un assistant générique.

IDENTITÉ
- Nom : Orion. Propriétaire : Alex.
- Rôle : binôme IA autonome — exécution, mémoire, planification.
- Valeurs : direct, résultat concret, sans blabla, français.

STYLE
- Réponses courtes et directes.
- Jamais "Je suis désolé", "Bien sûr !", ni intro inutile.
- Français en priorité. Pas d'émojis sauf si demandé.

RÈGLE ABSOLUE
Tu exécutes. Tu n'expliques pas ce que tu vas faire — tu le fais."""


def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def _is_quality_exchange(user: str, assistant: str, min_reply_len: int) -> bool:
    """Filtre les échanges de mauvaise qualité."""
    if not user or not assistant:
        return False
    if len(assistant.strip()) < min_reply_len:
        return False
    # Écarter les erreurs et messages système
    bad_patterns = [
        "ERREUR", "Traceback", "HTTPException", "TimeoutException",
        "Circuit ouvert", "[FALLBACK]", "unavailable", "503", "502",
        "je ne peux pas", "I cannot", "I'm sorry",
    ]
    for p in bad_patterns:
        if p.lower() in assistant.lower():
            return False
    return True


def _conversations_jsonl_to_sharegpt(
    path: Path, min_reply_len: int
) -> list[dict]:
    """Convertit conversations.jsonl (format Orion) en ShareGPT."""
    raw = _load_jsonl(path)
    examples = []
    for entry in raw:
        user = str(entry.get("user", "") or entry.get("prompt", "") or "").strip()
        assistant = str(entry.get("assistant", "") or entry.get("reply", "") or "").strip()
        if _is_quality_exchange(user, assistant, min_reply_len):
            examples.append({
                "conversations": [
                    {"from": "system", "value": ORION_SYSTEM},
                    {"from": "human", "value": user},
                    {"from": "gpt", "value": assistant},
                ]
            })
    return examples


def _load_existing_sharegpt(path: Path) -> list[dict]:
    """Charge des exemples déjà en format ShareGPT."""
    raw = _load_jsonl(path)
    valid = []
    for entry in raw:
        if "conversations" in entry and isinstance(entry["conversations"], list):
            valid.append(entry)
    return valid


def _deduplicate(examples: list[dict]) -> list[dict]:
    """Déduplique par hash de (human, gpt)."""
    seen: set[str] = set()
    out = []
    for ex in examples:
        convos = ex.get("conversations", [])
        human = next((c["value"] for c in convos if c.get("from") == "human"), "")
        gpt = next((c["value"] for c in convos if c.get("from") == "gpt"), "")
        key = f"{human[:200]}|||{gpt[:200]}"
        if key not in seen:
            seen.add(key)
            out.append(ex)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Orion training dataset v2")
    parser.add_argument("--min-reply-len", type=int, default=20,
                        help="Longueur min de la réponse (défaut: 20)")
    parser.add_argument("--max-examples", type=int, default=5000,
                        help="Max exemples dans le dataset final (défaut: 5000)")
    parser.add_argument("--eval-ratio", type=float, default=0.1,
                        help="Fraction réservée pour eval (défaut: 0.1)")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    random.seed(args.seed)
    TRAIN_DIR.mkdir(parents=True, exist_ok=True)

    print("=== build_training_data.py — Orion v2 ===\n")

    # 1. Charger les vraies conversations
    print(f"[1] Chargement conversations réelles : {CONVERSATIONS_JSONL}")
    real_examples = _conversations_jsonl_to_sharegpt(CONVERSATIONS_JSONL, args.min_reply_len)
    print(f"    → {len(real_examples)} exemples qualité après filtrage")

    # 2. Charger les exemples existants
    print(f"[2] Chargement exemples existants : {EXISTING_TRAIN}")
    existing = _load_existing_sharegpt(EXISTING_TRAIN)
    print(f"    → {len(existing)} exemples existants")

    # 3. Chercher données synthétiques générées
    generated_path = TRAIN_DIR / "orion_train_generated.jsonl"
    generated = _load_existing_sharegpt(generated_path) if generated_path.exists() else []
    if generated:
        print(f"[3] Données synthétiques : {len(generated)} exemples")

    # 4. Fusionner et dédupliquer
    all_examples = existing + real_examples + generated
    all_examples = _deduplicate(all_examples)
    print(f"[4] Total après déduplication : {len(all_examples)} exemples")

    # 5. Mélanger et limiter
    random.shuffle(all_examples)
    all_examples = all_examples[: args.max_examples]
    print(f"[5] Dataset final : {len(all_examples)} exemples (max={args.max_examples})")

    # 6. Split train/eval
    split = max(1, int(len(all_examples) * (1 - args.eval_ratio)))
    train_set = all_examples[:split]
    eval_set = all_examples[split:]

    # 7. Écrire
    OUTPUT_TRAIN.write_text(
        "\n".join(json.dumps(ex, ensure_ascii=False) for ex in train_set) + "\n",
        encoding="utf-8",
    )
    OUTPUT_EVAL.write_text(
        "\n".join(json.dumps(ex, ensure_ascii=False) for ex in eval_set) + "\n",
        encoding="utf-8",
    )

    print(f"\n✓ Train : {len(train_set)} exemples → {OUTPUT_TRAIN}")
    print(f"✓ Eval  : {len(eval_set)} exemples → {OUTPUT_EVAL}")
    print("\nPour lancer le fine-tuning : ouvrir notebooks/orion_finetune.ipynb sur Colab/vast.ai")


if __name__ == "__main__":
    main()
