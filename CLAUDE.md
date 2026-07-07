# Orion — Instructions projet

## Architecture
- Monolith FastAPI dans `orion.py` (~16,000+ lignes), chercher par `# ───` headers
- **Noyau** dans `core/` : models.py, mission_state.py, core_loop.py, task_lifecycle.py, verification.py, action_router.py, tool_policy.py, error_tracker.py, habits.py, security.py, self_improve.py, daily_summary.py
- Agent system dans `agent/` : loop.py, tools.py, tools_hardware.py, tools_3d.py, cognition.py, self_improvement.py, **critic.py, planner.py, recovery.py, projects.py**
- LLM clients dans `llm/` : groq.py, cerebras.py, ollama.py, circuit_breaker.py
- Mémoire dans `memory/` : semantic.py ChromaDB, store.py SQLite, relational.py, profile.py, preferences.py, **procedural.py, errors.py, decisions.py, capabilities.py**
- UI dans `static/app.html` (principale), `static/ui.html` (legacy), **`static/dashboard.html` (mission dashboard)**
- App native WebKit2GTK : `orion_app.py` (lancer avec system python3, pas le venv)

## Boucle Principale (core_loop)
```
observer → comprendre → choisir → agir → vérifier → mémoriser → améliorer
```
- `mission_state.py` : état central persistant (objectif, sous-objectifs, blocage, confiance)
- `task_lifecycle.py` : cycle strict created→planned→running→verifying→done/failed→learned
- `verification.py` : vérification obligatoire post-action (fichier existe? compile? health?)
- `tool_policy.py` : 21 outils avec risque 0-5, approbation, fallback, timeout
- `error_tracker.py` : détection erreurs récurrentes, hypothèses, auto-correction
- `action_router.py` : routage intelligent (répondre/chercher/exécuter/agent/refuser)
- `habits.py` : habitudes automatiques (startup, after_chat, after_error...)
- `security.py` : journal immuable + rollback + mode SAFE
- `self_improve.py` : pipeline strict problème→hypothèse→patch→compile→test→rollback

## Endpoints Noyau (/core/*)
- `/core/mission` — état mission actif
- `/core/dashboard` — métriques complètes boucle principale
- `/core/tasks` — tâches lifecycle actives
- `/core/errors` — patterns d'erreurs récurrentes
- `/core/capabilities` — scores capacité par domaine
- `/core/policies` — politiques outils (risque, approbation)
- `/core/projects` — projets vivants (GET/POST)
- `/core/procedures` — mémoire procédurale (GET/POST)
- `/core/daily` — résumé quotidien
- `/core/improvement_backlog` — file d'amélioration (GET/POST)
- `/core/security_journal` — journal sécurité
- `/core/safe_mode` — bascule mode SAFE (POST)
- `/core/habits` — habitudes actives
- `/core/decisions` — décisions récentes
- `/dashboard` — page HTML dashboard mission

## Règles de dev
- Toujours vérifier syntaxe avant restart : `python3 -m py_compile orion.py`
- Restart service après modif : `systemctl --user restart orion.service`
- Vérifier health après restart : `curl -sf http://127.0.0.1:8000/health | python3 -m json.tool`
- Ne jamais désactiver les boucles cognitives (induction, system_sensor, world_model, dream, prediction)
- Les 9 chat tools sont dans `_CHAT_TOOLS` — ajouter tout nouveau tool là + handler + dispatch
- Tool-calling Groq = chemin principal du chat, fallbacks = classify_intent puis orion.process
- `_store_exchange()` au lieu de `memory.add_exchange()` pour capturer l'apprentissage

## Knowledge base
- `data/knowledge/haptique_project.md` — référence complète projet haptique (PCB, BOM, firmware, 3D)
- `data/knowledge/pcb_design_rules.md` — règles DRC JLCPCB
- `data/knowledge/architecture_reference.md` — projets comparables (Letta, Hermes, Khoj, OpenHands, Screenpipe, Mem0, Zep/Graphiti) + architectures cognitives + patterns self-improvement + multi-model routing
- Tous indexés dans ChromaDB, cherchables par semantic search

## Cristallisation (seuils corrigés juin 2026)
- Seuil : confidence >= 0.85 ET verifications >= 3 (pas de fast-track sans vérification)
- Les hypothèses triviales/tautologiques ne cristallisent plus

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
- `python3 -m pytest tests/regression_tests.py -v` — 36 tests des modules noyau
- `python3 tests/smoke_test.py` — smoke test HTTP de toutes les capacités
- Smoke test rapide : `curl -sf http://127.0.0.1:8000/health`

## Erreurs fréquentes
- `groq_cloud_client is None` → GROQ_API_KEY manquant dans .env
- Model sensor false alarm → vérifier normalisation split(":")[0]
- "bonjour" déclenche un tool → vérifier _tool_sys "Tool SEULEMENT quand ACTION concrète"
- Import `gi` échoue dans le venv → utiliser system python3 pour orion_app.py
