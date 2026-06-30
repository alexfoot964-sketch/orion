# Orion — Instructions projet

## Architecture
- Monolith FastAPI dans `orion.py` (~15,400+ lignes), chercher par `# ───` headers
- Agent system dans `agent/` (loop.py, tools.py, tools_hardware.py, tools_3d.py, cognition.py, self_improvement.py)
- LLM clients dans `llm/` (groq.py, cerebras.py, ollama.py, circuit_breaker.py)
- Mémoire dans `memory/` (semantic.py ChromaDB, store.py SQLite, relational.py, profile.py, preferences.py)
- UI dans `static/app.html` (principale), `static/ui.html` (legacy)
- App native WebKit2GTK : `orion_app.py` (lancer avec system python3, pas le venv)

## Règles de dev
- Toujours vérifier syntaxe avant restart : `python3 -m py_compile orion.py`
- Restart service après modif : `systemctl --user restart orion.service`
- Vérifier health après restart : `curl -sf http://127.0.0.1:8000/health | python3 -m json.tool`
- Ne jamais désactiver les boucles cognitives (induction, system_sensor, world_model, dream, prediction)
- Les 9 chat tools sont dans `_CHAT_TOOLS` — ajouter tout nouveau tool là + handler + dispatch
- Tool-calling Groq = chemin principal du chat, fallbacks = classify_intent puis orion.process
- `_store_exchange()` au lieu de `memory.add_exchange()` pour capturer l'apprentissage

## Pipeline apprentissage (ne pas casser)
```
échange → _store_exchange → _post_exchange_learn → learned_facts.json + ChromaDB
observations (deque RAM) → _induction_loop → hypothèses + prédictions
hypothèses haute confiance → _crystallize_hypotheses → crystal_facts.jsonl + world.json
IdentityStore → self_notes → injectées comme "Repères:" dans prompts
```

## Modèles Ollama
- "orion" et "orion:latest" sont le même modèle — normaliser avec `.split(":")[0]`
- Config dans `orion_config.json` (9 slots)

## Sécurité
- ORION_KEY requis pour toutes les routes
- Shell blacklist dans le code — ne pas la contourner
- `.env` contient les secrets — ne jamais le commiter

## Tests
- `python3 -m pytest tests/ -x` depuis le dossier Orion
- Smoke test rapide : `curl -sf http://127.0.0.1:8000/health`

## Erreurs fréquentes
- `groq_cloud_client is None` → GROQ_API_KEY manquant dans .env
- Model sensor false alarm → vérifier normalisation split(":")[0]
- "bonjour" déclenche un tool → vérifier _tool_sys "Tool SEULEMENT quand ACTION concrète"
- Import `gi` échoue dans le venv → utiliser system python3 pour orion_app.py
