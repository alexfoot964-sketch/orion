#!/usr/bin/env python3
"""ORION v2.2 - Session persistante + préférences + health par session"""
import json, httpx, uvicorn, signal, sys
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import Optional, Dict, List

ROOT = Path.home() / "Orion"
DATA = ROOT / "data"
MEMORY_DIR = DATA / "memory"
JOURNAL_DIR = DATA / "journal"

CONV_PATH = MEMORY_DIR / "conversations.jsonl"
DECISIONS_PATH = JOURNAL_DIR / "decisions.jsonl"
PREFS_PATH = MEMORY_DIR / "preferences.json"
KILL_SWITCH = DATA / "kill.switch"

# Créer dossiers
MEMORY_DIR.mkdir(parents=True, exist_ok=True)
JOURNAL_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Orion v2.2")
state = {"mode": "healthy", "version": "2.2"}

class Msg(BaseModel):
    session_id: str
    prompt: str

class PreferencesStore:
    """Gestion des préférences par session"""
    def __init__(self):
        self.prefs: Dict[str, Dict] = {}
        self._load()
    
    def _load(self):
        if PREFS_PATH.exists():
            try:
                self.prefs = json.loads(PREFS_PATH.read_text())
            except:
                self.prefs = {}
    
    def _save(self):
        PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        PREFS_PATH.write_text(json.dumps(self.prefs, indent=2))
    
    def get(self, session_id: str) -> Dict:
        return self.prefs.get(session_id, {})
    
    def update(self, session_id: str, key: str, value):
        if session_id not in self.prefs:
            self.prefs[session_id] = {}
        self.prefs[session_id][key] = value
        self._save()
    
    def detect_and_update(self, session_id: str, user_text: str):
        """Détecte automatiquement les préférences dans le texte"""
        lower = user_text.lower()
        if "court" in lower or "bref" in lower or "concis" in lower:
            self.update(session_id, "style", "short")
        if "poli" in lower and ("pas" in lower or "sans" in lower):
            self.update(session_id, "no_politeness", True)

prefs_store = PreferencesStore()

class ConversationMemory:
    """Mémoire conversationnelle avec résumé"""
    def __init__(self, keep_last: int = 6):
        self.keep_last = keep_last
        self.sessions: Dict[str, List[Dict]] = {}
    
    def add_exchange(self, session_id: str, user: str, assistant: str, status: str = "final"):
        if session_id not in self.sessions:
            self.sessions[session_id] = []
        
        ex = {
            "timestamp": datetime.utcnow().isoformat(),
            "user": user,
            "assistant": assistant,
            "status": status
        }
        self.sessions[session_id].append(ex)
        
        # Garder seulement les N derniers
        if len(self.sessions[session_id]) > self.keep_last:
            self.sessions[session_id] = self.sessions[session_id][-self.keep_last:]
        
        # Persister
        self._save_exchange(session_id, ex)
    
    def _save_exchange(self, session_id: str, ex: Dict):
        with open(CONV_PATH, "a") as f:
            record = {"session_id": session_id, **ex}
            f.write(json.dumps(record) + "\n")
    
    def _load_session(self, session_id: str):
        if not CONV_PATH.exists():
            return
        exchanges = []
        with open(CONV_PATH, "r") as f:
            for line in f:
                try:
                    rec = json.loads(line.strip())
                    if rec.get("session_id") == session_id and rec.get("status") != "pending":
                        exchanges.append({
                            "timestamp": rec["timestamp"],
                            "user": rec["user"],
                            "assistant": rec["assistant"],
                            "status": rec.get("status", "final")
                        })
                except:
                    continue
        if exchanges:
            self.sessions[session_id] = exchanges[-self.keep_last:]
    
    def get_summary(self, session_id: str) -> str:
        """Résumé condensé pour injection"""
        if session_id not in self.sessions:
            self._load_session(session_id)
        
        if session_id not in self.sessions or not self.sessions[session_id]:
            return "Nouvelle conversation."
        
        exs = self.sessions[session_id]
        lines = []
        for ex in exs[-3:]:  # 3 derniers seulement
            u, a = ex["user"], ex["assistant"]
            lines.append(f"- U: {u[:120]}")
            lines.append(f"- A: {a[:120]}")
        return "\n".join(lines)
    
    def count_session(self, session_id: str) -> int:
        if session_id not in self.sessions:
            self._load_session(session_id)
        return len(self.sessions.get(session_id, []))

memory = ConversationMemory()

def format_prefs(session_id: str) -> str:
    """Formatte les préférences pour injection"""
    prefs = prefs_store.get(session_id)
    if not prefs:
        return ""
    
    prefs_lines = []
    if prefs.get("style") == "short":
        prefs_lines.append("- Réponses: courtes (1-3 phrases).")
    if prefs.get("no_politeness"):
        prefs_lines.append("- Pas de formules de politesse.")
    
    return "\n".join(prefs_lines) if prefs_lines else ""

def build_context(session_id: str) -> str:
    """Construit le contexte pour injection"""
    prefs_txt = format_prefs(session_id)
    summary = memory.get_summary(session_id)
    
    return f"""CONTEXTE (mémoire):
Préférences:
{prefs_txt}

Résumé récent:
{summary}
"""

SYSTEM_PROMPT = """Tu es Orion, orchestrateur d'intelligences artificielles.

Rôle: Coordonner plusieurs modèles IA, tracer tes décisions, rester sous contrôle humain absolu (Oracle).

{context}

Oracle: """

async def ask_ollama(session_id: str, prompt: str) -> str:
    context = build_context(session_id)
    full_prompt = SYSTEM_PROMPT.format(context=context) + prompt
    
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post("http://127.0.0.1:11434/api/generate",
                json={"model": "llama3.2:3b", "prompt": full_prompt, "stream": False})
            r.raise_for_status()
            return r.json().get("response", "Erreur")
    except Exception as e:
        raise HTTPException(502, f"Ollama: {e}")

@app.get("/health")
def health(session_id: Optional[str] = Query(None)):
    """Health check avec stats par session si fourni"""
    ollama_ok = True
    try:
        with httpx.Client(timeout=2) as c:
            c.get("http://127.0.0.1:11434/api/tags")
    except:
        ollama_ok = False
    
    total_exchanges_session = 0
    if session_id:
        total_exchanges_session = memory.count_session(session_id)
    
    total_global = sum(len(exs) for exs in memory.sessions.values())
    
    return {
        "status": state["mode"],
        "version": state["version"],
        "ollama": ollama_ok,
        "kill_switch": KILL_SWITCH.exists(),
        "memory": {
            "enabled": True,
            "sessions_in_ram": len(memory.sessions),
            "total_exchanges_global_ram": total_global,
            "session_id": session_id,
            "total_exchanges_session": total_exchanges_session
        }
    }

def log_decision(data: dict):
    data["timestamp"] = datetime.utcnow().isoformat()
    with open(DECISIONS_PATH, "a") as f:
        f.write(json.dumps(data) + "\n")

@app.post("/chat")
async def chat(m: Msg):
    """Chat avec mémoire + préférences"""
    if not m.session_id:
        raise HTTPException(400, "session_id requis")
    
    # Détecter préférences
    prefs_store.detect_and_update(m.session_id, m.prompt)
    
    # Log pending
    memory.add_exchange(m.session_id, m.prompt, "", "pending")
    
    # Appel LLM
    reply = await ask_ollama(m.session_id, m.prompt)
    
    # Sauvegarder final
    memory.add_exchange(m.session_id, m.prompt, reply, "final")
    
    log_decision({
        "type": "chat",
        "session_id": m.session_id,
        "prompt": m.prompt[:100]
    })
    
    return {"session_id": m.session_id, "reply": reply}

@app.get("/ui", response_class=HTMLResponse)
def ui():
    return """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Orion v2.2</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:monospace;background:#000;color:#0f0;padding:20px}
.container{max-width:900px;margin:0 auto}
h1{text-align:center;font-size:48px;text-shadow:0 0 10px #0f0;margin-bottom:20px}
.status{background:#001100;border:2px solid #0f0;padding:15px;margin-bottom:20px;text-align:center;font-size:12px}
.chat{background:#001100;border:2px solid #0f0;height:500px;overflow-y:auto;padding:20px;margin-bottom:15px}
.msg{margin:10px 0;padding:10px;border-left:3px solid #0f0}
.oracle{color:#0ff}
.orion{color:#0f0}
input{width:100%;padding:15px;background:#001100;border:2px solid #0f0;color:#0f0;font-family:monospace;font-size:16px;margin-bottom:10px}
button{width:100%;padding:15px;background:#0f0;border:none;color:#000;font-weight:bold;cursor:pointer;font-size:16px;margin-bottom:5px}
button:hover{background:#0d0}
.btn-secondary{background:#004400;color:#0f0;border:2px solid #0f0}
</style></head><body>
<div class="container">
<h1>⬢ ORION v2.2 ⬢</h1>
<div class="status" id="s">Init...</div>
<div class="chat" id="c"><div style="text-align:center;padding:100px 0;opacity:0.5">[ SESSION PERSISTANTE ]</div></div>
<input id="i" placeholder="Oracle:" autofocus/>
<button onclick="send()">▶ ENVOYER</button>
<button class="btn-secondary" onclick="newSession()">🔄 NOUVELLE SESSION</button>
</div>
<script>
let SID=localStorage.getItem("orion_sid");
if(!SID){SID="session_"+Date.now();localStorage.setItem("orion_sid",SID);}
function newSession(){SID="session_"+Date.now();localStorage.setItem("orion_sid",SID);location.reload();}
async function updateStatus(){
try{
const r=await fetch("/health?session_id="+encodeURIComponent(SID));
const d=await r.json();
const m=d.memory||{};
document.getElementById("s").innerHTML="[ v"+d.version+" ] [ OLLAMA: "+(d.ollama?"✓":"✗")+" ] [ SESSION: "+m.total_exchanges_session+" échanges ]";
}catch(e){document.getElementById("s").textContent="[ ERROR ]"}}
async function send(){
const i=document.getElementById("i"),t=i.value.trim();
if(!t)return;
add("ORACLE: "+t,"oracle");
i.value="";
try{
const r=await fetch("/chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({session_id:SID,prompt:t})});
const d=await r.json();
add("ORION: "+d.reply,"orion");
updateStatus();
}catch(e){add("ERROR: "+e.message,"orion")}}
function add(txt,role){
const c=document.getElementById("c");
if(c.children[0].style.textAlign==="center")c.innerHTML="";
const m=document.createElement("div");
m.className="msg "+role;
m.textContent=txt;
c.appendChild(m);
c.scrollTop=c.scrollHeight;}
document.getElementById("i").addEventListener("keypress",e=>{if(e.key==="Enter")send()});
updateStatus();
setInterval(updateStatus,5000);
</script></body></html>"""

if __name__ == "__main__":
    print("🚀 ORION v2.2")
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="error")
