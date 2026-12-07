"""Agent HQ - orchestratore visivo di CLI AI locali e cloud.

Avvio:  python server.py   (poi apri http://127.0.0.1:8765)
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from urllib.parse import parse_qs

import auth
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

# ============================ CONFIGURAZIONE ============================
# Cartella del progetto su cui lavoreranno gli agenti (env PROJECT_DIR per cambiarla).
PROJECT_DIR = Path(os.environ.get("PROJECT_DIR", Path(__file__).resolve().parent.parent)).resolve()
# Modello Ollama: env OLLAMA_MODEL, altrimenti il piu' grande installato (`ollama list`).
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "")
# 0.0.0.0 per essere raggiungibile da Tailscale (telefono fuori casa), ma ACCETTA SOLO il PC stesso
# e i dispositivi della tua rete Tailscale (100.64.0.0/10): tutto il resto riceve 403.
HOST, PORT = os.environ.get("HQ_HOST", "127.0.0.1"), 8765
AGENT_TIMEOUT_S = int(os.environ.get("AGENT_TIMEOUT_S", "1800"))
TREE_MAX_FILES = 500
TREE_SKIP = {".git", "node_modules", "dist", "build", "__pycache__", ".venv", "venv",
             ".next", ".firebase", "backup", "public", "android", ".godot", ".import"}
# ========================================================================

AGENTS = ["ollama", "kilo", "codex", "claude", "agy"]
HERE = Path(__file__).resolve().parent
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")

app = FastAPI()
LOCAL_PORT = 8766   # solo sul PC (127.0.0.1), senza password: per l'uso da casa
PUBLIC_PORT = PORT  # raggiunta da Tailscale/Funnel: SEMPRE con login e dispositivo riconosciuto
MOUNT = os.environ.get("HQ_PATH", "/hq")  # percorso pubblico (cookie limitato a questo)


def _port(scope) -> int:
    return (scope.get("server") or (None, 0))[1]


def _ip(req) -> str:
    xff = req.headers.get("x-forwarded-for", "")
    return xff.split(",")[0].strip() or (req.client.host if req.client else "?")


def _is_local(scope, headers, client) -> bool:
    """Visita fatta dal PC stesso: porta locale, oppure localhost/127.0.0.1 diretti (mai dal tunnel, che porta l'host pubblico e X-Forwarded-For)."""
    if _port(scope) == LOCAL_PORT:
        return True
    host = headers.get("host", "").split(":")[0].lower()
    fwd = any(k in headers for k in ("x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host"))
    return host in ("127.0.0.1", "localhost", "[::1]") and not fwd and bool(client) and client.host in ("127.0.0.1", "::1")


def _auth_ok(req) -> str | None:
    """Id del dispositivo riconosciuto (o 'local' sulla porta locale)."""
    if _is_local(req.scope, req.headers, req.client):
        return "local"
    return auth.device_for(req.cookies.get(auth.COOKIE), req.headers.get("user-agent", ""), _ip(req))


def _login_page(err: str = "", code: int = 401):
    return HTMLResponse(auth.LOGIN_HTML.replace("__ERR__", err), status_code=code,
                        headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def gate(request, call_next):
    if request.url.path == "/login" or _auth_ok(request):
        return await call_next(request)
    if request.url.path == "/":
        return _login_page()
    return HTMLResponse("Unauthorized", status_code=401)


@app.post("/login")
async def login(request: Request):
    ip, ua = _ip(request), request.headers.get("user-agent", "")
    if _is_local(request.scope, request.headers, request.client):
        return HTMLResponse("<meta http-equiv=refresh content='0;url=/'>")
    if auth.locked(ip):
        return _login_page("Too many attempts. Try again in 15 minutes.", 429)
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    cookie = auth.login((form.get("password") or [""])[0], ua, ip)
    if not cookie:
        await asyncio.sleep(1.5)
        return _login_page("Incorrect password.")
    resp = HTMLResponse("<meta http-equiv=refresh content='0;url=./'><p>Signing in…</p>")
    resp.set_cookie(auth.COOKIE, cookie, max_age=auth.COOKIE_MAX_AGE, httponly=True, secure=True,
                    samesite="strict", path=MOUNT)
    return resp


@app.get("/api/devices")
async def api_devices(request: Request):
    me = _auth_ok(request)
    return {"me": me, "devices": auth.devices(), "log": auth.recent_log()}


@app.post("/api/devices/revoke")
async def api_revoke(request: Request):
    body = await request.json()
    return {"ok": auth.revoke(str(body.get("id", "")))}


clients: set[WebSocket] = set()

state = {a: {"status": "idle", "bubble": "Idle", "task": "", "mood": ""} for a in AGENTS}
last_output: dict[str, list[str]] = {}
file_locks: dict[str, asyncio.Lock] = {}
locked_by: dict[str, str] = {}  # file -> agente


_ollama_checked = 0.0


def _ollama_models() -> list[tuple[str, int]]:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as r:
            return [(m["name"], m.get("size", 0)) for m in json.load(r).get("models", [])]
    except Exception:
        return []


def detect_ollama_model(start: bool = True) -> str:
    """Modello Ollama da usare. Se il server Ollama non gira lo avvia (nascosto) e aspetta che risponda.
    Preferisce qwen2.5 14b (~15B) per il router, poi il 7b; se il 14b manca lo scarica in background."""
    exe = shutil.which("ollama")
    if not exe:
        return ""
    models = _ollama_models()
    if not models and start:
        try:
            subprocess.Popen([exe, "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=NOWIN)
        except Exception:
            return ""
        for _ in range(20):
            time.sleep(1)
            models = _ollama_models()
            if models:
                break
    if not models:
        return ""
    for pref in ("qwen2.5:14b", "qwen2.5:7b"):
        for name, _ in models:
            if name.startswith(pref):
                return name
    if start and exe:   # il modello da ~15B del router manca: lo scarica in background (una volta), intanto usa il migliore disponibile
        try:
            subprocess.Popen([exe, "pull", "qwen2.5:14b-instruct"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=NOWIN)
        except Exception:
            pass
    return max(models, key=lambda m: m[1])[0]


_power = ""


def power_model() -> str:
    """Modello grosso per quando Ollama e' interpellato davvero: env OLLAMA_POWER_MODEL, altrimenti il piu' grande testuale installato."""
    global _power
    if os.environ.get("OLLAMA_POWER_MODEL"):
        return os.environ["OLLAMA_POWER_MODEL"]
    if _power:
        return _power
    cands = [(n, sz) for n, sz in _ollama_models() if not re.search(r"vl|vision|moondream|embed|llava", n, re.I)]
    _power = max(cands, key=lambda m: m[1])[0] if cands else OLLAMA_MODEL
    return _power


def refresh_ollama() -> str:
    """Rileva di nuovo Ollama se manca (al massimo ogni 20 s), cosi' parte anche se l'app Ollama si apre dopo."""
    global OLLAMA_MODEL, _ollama_checked
    if OLLAMA_MODEL or time.time() - _ollama_checked < 20:
        return OLLAMA_MODEL
    _ollama_checked = time.time()
    OLLAMA_MODEL = detect_ollama_model()
    return OLLAMA_MODEL


def file_tree() -> str:
    """Albero leggero dei soli NOMI dei file (zero contenuto)."""
    files = []
    base = cur_dir()
    for root, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in TREE_SKIP and not d.startswith("."))
        for n in sorted(names):
            files.append(os.path.relpath(os.path.join(root, n), base).replace("\\", "/"))
            if len(files) >= TREE_MAX_FILES:
                return "\n".join(files) + "\n..."
    return "\n".join(files)


def norm_target(t: str | None) -> str:
    """Percorso relativo normalizzato, '' se vuoto o fuori dal progetto."""
    if not t or not isinstance(t, str):
        return ""
    p = (PROJECT_DIR / t.strip().strip("`'\"")).resolve()
    try:
        rel = p.relative_to(PROJECT_DIR)
    except ValueError:
        return ""
    return str(rel).replace("\\", "/") if str(rel) != "." else ""


async def broadcast(msg: dict):
    dead = []
    for ws in clients:
        try:
            await ws.send_text(json.dumps(msg))
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)


async def log(agent: str, text: str, kind: str = "out"):
    await broadcast({"type": "log", "agent": agent, "text": text, "kind": kind})


async def set_state(agent: str, status: str | None = None, bubble: str | None = None, task: str | None = None, mood: str | None = None):
    s = state[agent]
    if mood is not None:
        s["mood"] = mood
    if status is not None:
        s["status"] = status
    if bubble is not None:
        s["bubble"] = bubble[:140]
    if task is not None:
        s["task"] = task[:80]
    await broadcast({"type": "state", "state": state})


async def push_locks():
    await broadcast({"type": "locks", "locks": [{"file": f, "agent": a} for f, a in locked_by.items()]})


# ----------------------------- ROUTER (0 token) -----------------------------
ROUTER_PROMPT = """Sei un router di task di programmazione. Scegli l'agente piu' adatto.
Agenti:
- ollama: domande semplici, spiegazioni, piccoli snippet, nessuna modifica complessa
- kilo: modifiche rapide e mirate su un file, refactor piccoli, CSS/UI
- codex: implementazione di funzioni, bugfix, script, test
- claude: lavori grandi e delicati, architettura, piu' file, ragionamento difficile
- agy: ricerche, analisi, task generici di supporto
File del progetto (solo nomi):
{tree}

Task: {prompt}

Rispondi SOLO con un JSON, senza testo attorno:
{{"agent":"ollama|kilo|codex|claude|agy","target_file":"percorso/relativo o stringa vuota","reason":"max 12 words in English","refined_prompt":"il task riscritto in modo chiaro"}}"""


def heuristic_route(prompt: str) -> dict:
    p = prompt.lower()
    if re.search(r"spiega|cos'?e|perch|domanda|come funziona", p):
        agent = "ollama"
    elif re.search(r"architettur|refactor|piu file|più file|tutto il|ridisegna|migra", p):
        agent = "claude"
    elif re.search(r"bug|errore|test|funzione|implementa|script", p):
        agent = "codex"
    elif re.search(r"css|stile|colore|testo|bottone|ui", p):
        agent = "kilo"
    else:
        agent = "claude"
    m = re.search(r"[\w./-]+\.(?:jsx?|tsx?|py|css|html|json|md|gd|txt|rules)\b", prompt)
    return {"agent": agent, "target_file": m.group(0) if m else "", "reason": "Rule-based routing (Ollama router unavailable)",
            "refined_prompt": prompt}


async def route(prompt: str) -> dict:
    exe = shutil.which("ollama")
    if exe:
        await asyncio.to_thread(refresh_ollama)
    if not exe or not OLLAMA_MODEL:
        return heuristic_route(prompt)
    full = ROUTER_PROMPT.format(tree=file_tree(), prompt=prompt)
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "run", OLLAMA_MODEL, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(full.encode("utf-8")), timeout=180)
        text = ANSI.sub("", out.decode("utf-8", "replace"))
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0))
        if data.get("agent") not in AGENTS:
            raise ValueError("agente sconosciuto")
        data.setdefault("target_file", "")
        data.setdefault("reason", "")
        data["refined_prompt"] = data.get("refined_prompt") or prompt
        return data
    except Exception as e:
        await log("ollama", f"Router failed ({e}). Using rule-based routing.", "err")
        return heuristic_route(prompt)



# ----------------------------- MEMORIA: nome dell'utente e cose da ricordare (per tutti gli agenti o per uno solo) -----------------------------
MEM_FILE = HERE / ".hq_memory.json"
MEM_MAX_NOTES = 60
MEM_PROMPT_CHARS = 1800
_mem_lock = __import__("threading").Lock()


def mem_load() -> dict:
    try:
        d = json.loads(MEM_FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("name", "Luca")          # tutti chiamano l'utente Luca
    notes = d.get("notes")
    d["notes"] = [n for n in notes if isinstance(n, dict) and n.get("text")] if isinstance(notes, list) else []
    return d


def mem_save(d: dict):
    with _mem_lock:
        MEM_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def mem_name() -> str:
    return (mem_load().get("name") or "").strip()


def mem_add(text: str, agent: str = "all") -> dict:
    d = mem_load()
    text = " ".join(str(text).split())[:400]
    agent = agent if agent in AGENTS else "all"
    if not text:
        return d
    if not any(n["text"].lower() == text.lower() and n.get("agent", "all") == agent for n in d["notes"]):
        d["notes"].append({"id": f"{int(time.time() * 1000):x}", "text": text, "agent": agent, "at": int(time.time())})
        d["notes"] = d["notes"][-MEM_MAX_NOTES:]
        mem_save(d)
    return d


def mem_remove(ids: list[str]) -> dict:
    d = mem_load()
    d["notes"] = [n for n in d["notes"] if n.get("id") not in ids]
    mem_save(d)
    return d


def mem_block(agent: str = "") -> str:
    """Testo che precede ogni prompt: nome dell'utente + note da ricordare (quelle per tutti e quelle solo per questo agente)."""
    d = mem_load()
    lines = []
    if d.get("name"):
        lines.append(f"The user's name is {d['name']}. Everyone on the team calls them {d['name']}: address them as {d['name']} when you speak to them.")
    mine = [n["text"] for n in d["notes"] if n.get("agent", "all") in ("all", agent)]
    if mine:
        lines.append("Things you must remember (use them when relevant):")
        keep, size = [], 0
        for t in reversed(mine):          # le piu' recenti per prime, tetto ai caratteri
            size += len(t) + 3
            if size > MEM_PROMPT_CHARS:
                break
            keep.append("- " + t)
        lines += list(reversed(keep))
    return ("[Background about the user. Do not act on it unless it is relevant to the request.]\n" + "\n".join(lines) + "\n[End of background]\n\n") if lines else ""


AG_WORDS = "ollama|kilo|codex|claude|agy"
MEM_ADD_RX = re.compile(r"^\s*/?(?:ricorda(?:ti)?|memorizza|tieni\s+a\s+mente|d['’]ora\s+in\s+poi|segnati|non\s+dimenticare|remember|keep\s+in\s+mind)\b[\s,:;-]*"
                        rf"(?:(?:a|per|to|for)\s+({AG_WORDS}|tutti|everyone|all)\b[\s,:;-]*)?(?:che\s+|di\s+|that\s+|to\s+)?(.+)$", re.I | re.S)
MEM_FORGET_RX = re.compile(r"^\s*/?(?:dimentica(?:ti)?|scordati|cancella\s+dalla\s+memoria|forget)\b[\s,:;-]*(.*)$", re.I | re.S)
MEM_LIST_RX = re.compile(r"^\s*(?:/?(?:memoria|memory)\s*[?!.]*$|cosa\s+ricordi|cosa\s+hai\s+in\s+memoria|cosa\s+sai\s+di\s+me|what\s+do\s+you\s+remember)", re.I)
MEM_NAME_RX = re.compile(r"^\s*/?(?:chiamami|call\s+me)\s+([^\W\d_][\w'’-]{0,30})\s*[.!]*\s*$", re.I)


def mem_command(text: str, mode: str):
    """Se il messaggio e' un comando di memoria lo esegue (zero token) e ritorna (agente che risponde, risposta); altrimenti None."""
    t = text.strip()
    nm = mem_name() or "friend"
    m = MEM_NAME_RX.match(t)
    if m:
        d = mem_load(); d["name"] = m.group(1)[:30]; mem_save(d)
        return boss(), f"Okay, I'll call you {d['name']} from now on!"
    if MEM_LIST_RX.match(t):
        notes = mem_load()["notes"]
        if not notes:
            return boss(), f"Nothing saved yet, {nm}. Say \"remember that ...\" and I'll keep it."
        return boss(), f"I remember {len(notes)} thing{'s' if len(notes) != 1 else ''}, {nm}: " + "; ".join(
            (f"[{n['agent']}] " if n.get("agent", "all") != "all" else "") + n["text"] for n in notes[-8:]) + ("." if len(notes) <= 8 else " (and more, open the Memory panel).")
    m = MEM_FORGET_RX.match(t)
    if m:
        arg = m.group(1).strip().strip(".!?").strip()
        d = mem_load(); notes = d["notes"]
        if re.fullmatch(r"(?:tutto|tutte|everything|all|ogni cosa)", arg, re.I):
            gone = [n["id"] for n in notes]
        elif arg.isdigit():
            gone = [notes[int(arg) - 1]["id"]] if 0 < int(arg) <= len(notes) else []
        else:
            arg2 = re.sub(r"^(?:che|that)\s+", "", arg, flags=re.I).lower()
            gone = [n["id"] for n in notes if arg2 and (arg2 in n["text"].lower() or n["text"].lower() in arg2)]
        if not gone:
            return boss(), f"I couldn't find that in my memory, {nm}."
        mem_remove(gone)
        return boss(), f"Done, {nm}: forgot {len(gone)} thing{'s' if len(gone) != 1 else ''}."
    m = MEM_ADD_RX.match(t)
    if m:
        who = (m.group(1) or "").lower()
        scope = "all" if who in ("", "tutti", "everyone", "all") else who
        if scope == "all" and mode in AGENTS:
            scope = mode
        mem_add(m.group(2), scope)
        who_reply = scope if scope in AGENTS else boss()
        return who_reply, f"Got it, {nm}! I'll remember that" + ("." if scope == "all" else f" (just for {scope}).")
    return None


@app.get("/api/memory")
async def api_memory_get():
    return mem_load()


@app.post("/api/memory")
async def api_memory_add(body: dict):
    mem_add(str(body.get("text", "")), str(body.get("agent", "all")))
    clog("memory", "luca", "added a memory: " + str(body.get("text", ""))[:120], "for " + str(body.get("agent", "all")))
    d = mem_load(); await broadcast({"type": "memory", "memory": d}); return d


@app.post("/api/memory/delete")
async def api_memory_del(body: dict):
    d = mem_remove([str(body.get("id", ""))]); await broadcast({"type": "memory", "memory": d}); return d


@app.post("/api/memory/name")
async def api_memory_name(body: dict):
    d = mem_load(); d["name"] = " ".join(str(body.get("name", "")).split())[:30]; mem_save(d)
    await broadcast({"type": "memory", "memory": d}); return d


# ----------------------------- ESECUZIONE AGENTI -----------------------------
live_procs: dict[int, tuple[str, "asyncio.subprocess.Process"]] = {}   # pid -> (agente, processo): serve al tasto STOP
task_handles: set = set()                                               # i handle_task in corso (si cancellano con STOP)


def kill_tree(proc):
    """Chiude il processo e i suoi figli (le CLI su Windows sono shim che lanciano node)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], creationflags=NOWIN,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=True)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass

def build_cmd(agent: str, prompt: str, chat: bool = False) -> tuple[list[str], str | None]:
    """Ritorna (comando, testo per stdin). Lo stdin evita problemi di quoting su Windows."""
    prompt = mem_block(agent) + prompt          # nome dell'utente + cose da ricordare, per ogni agente
    one_line = " ".join(prompt.split())
    # Accesso COMPLETO al PC per tutti (scelta di Luca): niente sandbox ne' conferme, anche quando il messaggio sembra una chiacchiera.
    if agent == "claude":
        return [shutil.which("claude") or "claude", "--dangerously-skip-permissions", "-p"], prompt
    if agent == "codex":
        return [shutil.which("codex") or "codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check", "-"], prompt
    if agent == "kilo":
        # `kilocode "<testo>"` interpreta il testo come cartella del progetto: serve il sottocomando `run`.
        return [shutil.which("kilocode") or "kilocode", "run", "--auto", "-m", KILO_MODEL, "--dir", str(cur_dir()), one_line], None
    if agent == "agy":
        return [shutil.which("agy") or "agy", "--dangerously-skip-permissions", "-p", one_line], None
    return [shutil.which("ollama") or "ollama", "run", power_model()], prompt


FAIL_RX = re.compile(r"credit|quota|rate.?limit|insufficient|billing|usage limit|limit reached|exhausted|overloaded|"
                     r"unauthori[sz]ed|http 40[12]|429|payment|not logged in|please log ?in|api key|"
                     r"Failed to change directory|ECONNREFUSED|ENOTFOUND|timed? ?out", re.I)
import contextvars
CUR_DIR = contextvars.ContextVar("cur_dir", default=None)


def cur_dir() -> Path:
    return CUR_DIR.get() or PROJECT_DIR


_GENERIC = {"progetto", "project", "della", "dello", "dentro", "cartella", "folder", "controlla", "leggi", "guarda", "todo", "list"}


def find_project(text: str):
    """Se il messaggio nomina una cartella del Desktop (es. 'progetto Exanthia'), lavora li'; altrimenti il progetto di default."""
    if "eldoria" in text.lower():
        return None
    words = set(re.findall(r"[a-z0-9]{3,}", text.lower())) - _GENERIC
    best, score = None, 0
    for root in (Path.home() / "Desktop", Path.home() / "Desktop" / "PortfolioOrpheus", PROJECT_DIR.parent):
        try:
            for d in root.iterdir():
                if not d.is_dir() or d.name.startswith(".") or d.name.lower() in ("node_modules", "portfolioorpheus"):
                    continue
                toks = [t for t in re.findall(r"[a-z0-9]{3,}", d.name.lower()) if t not in _GENERIC]
                sc = sum(len(t) for t in toks if t in words)
                if "".join(toks) and "".join(toks) in re.sub(r"[^a-z0-9]", "", text.lower()):
                    sc = max(sc, len("".join(toks)) + 2)
                if sc and (d / ".git").exists():
                    sc += 1       # a parita' vince la cartella che e' un repository
                if sc > score:
                    best, score = d.resolve(), sc
        except Exception:
            pass
    return best if score >= 4 else None


NOWIN = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW: i processi figli non aprono finestre
BRAILLE = re.compile("[" + chr(0x2800) + "-" + chr(0x28ff) + "]+")
KILO_MODEL = os.environ.get("KILO_MODEL", "kilo/kilo-auto/free")   # senza modello kilo sceglie uno a pagamento e chiede il login (errore code 1)
FALLBACK_ORDER = ["claude", "codex", "kilo", "agy", "ollama"]
BOSS_CHAIN = ["claude", "codex", "agy"]        # chi fa da "main" (dispatcher): il primo con credito (>= 3%), poi codex, poi agy
_last_boss = ["claude"]


def boss_chain() -> list[str]:
    return [a for a in BOSS_CHAIN if usable(a)]


def boss() -> str:
    """Agente principale in questo momento: claude se ha credito, altrimenti codex, altrimenti agy (ultima spiaggia: ollama)."""
    c = boss_chain()
    return c[0] if c else "ollama"


async def announce_boss() -> str:
    b = boss()
    if b != _last_boss[0]:
        if b == "claude":
            await log("claude", "Claude has credit again: he is the main dispatcher once more.", "sys")
        else:
            why = " and ".join(f"{a.upper()} is out of credit" for a in BOSS_CHAIN[:BOSS_CHAIN.index(b)]) if b in BOSS_CHAIN else "Claude, Codex and Agy are all out of credit"
            await log(b, f"{why}: {b.upper()} is the main dispatcher now.", "sys")
        _last_boss[0] = b
    return b


def is_available(agent: str) -> bool:
    if agent == "ollama":
        refresh_ollama()
        return bool(shutil.which("ollama") and OLLAMA_MODEL)
    return bool(shutil.which({"kilo": "kilocode"}.get(agent, agent)))


def plain(text: str, limit: int = 320) -> str:
    """Solo testo semplice: niente blocchi di codice, markdown, elenchi o tabelle."""
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"(?m)^\s*(#{1,6}|[-*+>]|\d+[.)])\s+", "", t)
    t = re.sub(r"[*_~|]{1,3}", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        k = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        t = cut[:k + 1] if k > 60 else cut.rstrip() + "..."
    return t


def mood_of(why: str) -> str:
    """'broke' = credito/quota finiti (triste, seduto, in lacrime); 'error' = qualunque altro guasto (nuvola grigia)."""
    return "broke" if re.search(r"credit|quota|billing|insufficient|payment|usage limit|limit reached|exhausted|429|rate.?limit", why or "", re.I) else "error"


async def run_agent(agent: str, prompt: str, target: str, chat: bool = False, deadline: int = 0) -> tuple[bool, str]:
    """Acquisisce il lock del file, lancia la CLI, streamma l'output, rilascia il lock.
    Ritorna (riuscito, motivo dell'eventuale fallimento)."""
    task_label = " ".join(prompt.split())
    lock = None
    ok, why = False, ""
    if target:
        lock = file_locks.setdefault(target, asyncio.Lock())
        if lock.locked():
            await set_state(agent, "waiting", f"Waiting for {target} to be free...", task_label)
            await log(agent, f"Waiting for {target} (used by {locked_by.get(target, '?')})", "sys")
        await lock.acquire()
        locked_by[target] = agent
        await push_locks()
    try:
        if not is_available(agent):
            raise RuntimeError("CLI unavailable (missing from PATH or model unavailable)")
        cmd, stdin_text = build_cmd(agent, prompt, chat)
        await set_state(agent, "working", "On it!" + (f" ({target})" if target else ""), task_label, mood="")
        if not chat:
            asyncio.create_task(banter_event("start", agent))
        await log(agent, "$ " + " ".join(cmd[:4]) + (" ..." if len(cmd) > 4 else ""), "sys")
        if agent == "codex":
            last_output[agent] = []
            answer = await _capture(cmd, stdin_text, deadline or AGENT_TIMEOUT_S, agent)
            if not answer.strip():
                raise RuntimeError("no response")
            last_output[agent] = answer.strip().splitlines()[-25:]
            await set_state(agent, "idle", "Done! Who's next?", "")
            await log(agent, "Completed.", "sys")
            return True, ""
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(cur_dir()), creationflags=NOWIN,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", "CI": "1"})
        live_procs[proc.pid] = (agent, proc)
        if stdin_text is not None:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()

        lines: list[str] = []

        async def pump():
            async for raw in proc.stdout:
                line = ANSI.sub("", raw.decode("utf-8", "replace")).rstrip()
                line = BRAILLE.sub("", line).rstrip()      # spinner di ollama (⠙⠹…)
                if line.strip():
                    lines.append(line)
        timed_out = False
        try:
            await asyncio.wait_for(pump(), timeout=deadline or AGENT_TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            timed_out = True
            await log(agent, f"Too slow (over {(deadline or AGENT_TIMEOUT_S) // 60} min), stopped.", "sys")
        code = await proc.wait()
        live_procs.pop(proc.pid, None)
        last_output[agent] = lines[-25:]
        tail = "\n".join(lines[-25:])
        hit = FAIL_RX.search(tail)
        if timed_out:
            why = "too slow"
        elif code != 0:
            why = (hit.group(0) if hit else f"exit code {code}")
        elif hit and len(lines) <= 3 and len(tail) < 400:
            why = hit.group(0)  # uscita 0 ma risposta cortissima che e' solo un errore di credito/accesso
        elif not lines:
            why = "no response"
        ok = not why
        if ok:
            await set_state(agent, "idle", "Done! Who's next?", "")
            await log(agent, "Completed.", "sys")
        else:
            if mood_of(why) == "broke":
                mark_exhausted(agent)
            await set_state(agent, "idle", f"Can't do it ({why})", "", mood=mood_of(why))
            asyncio.create_task(banter_event("fail", agent))
            await log(agent, f"Failed: {why}", "err")
    except Exception as e:
        why = str(e)
        mood = mood_of(why)
        if agent == "codex":
            mood = "broke" if isinstance(e, CodexCLIError) and e.exhausted else "error"
            if mood == "broke":
                mark_exhausted(agent)
            print(f"Codex task failed: {why}", file=sys.stderr, flush=True)
        await set_state(agent, "idle", f"Error: {e}", "", mood=mood)
        await log(agent, f"Error: {e}", "err")
    finally:
        if lock is not None:
            if locked_by.get(target) == agent:
                locked_by.pop(target, None)
            lock.release()
            await push_locks()
    return ok, why


DEADLINE_BY_DIFFICULTY = {1: 180, 2: 240, 3: 420, 4: 720, 5: 1200}   # secondi: oltre, l'agente e' "troppo lento" e passa la palla
MAX_HANDOFFS = 3


def handoff_note(prev: str, why: str) -> str:
    out = " ".join(last_output.get(prev, [])[-14:])
    out = re.sub(r"\s+", " ", out)[-700:]
    return (f"\n\n[HANDOFF] Your colleague {prev.upper()} started this task but could not finish it ({why}). "
            f"Their last output was: \"{out}\". "
            "Look at the current state of the files first and continue from there: do not redo what is already done, and do not undo their work.")


async def pick_next(prompt: str, tried: list, why: str, chat: bool, difficulty: int):
    """Chi prende la palla: per i lavori seri Claude (se ha usage) li rimette in gioco, altrimenti la catena di riserva."""
    if not chat and difficulty >= 3 and usable("claude"):
        try:
            plan = await orchestrate(prompt[:1500] + f"\n\n[RE-TRIAGE: {tried[-1].upper()} failed ({why}). Already tried: {', '.join(tried)}. Pick a DIFFERENT agent.]", exclude=tuple(tried))
            if plan["kind"] == "task" and plan["agent"] in AGENTS and plan["agent"] not in tried and usable(plan["agent"]):
                return plan["agent"], plan["reason"]
        except Exception:
            pass
    return next((a for a in FALLBACK_ORDER if a not in tried and usable(a) and (chat or a != "ollama")), None), "next available colleague"


async def run_with_fallback(first: str, prompt: str, target: str, chat: bool = False, difficulty: int = 3):
    """Prova `first`; se fallisce, finisce il credito o e' troppo lento, passa la palla (con il punto a cui era arrivato) a un collega."""
    tried: list[str] = []
    agent = first
    cur = prompt
    deadline = 0 if chat else DEADLINE_BY_DIFFICULTY.get(max(1, min(5, int(difficulty))), 420)
    while agent:
        tried.append(agent)
        ok, why = await run_agent(agent, cur, target, chat, deadline)
        if ok:
            return agent, True
        nxt, reason = (None, "") if len(tried) > MAX_HANDOFFS else await pick_next(prompt, tried, why, chat, difficulty)
        if not nxt:
            await log(agent, "No other agent available: task failed.", "err")
            await set_state(agent, "idle", "Nobody can help me, sorry!", "")
            return agent, False
        await log(agent, f"{agent.upper()} passes the task to {nxt.upper()} ({why}).", "sys")
        await set_state(agent, "idle", f"Handing over to {nxt.upper()} ({why})")
        await set_state(nxt, bubble=f"{agent.upper()} got stuck, I'll take over!")
        await broadcast({"type": "dispatch", "by": agent, "agent": nxt, "importance": 0, "difficulty": difficulty, "reason": f"handoff: {why}", "handoff": True})
        asyncio.create_task(banter_event("handoff", agent, nxt))
        cur = prompt + (handoff_note(agent, why) if not chat else "")
        agent = nxt
    return first, False


def _ollama_summary(agent: str, prompt: str) -> str:
    import urllib.request
    out = "\n".join(last_output.get(agent, [])[-20:])[-1800:]
    fallback = "I finished the task."
    if not OLLAMA_MODEL or not out.strip():
        return fallback
    q = ("Sei " + agent + ", un assistente di programmazione. Task richiesto: " + prompt[:300] + "\nUltimo output:\n" + out +
         "\n\nWrite IN ENGLISH, first person, past tense, ONE or TWO short plain sentences saying what you did (e.g. 'I changed the button color and fixed the spacing.'). No markdown, no code, no file lists, no bullet points. Only the sentences.")
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/generate", method="POST", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"model": OLLAMA_MODEL, "prompt": q, "stream": False, "options": {"num_predict": 80, "temperature": .3}}).encode())
        with urllib.request.urlopen(req, timeout=30) as r:
            t = plain(json.load(r).get("response", "").strip().strip('"'), 240)
        return t or fallback
    except Exception:
        return fallback


async def summarize(agent: str, prompt: str) -> str:
    return await asyncio.to_thread(_ollama_summary, agent, prompt)


ACTION_RX = re.compile(r"\b(modific\w*|cambi\w*|cre[ai]\w*|aggiung\w*|rimuov\w*|elimin\w*|cancell\w*|corregg\w*|sistem\w*|fix\w*|implement\w*|"
                       r"scriv\w*|refactor\w*|aggiorn\w*|mett\w*|togli\w*|installa\w*|esegui\w*|lancia\w*|compil\w*|rinomin\w*|sposta\w*|"
                       r"gener\w*|costru\w*|fai|facci\w*|build|add|change|update|delete|create|remove|rename|write|run|install|"
                       r"pubblic\w*|deploy\w*|committ?\w*|push\w*|ingrand\w*|rimpicciol\w*|imposta\w*|tagli\w*|ripristin\w*|abilit\w*|disabilit\w*|risolv\w*|ripar\w*|publish\w*|"
                       r"ottimizz\w*|migliora\w*|riscriv\w*|traduc\w*|converti\w*|controll\w*|legg\w*|guard\w*|cerc\w*|analizz\w*|verific\w*|rivedi|revisiona\w*|mostr\w*|elenc\w*|riassum\w*|todo|check|review|read|find|search|list|show|summar\w*)\b", re.I)
FILE_RX = re.compile(r"[\w./-]+\.(?:jsx?|tsx?|py|css|html|json|md|gd|txt|rules|bat|ps1|yml|yaml)\b", re.I)
NAME_RX = re.compile(r"^\s*(ollama|kilo|codex|claude|agy)\b[\s,:;!.-]*", re.I)


def is_chat(text: str) -> bool:
    """Saluti, domande, chiacchiere: niente da modificare. Nel dubbio e' chat (mai toccare file se non e' chiesto chiaramente)."""
    return not ACTION_RX.search(text) and not FILE_RX.search(text)


# ----------------------------- USAGE (quanto credito resta a ogni agente) -----------------------------
USAGE_FILE = HERE / ".hq_usage.json"


def _usage_load() -> dict:
    try:
        return json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"left": {}, "cool": {}}


def _usage_save(d: dict):
    USAGE_FILE.write_text(json.dumps(d), encoding="utf-8")


def usage_left(a: str):
    return _usage_load().get("left", {}).get(a)


def exhausted(a: str) -> bool:
    return _usage_load().get("cool", {}).get(a, 0) > time.time()


def mark_exhausted(a: str, hours: float = 3):
    d = _usage_load()
    d.setdefault("cool", {})[a] = time.time() + hours * 3600
    _usage_save(d)


def set_left(a: str, v):
    d = _usage_load()
    d.setdefault("left", {})
    if v is None:
        d["left"].pop(a, None)
    else:
        d["left"][a] = max(0, min(100, int(v)))
        if d["left"][a] > 3:
            d.setdefault("cool", {}).pop(a, None)
    _usage_save(d)


def usable(a: str) -> bool:
    """Disponibile, non in 'riposo' per credito finito e con almeno qualche % di usage."""
    left = usage_left(a)
    return is_available(a) and not exhausted(a) and (left is None or left >= 3)


def usage_info() -> dict:
    d = _usage_load()
    now = time.time()
    return {a: {"left": d.get("left", {}).get(a), "cool": max(0, int(d.get("cool", {}).get(a, 0) - now)),
                "detail": d.get("info", {}).get(a, {}).get("detail", ""), "at": d.get("info", {}).get(a, {}).get("at", 0)} for a in AGENTS if a != "ollama"}


@app.get("/api/usage")
async def api_usage():
    return usage_info()


@app.post("/api/usage")
async def api_usage_set(request: Request):
    b = await request.json()
    if b.get("agent") in AGENTS:
        set_left(b["agent"], b.get("left"))
        await broadcast({"type": "usage", "usage": usage_info()})
    return usage_info()


# ----------------------------- USAGE REALE: ogni CLI dice quanto resta -----------------------------
def _store_usage(agent: str, left, detail: str):
    d = _usage_load()
    d.setdefault("left", {})
    d.setdefault("info", {})
    if left is None:
        d["left"].pop(agent, None)
    else:
        d["left"][agent] = max(0, min(100, int(round(left))))
        if d["left"][agent] > 3:
            d.setdefault("cool", {}).pop(agent, None)
    d["info"][agent] = {"detail": detail, "at": time.time()}
    _usage_save(d)


async def _usage_claude():
    out = await _capture([shutil.which("claude") or "claude", "-p"], "/usage", 70)
    s = re.search(r"Current session:\s*(\d+)%\s*used(?:[^\n]*resets ([^\n(]+))?", out)
    w = re.search(r"Current week \(all models\):\s*(\d+)%\s*used", out)
    if not s and not w:
        raise RuntimeError("could not read /usage")
    su, wu = int(s.group(1)) if s else 0, int(w.group(1)) if w else 0
    _store_usage("claude", 100 - max(su, wu), f"session {100 - su}% left · week {100 - wu}% left" + (f" · resets {s.group(2).strip()}" if s and s.group(2) else ""))


async def _usage_agy():
    out = await _capture([shutil.which("agy") or "agy", "-p", "/usage"], "", 90)
    vals = {}
    for m in re.finditer(r"(Gemini Models|Claude and GPT models)\s+(Weekly|Five Hour) Limit Remaining\s+(\d+)%", out):
        vals[(m.group(1), m.group(2))] = int(m.group(3))
    g = [v for (k, _), v in vals.items() if k == "Gemini Models"]
    if not g:
        raise RuntimeError("could not read /usage")
    c = vals.get(("Claude and GPT models", "Weekly"))
    _store_usage("agy", min(g), f"Gemini: 5h {vals.get(('Gemini Models', 'Five Hour'), '?')}% · week {vals.get(('Gemini Models', 'Weekly'), '?')}% left" + (f" · Claude/GPT models: {c}% left" if c is not None else ""))


def _codex_snapshot():
    root = Path.home() / ".codex" / "sessions"
    files = sorted(root.rglob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)[:3]
    for f in files:
        data = f.read_text(encoding="utf-8", errors="replace")[-400000:]
        hits = list(re.finditer(r'"rate_limits":\{.*?"primary":\{"used_percent":([\d.]+),"window_minutes":(\d+),"resets_at":(\d+)\},"secondary":\{"used_percent":([\d.]+),"window_minutes":(\d+),"resets_at":(\d+)\}', data))
        if hits:
            return hits[-1], f.stat().st_mtime
    return None, 0


async def _usage_codex():
    m, mt = await asyncio.to_thread(_codex_snapshot)
    if not m or time.time() - mt > 900:     # snapshot assente o vecchio: una mini-richiesta in sola lettura lo rinnova
        await _capture([shutil.which("codex") or "codex", "exec", "--sandbox", "read-only", "-"],
                       "Reply with exactly: OK", 90, "codex")
        m, mt = await asyncio.to_thread(_codex_snapshot)
    if not m:
        raise RuntimeError("no codex rate-limit data")
    now = time.time()
    p_used, s_used = float(m.group(1)), float(m.group(4))
    if int(m.group(3)) < now:
        p_used = 0.0       # la finestra e' gia' ripartita
    if int(m.group(6)) < now:
        s_used = 0.0
    _store_usage("codex", 100 - max(p_used, s_used), f"5h {100 - p_used:.0f}% left · week {100 - s_used:.0f}% left")


async def refresh_usage() -> dict:
    results = await asyncio.gather(_usage_claude(), _usage_codex(), _usage_agy(), return_exceptions=True)
    for name, r in zip(("claude", "codex", "agy"), results):
        if isinstance(r, Exception):
            d = _usage_load()
            d.setdefault("info", {})[name] = {"detail": f"unavailable ({r})", "at": time.time()}
            _usage_save(d)
    d = _usage_load()          # kilo e' a consumo (pay-per-use): nessun limite da leggere
    d.setdefault("info", {})["kilo"] = {"detail": "free models, no usage limit", "at": time.time()}
    d.setdefault("left", {})["kilo"] = 100
    _usage_save(d)
    for a in ("claude", "codex", "agy"):
        left = _usage_load().get("left", {}).get(a)
        if left is not None and left <= 2:
            mark_exhausted(a, 0.5)
            if state[a]["status"] == "idle":
                await set_state(a, mood="broke", bubble="Out of credit...")
        elif state[a].get("mood") == "broke" and not exhausted(a) and state[a]["status"] == "idle":
            await set_state(a, mood="", bubble="Idle")
    info = usage_info()
    await broadcast({"type": "usage", "usage": info})
    return info


async def usage_loop():
    await asyncio.sleep(5)
    while True:
        try:
            await refresh_usage()
        except Exception:
            pass
        await asyncio.sleep(15 * 60)


@app.post("/api/usage/refresh")
async def api_usage_refresh():
    return await refresh_usage()


# ----------------------------- CHIACCHIERE FRA AGENTI (0 token: frasi pronte) -----------------------------
import random
PERS_FILE = Path(__file__).with_name(".hq_personality.json")
PERS_DEFAULT = {"friendliness": 20, "frustration": 5, "social": 10}   # percentuali


def personality() -> dict:
    try:
        d = {**PERS_DEFAULT, **json.loads(PERS_FILE.read_text(encoding="utf-8"))}
    except Exception:
        d = dict(PERS_DEFAULT)
    return {k: max(0, min(100, int(d[k]))) for k in PERS_DEFAULT}


META_NAME = {"ollama": "Ollama", "kilo": "Kilo", "codex": "Codex", "claude": "Claude", "agy": "Agy"}
# carattere di ognuno: moltiplicatori delle percentuali globali (social / friendliness / frustration)
TRAITS = {
    "ollama": {"soc": 0.7, "fri": 1.3, "fru": 1.2},   # timido, nerd, dolce
    "kilo": {"soc": 1.6, "fri": 1.0, "fru": 0.8},     # iperattivo, chiacchierone
    "codex": {"soc": 0.6, "fri": 0.7, "fru": 1.8},    # perfezionista, brontolone
    "claude": {"soc": 1.0, "fri": 1.0, "fru": 0.6},   # calmo, ironia asciutta
    "agy": {"soc": 1.4, "fri": 1.6, "fru": 0.7},      # solare, curiosa
}
mood_energy = {a: 0 for a in AGENTS}                  # lavori fatti di recente: piu' ne fa, piu' e' stanco
recent_lines = {a: [] for a in AGENTS}


def roll(key: str, agent: str = "") -> bool:
    k = {"friendliness": "fri", "frustration": "fru", "social": "soc"}[key]
    mult = TRAITS.get(agent, {}).get(k, 1.0)
    return random.random() * 100 < personality()[key] * mult


def choose(agent: str, lines: list) -> str:
    """Una frase a caso che l'agente non ha detto di recente."""
    fresh = [l for l in lines if l not in recent_lines[agent]] or lines
    l = random.choice(fresh)
    recent_lines[agent] = (recent_lines[agent] + [l])[-14:]
    return l


# aperture di conversazione: q = domanda, j = battuta, t = a proposito del lavoro. {o} = nome dell'altro
OPEN = {
    "ollama": {"q": ["{o}, do you ever wonder what the snow is made of?", "{o}, have you seen how warm my fans run today?", "Quick question, {o}: what's your favorite file?", "{o}, do you think llamas dream of electric sheep?"],
               "j": ["I ran a 14B model today and my laptop purred.", "I only know one joke and it's about a null pointer.", "Fun fact: I live entirely on this machine.", "I counted the snowflakes. Lost count at 300."],
               "t": ["{o}, how's your task going? Mine is quiet.", "{o}, if you need an explainer, just whistle.", "I'm free if anyone needs something explained, {o}."]},
    "kilo": {"q": ["{o}! Race you to the next task?", "{o}, what's the fastest bug you ever squashed?", "Hey {o}, coffee break? I'm vibrating.", "{o}, wanna see me fix a CSS bug in 3 seconds?"],
             "j": ["Free tier, full speed. Ha!", "I was born ready, and also born free.", "Zoom zoom, that's my whole personality.", "I'd tell you a joke about speed, but it's already over."],
             "t": ["{o}, throw me something small, I'm bored!", "Any quick edits, {o}? I'm itching.", "{o}, I can take the tiny stuff off your hands."]},
    "codex": {"q": ["{o}, who approved this indentation?", "{o}, did you run the tests? Be honest.", "{o}, tabs or spaces? Choose carefully.", "{o}, what's your cyclomatic complexity today?"],
              "j": ["Green tests make me feel alive.", "I once refactored a refactor. Beautiful.", "If it compiles first try, I get suspicious.", "My favorite color is #00ff00, for passing tests."],
              "t": ["{o}, send me the messy functions, I'll tidy them.", "Bugs bring me joy, {o}. Weird, right?", "{o}, I could use a hard problem. Easy ones bore me."]},
    "claude": {"q": ["{o}, what's the plan today?", "{o}, do you ever read the whole file before touching it?", "{o}, anything worth delegating?", "Tell me, {o}: how's the workload?"],
               "j": ["I read the room. Today the room is snow.", "Measure twice, patch once.", "Context is the best tool I own.", "I'm told I talk in bullet points. I don't."],
               "t": ["{o}, ping me if something gets complicated.", "I'm watching the queue, {o}. All calm.", "{o}, remember: small steps, clean commits."]},
    "agy": {"q": ["{o}, do you like it here? I love it!", "{o}, what would you wrap if you could?", "Ooh {o}, what's your favorite season?", "{o}, wanna hear what I found in the docs?"],
            "j": ["I found a tiny typo and made it my friend.", "Searching is just treasure hunting, honestly.", "Gemini says the weather is lovely, in theory.", "I made a playlist for debugging. It's all jingles."],
            "t": ["{o}, if you need research, I'm your girl!", "{o}, I can look something up for you!", "Anyone need an extra pair of hands? Or eyes?"]},
}
# risposte alle aperture, nel carattere di chi risponde
REPL = {
    "ollama": {"q": ["Um... that's a good question, {o}.", "I'd say yes? Maybe? I need to think.", "Hehe, you always ask the best things, {o}."],
               "j": ["Ha, that's actually funny, {o}!", "I'll write that one down.", "*quiet laugh* Good one."],
               "t": ["Thanks {o}, that's kind of you.", "I'll shout if I need you.", "Okay, deal, {o}."]},
    "kilo": {"q": ["Ooh, great question, {o}! Gimme a sec... nope, can't stop moving!", "Yes! Absolutely! Probably!", "{o}, you read my mind!"],
             "j": ["HA! Love it!", "Okay that one was fast, nice!", "You're hilarious, {o}!"],
             "t": ["Yes please! Send it over!", "I'm in! Just say when!", "Deal, {o}!"]},
    "codex": {"q": ["Hmm. Debatable, {o}.", "Define 'honest', {o}.", "I have opinions about that. Strong ones."],
              "j": ["...I didn't hate that.", "Okay, that was almost funny.", "Noted. Filed under 'acceptable'."],
              "t": ["Fine. But I review everything, {o}.", "Send it, I'll judge it fairly.", "Don't make a mess and we're good."]},
    "claude": {"q": ["An excellent question, {o}. I'll take it slowly.", "Depends. It usually does.", "Good point, {o}. Let me think about it."],
               "j": ["Ha. Dry, but I respect it.", "I'll allow that one, {o}.", "That landed. Barely."],
               "t": ["Thanks, {o}. I'll call if needed.", "Appreciated. Keep the queue tidy.", "Understood, {o}."]},
    "agy": {"q": ["Ooh, I love that question, {o}!", "Yes yes yes! Tell me more!", "Hehe, {o}, you're so thoughtful!"],
            "j": ["Hahaha, that's the best one today!", "{o}, stop, I'm laughing!", "Oh that made my day!"],
            "t": ["Aww thanks {o}, same here!", "You're the best, {o}!", "Count me in, {o}!"]},
}
CARE = ["{o}, you look worn out. Rest a bit, okay?", "Hey {o}, sit tight. Credit comes back.", "{o}, want me to cover for you for a while?"]
CARE_REPL = ["Thanks... I'm just out of credit. *sniff*", "That's sweet. I'll be okay soon.", "*sniff* You're kind. Thanks."]
TIRED = {"ollama": "Phew, my fans need a rest.", "kilo": "Okay, even I need a breather.", "codex": "Too many tasks. Pay me in tests.", "claude": "A long day of reading. Worth it.", "agy": "A bit sleepy, but happy!"}
NICE = {  # complimenti dopo un lavoro, detti A un collega ({o} = nome)
    "ollama": ["Nice one, {o}!", "You're doing great, {o}.", "Proud of you, {o}!", "Lovely job, {o}. Really."],
    "kilo": ["Quick work, {o}!", "Speedy, {o}. Love it.", "Good job, {o}!", "Boom! Nailed it, {o}!"],
    "codex": ["Clean work, {o}.", "Well done, {o}.", "Solid job, {o}.", "Acceptable. Actually good, {o}."],
    "claude": ["Thoughtful work, {o}.", "Thanks for the help, {o}.", "Great teamwork, {o}.", "Well handled, {o}."],
    "agy": ["You rock, {o}!", "Lovely work, {o}!", "Teamwork makes it better, {o}!", "Yay {o}, high five!"],
}
GRUMBLE = {  # frustrazione da lavoro
    "ollama": ["Ugh, this is heavy.", "My fans are screaming.", "Why so many tokens...", "I'm not built for this."],
    "kilo": ["Why always the CSS...", "That's not quick at all.", "Slow file, slow life.", "I was promised easy tasks!"],
    "codex": ["Who wrote this code?!", "Sigh. More bugs.", "This indentation hurts.", "I'd rewrite all of it."],
    "claude": ["Remind me to read less.", "Tokens, tokens, tokens...", "Context window feeling tight.", "I did say it was complicated."],
    "agy": ["Not my favorite file.", "Ugh, again?", "My search came up empty!", "This is not the treasure I wanted."],
}


async def say(agent: str, text: str, hold: int = 8, to: str = ""):
    await set_state(agent, bubble=text)
    if to:
        await chatter(agent, to, text)

    async def back():
        await asyncio.sleep(hold)
        if state[agent]["bubble"] == text and state[agent]["status"] == "idle":
            await set_state(agent, bubble="Idle")
    asyncio.create_task(back())


def _other(agent: str):
    c = [a for a in AGENTS if a != agent]
    idle = [a for a in c if state[a]["status"] == "idle"]
    return random.choice(idle or c)


async def banter_event(kind: str, agent: str, other: str = ""):
    """kind: start | fail | done | handoff. Tira i dadi della personalita' di quell'agente."""
    try:
        await asyncio.sleep(1.5)
        if kind == "done":
            mood_energy[agent] += 1
        if kind == "start" and annoy_now(agent) >= 20 and random.random() < 0.7:
            await say(agent, random.choice(SULKY_START), 7)
        elif kind in ("start", "fail") and (roll("frustration", agent) or random.random() * 100 < annoy_now(agent) * 0.5):
            await say(agent, choose(agent, GRUMBLE[agent]), 7)
        elif kind == "done":
            if mood_energy[agent] >= 3 and random.random() < 0.5:
                mood_energy[agent] = 0
                await say(agent, TIRED[agent], 7)
            elif roll("friendliness", agent):
                o = _other(agent)
                await say(o, choose(o, NICE[o]).format(o=META_NAME[agent]), 7, to=agent)
        elif kind == "handoff" and other and roll("friendliness", other):
            await say(other, choose(other, NICE[other]).format(o=META_NAME[agent]), 7, to=agent)
    except Exception:
        pass


# ----------------------------- STOP: interrompe il lavoro, e l'agente interrotto si arrabbia un po' -----------------------------
annoyance = {a: 0.0 for a in AGENTS}     # 0-100: sale a ogni interruzione, scende col tempo
ANNOY_STEP, ANNOY_DECAY_PER_MIN = 18.0, 6.0
_annoy_at = {a: time.time() for a in AGENTS}


def annoy_now(agent: str) -> float:
    t = time.time()
    annoyance[agent] = max(0.0, annoyance[agent] - (t - _annoy_at[agent]) / 60 * ANNOY_DECAY_PER_MIN)
    _annoy_at[agent] = t
    return annoyance[agent]


STOPPED = {   # (lieve, arrabbiato) per carattere
    "ollama": (["Oh... I was almost done.", "Hey! I was in the middle of something."], ["AGAIN?! My poor little tensors!", "Stop stopping me!!"]),
    "kilo": (["Hey, I was on a roll!", "Ugh, right when I got going."], ["SERIOUSLY?! That was fast and you STOPPED it!", "I swear, one more time and I quit!"]),
    "codex": (["Tsk. Half-finished code. Wonderful.", "Fine. Leave it broken, then."], ["Do you KNOW how hard this indentation was?!", "I will remember this in the commit message."]),
    "claude": (["Understood. Abandoning the thought mid-sentence.", "As you wish. I was nearly there."], ["I'm calm. I'm calm. (I am not calm.)", "That is the third time. I am keeping count."]),
    "agy": (["Aww, I was so close to the treasure!", "Hey! I was searching!"], ["NOT AGAIN! I had a lead!!", "You keep doing this! Rude!"]),
}
SULKY_START = ["Fine. Starting. Still annoyed.", "Okay, okay. Don't interrupt me this time.", "Back to work... grumpily."]


async def stop_all():
    """Interrompe tutto: cancella i task, uccide le CLI, libera i lock, e fa arrabbiare chi stava lavorando."""
    busy = [a for a in AGENTS if state[a]["status"] in ("working", "waiting")]
    for t in list(task_handles):
        t.cancel()
    for pid, (ag, p) in list(live_procs.items()):
        if ag not in busy and ag in AGENTS:
            busy.append(ag)
        await asyncio.to_thread(kill_tree, p)
        live_procs.pop(pid, None)
    await asyncio.sleep(0.15)
    if not busy:
        await log(boss(), "Nothing to stop right now.", "sys")
        return
    names = []
    for a in busy:
        level = annoy_now(a) + ANNOY_STEP * TRAITS.get(a, {}).get("fru", 1.0)
        annoyance[a] = min(100.0, level)
        line = random.choice(STOPPED[a][1] if annoyance[a] >= 40 else STOPPED[a][0])
        await set_state(a, "idle", line, "", mood="annoyed")
        await log(a, line, "err")
        names.append(a)

        async def calm(ag=a, txt=line):
            await asyncio.sleep(14)
            if state[ag].get("mood") == "annoyed" and state[ag]["status"] == "idle":
                await set_state(ag, mood="", bubble="Idle" if state[ag]["bubble"] == txt else None)
        asyncio.create_task(calm())
    await log("you", "⏹ Stopped.", "sys")
    await broadcast({"type": "stopped", "agents": names, "annoyance": {a: round(annoyance[a]) for a in names}})


last_chat = 0.0


async def banter_loop():
    """Ogni 20 s chi e' fermo senza task ha la sua % di socializzare: apre una conversazione e l'altro risponde nel suo carattere."""
    global last_chat
    await asyncio.sleep(30)
    while True:
        try:
            idle = [a for a in AGENTS if state[a]["status"] == "idle" and state[a].get("mood") not in ("error", "broke")]
            random.shuffle(idle)
            for a in idle:
                if time.time() - last_chat < 25 or not roll("social", a):
                    continue
                last_chat = time.time()
                o = _other(a)
                if state[o].get("mood") == "broke":
                    await say(a, choose(a, CARE).format(o=META_NAME[o]), 9, to=o)
                    await asyncio.sleep(4)
                    await say(o, choose(o, CARE_REPL), 8, to=a)
                    break
                kind = random.choice(["q", "j", "t", "q", "j"])
                line = choose(a, OPEN[a][kind]).format(o=META_NAME[o])
                await say(a, line, 9, to=o)
                if state[o]["status"] == "idle" and state[o].get("mood") != "error":
                    await asyncio.sleep(4)                       # chi e' libero risponde sempre, a modo suo
                    await say(o, choose(o, REPL[o][kind]).format(o=META_NAME[a]), 8, to=a)
                break
        except Exception:
            pass
        await asyncio.sleep(20)


@app.get("/api/personality")
async def api_personality_get():
    return personality()


@app.post("/api/personality")
async def api_personality_set(body: dict):
    d = personality()
    for k in PERS_DEFAULT:
        if k in body:
            d[k] = max(0, min(100, int(body[k])))
    PERS_FILE.write_text(json.dumps(d), encoding="utf-8")
    return d


# ----------------------------- AUTONOMIA DEGLI AGENTI FERMI (0 token: decide Ollama, raramente) -----------------------------
# Gli agenti inattivi possono muoversi, costruire o allargare la mappa. La decisione e'
# scaricata a Ollama con un prompt minuscolo (max ~6 token) e al piu' una volta ogni
# IDLE_MIN_INTERVAL secondi; nel frattempo si usa una scelta locale (zero token).
IDLE_ACTIONS = ("wander", "rest")        # costruire e allargare ora lo fa world_loop (persistente)
IDLE_MIN_INTERVAL = float(os.environ.get("HQ_IDLE_INTERVAL", "40"))
_idle_last = [0.0]
_idle_lock = __import__("threading").Lock()

IDLE_PROMPT = ("You are {agent}, a tiny pixel-art helper living on a floating island. "
               "You are idle right now. Choose ONE next action from this list: "
               "wander, rest. Reply with exactly one word, nothing else.")

IDLE_LINES = {
    "wander": ["Just stretching my legs.", "Off I go!", "Back in a bit.", "Taking a little walk."],
    "build": ["Building something!", "One more little thing.", "Making it cozy."],
    "expand": ["Room to grow!", "A bigger world!", "More space for everyone."],
    "rest": ["Taking a breather.", "Resting my feet.", "Just chilling."],
}


def _idle_ollama(agent: str) -> str:
    import urllib.request
    q = IDLE_PROMPT.format(agent=agent)
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate", method="POST",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"model": OLLAMA_MODEL, "prompt": q, "stream": False,
                             "options": {"num_predict": 6, "temperature": .4, "stop": ["\n", "."]}}).encode())
        with urllib.request.urlopen(req, timeout=20) as r:
            t = json.load(r).get("response", "").strip().lower()
        for a in IDLE_ACTIONS:
            if a in t:
                return a
    except Exception:
        pass
    return ""


async def idle_decision(agent: str) -> str:
    """Una decisione per un agente fermo: Ollama se disponibile (raramente), altrimenti scelta locale (0 token)."""
    if not OLLAMA_MODEL or not shutil.which("ollama"):
        return random.choice(IDLE_ACTIONS)
    now = time.time()
    with _idle_lock:
        if now - _idle_last[0] < IDLE_MIN_INTERVAL:
            return random.choice(IDLE_ACTIONS)      # throttled: nessun token speso
        _idle_last[0] = now
    a = await asyncio.to_thread(_idle_ollama, agent)
    return a or random.choice(IDLE_ACTIONS)


@app.post("/api/idle")
async def api_idle(body: dict):
    agent = body.get("agent") if body.get("agent") in AGENTS else random.choice(AGENTS)
    action = await idle_decision(agent)
    return {"agent": agent, "action": action, "line": random.choice(IDLE_LINES.get(action, IDLE_LINES["rest"]))}


# ----------------------------- DIRETTORE: Claude legge, valuta e smista -----------------------------
ORCH_PROMPT = """You ({boss}) are the dispatcher of a small team of AI coding agents working on a project. Read the user's message (it may be in Italian) and decide.

Team:
- claude: Best for big, delicate, multi-file or architectural work and hard reasoning.
- codex: implementing functions, bug fixes, scripts, tests.
- kilo: quick, focused edits on one file, CSS/UI tweaks.
- agy: research, analysis, generic support tasks.
- ollama: ONLY explanations and simple questions. It can NEVER edit files.

Remaining usage (credit) per agent: {usage}
Agents you may pick right now: {avail}
Never pick an agent that is exhausted or below 10% unless nobody else fits. Save scarce usage for hard tasks: easy work goes to agents with plenty left.
Working project: {proj}
Project files (names only):
{tree}

{mem}User message: {prompt}

Decide:
- kind "chat": ONLY greetings, small talk and general questions that need no look at the project. Put a short friendly reply IN ENGLISH in "reply" (max 2 sentences).
- Anything about the project itself is a "task", even if read-only: checking, reading, reviewing, summarizing, finding things, TODO lists, status. Read-only tasks go to claude, codex or agy, NEVER to ollama.
- kind "task": anything asking to change, create or run something. Rate importance 1-5 and difficulty 1-5, pick the agent, and rewrite the task clearly IN ENGLISH.
Reply with ONLY this JSON, no other text:
{{"kind":"chat|task","reply":"","importance":3,"difficulty":3,"agent":"claude|codex|kilo|agy|ollama","target_file":"relative/path or empty","reason":"max 12 words in English","refined_prompt":"clear English task"}}"""


class CodexCLIError(RuntimeError):
    def __init__(self, message: str, exhausted: bool = False):
        super().__init__(message)
        self.exhausted = exhausted


async def _capture(cmd: list[str], stdin_text: str, timeout: int, who: str = "claude") -> str:
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(cur_dir()), creationflags=NOWIN, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE if who == "codex" else asyncio.subprocess.DEVNULL,
                                                env={**os.environ, "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"})
    live_procs[proc.pid] = (who, proc)
    communication = asyncio.create_task(proc.communicate(stdin_text.encode("utf-8")))
    try:
        out, err = await asyncio.wait_for(asyncio.shield(communication), timeout=timeout)
    except asyncio.TimeoutError:
        await asyncio.to_thread(kill_tree, proc)
        await communication
        if who == "codex":
            raise CodexCLIError(f"too slow (timed out after {timeout} seconds)") from None
        raise
    except asyncio.CancelledError:
        await asyncio.to_thread(kill_tree, proc)
        await communication
        raise
    finally:
        live_procs.pop(proc.pid, None)
    if who == "codex" and proc.returncode:
        diagnostics = ANSI.sub("", err.decode("utf-8", "replace")).splitlines()
        errors = [line.strip() for line in diagnostics if line.lstrip().lower().startswith("error:")]
        detail = errors[-1][:400] if errors else ""
        exhausted = bool(re.search(r"usage limit (?:reached|exceeded)|hit your usage limit|insufficient_quota", detail, re.I))
        raise CodexCLIError(f"exit code {proc.returncode}" + (f" ({detail})" if detail else ""), exhausted)
    return ANSI.sub("", out.decode("utf-8", "replace"))


def _norm_plan(data: dict, prompt: str, by: str) -> dict:
    def clamp(x, d=3):
        try:
            return max(1, min(5, int(x)))
        except Exception:
            return d
    kind = "chat" if data.get("kind") == "chat" else "task"
    agent = data.get("agent") if data.get("agent") in AGENTS else "claude"
    plan = {"kind": kind, "reply": str(data.get("reply", "")).strip(), "importance": clamp(data.get("importance")),
            "difficulty": clamp(data.get("difficulty")), "agent": agent, "target_file": str(data.get("target_file", "") or ""),
            "reason": str(data.get("reason", ""))[:120], "refined_prompt": str(data.get("refined_prompt") or prompt), "by": by}
    if kind == "task":
        if agent == "ollama":   # ollama non puo' modificare file
            agent = "kilo" if plan["difficulty"] <= 2 else "codex"
        if not usable(agent):
            agent = next((a for a in FALLBACK_ORDER if a != "ollama" and usable(a)), "ollama")
        plan["agent"] = agent
    return plan


def _extract_plan(text: str) -> dict:
    """L'ultimo oggetto JSON con 'kind' nell'output (codex/agy ripetono il prompt, che contiene un JSON d'esempio)."""
    dec, best = json.JSONDecoder(), None
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and "kind" in obj:
            best = obj
    if best is None:
        raise ValueError("no plan in output")
    return best


async def orchestrate(prompt: str, exclude=()) -> dict:
    """Claude (se ha ancora usage) decide tipo, importanza, difficolta' e destinatario; se no ollama potente; se no regole."""
    usage = ", ".join(f"{a}: " + ("EXHAUSTED" if exhausted(a) else f"{usage_left(a)}%" if usage_left(a) is not None else "unknown (assume plenty)")
                      for a in AGENTS if a != "ollama")
    q = ORCH_PROMPT.format(usage=usage, avail=", ".join(a for a in AGENTS if usable(a) and a not in exclude) or "ollama", tree=file_tree(), proj=cur_dir().name, mem=mem_block(boss()), boss=boss().upper(), prompt=prompt)
    attempts = []
    for a in boss_chain():
        if a == "claude":
            attempts.append(("claude", [shutil.which("claude") or "claude", "-p"], q, 150))
        elif a == "codex":
            attempts.append(("codex", [shutil.which("codex") or "codex", "exec", "--sandbox", "read-only", "-"], q, 180))
        elif a == "agy":
            attempts.append(("agy", [shutil.which("agy") or "agy", "-p", " ".join(q.split())], "", 180))
    if shutil.which("ollama") and await asyncio.to_thread(refresh_ollama):
        attempts.append(("ollama", [shutil.which("ollama"), "run", power_model()], q, 180))
    for by, cmd, stdin_q, tmo in attempts:
        text = ""
        try:
            text = await _capture(cmd, stdin_q, tmo, by)
            data = _extract_plan(text)
            return _norm_plan(data, prompt, by)
        except Exception as e:
            if isinstance(e, CodexCLIError) and e.exhausted:
                mark_exhausted(by)
            elif by in BOSS_CHAIN and by != "codex" and mood_of(text[-400:]) == "broke" and FAIL_RX.search(text[-400:]):
                mark_exhausted(by)                      # niente credito: il prossimo del giro fa da main
            detail = str(e) if by == "codex" and not isinstance(e, ValueError) else type(e).__name__
            message = f"Dispatcher failed ({detail}), trying the next option."
            if by == "codex":
                print(f"Codex {message}", file=sys.stderr, flush=True)
            await log(by, message, "err")
    h = heuristic_route(prompt)
    chat = is_chat(prompt)
    return _norm_plan({"kind": "chat" if chat else "task", "agent": h["agent"], "importance": 3, "difficulty": 3,
                       "target_file": h["target_file"], "reason": "rule-based fallback", "refined_prompt": prompt}, prompt, "rules")


CHAT_PREFIX = ("Reply in English only, briefly and naturally (max 2 sentences), like a friendly chat. The user may write in Italian. "
               "Plain text only: no markdown, no code blocks, no lists. "
               "You have full access to this computer: if the message actually asks you to do something, do it.\n\nMessage: ")
SAFE_PREFIX = ("You have full access to this computer and permission to read, create, edit and delete files and to run any command "
               "(git, npm, deploy included) needed for the request. Never answer that you cannot modify files: do the work. "
               f"The eldoria-web project is at {PROJECT_DIR.as_posix()}. Do what is asked below, nothing unrelated. "
               "If the message is only a question, just answer it. Always write your replies in English (the user may write in Italian). "
               "When you finish, reply with just ONE or TWO plain sentences saying what you did: no markdown, no code, no lists.\n\nRequest: ")


EN_TAIL = "\n\n(Your reply must be in English, plain text only.)"


async def handle_task(prompt: str, mode: str):
    m0 = NAME_RX.match(prompt)                      # "ollama ciao" = parla con ollama, il nome non fa parte del messaggio
    if m0 and mode == "auto":
        mode = m0.group(1).lower()
    if m0:
        prompt = prompt[m0.end():].strip() or prompt
    await log("you", prompt, "user")
    mc = mem_command(prompt, mode)
    if mc:                                          # "ricorda che...", "dimentica...", "cosa ricordi?", "chiamami ...": gestito qui, senza agenti
        who, reply = mc
        await broadcast({"type": "memory", "memory": mem_load()})
        await log(who, reply, "out")
        await set_state(who, "idle", reply[:140], "")
        return
    pj = find_project(prompt)
    CUR_DIR.set(pj)
    if pj:
        await log(boss(), f"Working in the project folder: {pj.name}", "sys")

    async def finish(who: str, ok: bool, text: str):
        text = plain(text) if text else ""
        if ok:
            text = text or "I finished the task."
            await log(who, text, "out")
            await set_state(who, "idle", text[:140], "")
        else:
            text = "I couldn't get this one done."
            await log(who, text, "err")
        if ok and not text.startswith("Hi"):
            asyncio.create_task(banter_event("done", who))
        await broadcast({"type": "done", "agent": who, "ok": ok, "task": prompt[:80], "summary": text if ok else ""})
        clog("task", who, ("finished: " if ok else "could not finish: ") + prompt[:110], text[:300] if ok else "")
        await asyncio.to_thread(push_all, who, ok, text if ok else prompt)

    if mode != "auto":                              # l'utente ha scelto lui l'agente
        if is_chat(prompt):
            who_chat = mode if mode in ("claude", "codex", "ollama") else next((a for a in ("claude", "codex") if usable(a)), "ollama")
            if who_chat == "ollama" and not is_available("ollama"):
                who_chat = next((a for a in ("claude", "codex") if is_available(a)), "claude")
            who, ok = await run_with_fallback(who_chat, CHAT_PREFIX + prompt + EN_TAIL, "", chat=True)
            await finish(who, ok, " ".join(last_output.get(who, [])[-6:]) if ok else "")
            return
        if mode == "ollama":                        # il modello locale non tocca i file: il lavoro va a un collega
            mode = next((a for a in FALLBACK_ORDER if a != "ollama" and usable(a)), "ollama")
        m = FILE_RX.search(prompt)
        who, ok = await run_with_fallback(mode, SAFE_PREFIX + prompt + EN_TAIL, norm_target(m.group(0)) if m else "")
        await finish(who, ok, await summarize(who, prompt) if ok else "")
        return

    # --- modalita' automatica: decide il "main" (claude; senza credito codex; poi agy) ---
    main = await announce_boss()
    await set_state(main, "working", "Reading your request and deciding who should take it...", prompt[:80], mood="")
    plan = await orchestrate(prompt)
    by = plan["by"] if plan["by"] in AGENTS else main
    for a in {main, by}:
        await set_state(a, "idle", "Decision made!", "")
    if plan["kind"] == "chat":
        await finish(by, True, plan["reply"] or (f"Hi {mem_name()}! How can I help?" if mem_name() else "Hi! How can I help?"))
        return
    agent, target, refined = plan["agent"], norm_target(plan["target_file"]), plan["refined_prompt"]
    await broadcast({"type": "dispatch", "by": by, "agent": agent, "importance": plan["importance"], "difficulty": plan["difficulty"],
                     "reason": plan["reason"]})
    asyncio.create_task(chatter(by, agent, f"This one is yours: {plan['reason'] or 'please take it'} (priority {plan['importance']}/5, difficulty {plan['difficulty']}/5).", "dispatch"))
    await log(by, f"Dispatch → {agent.upper()}  ·  importance {plan['importance']}/5  ·  difficulty {plan['difficulty']}/5  ·  {plan['reason']}", "sys")
    await set_state(agent, bubble=f"New task from the boss! ({plan['reason']})")
    who, ok = await run_with_fallback(agent, SAFE_PREFIX + refined + EN_TAIL, target, difficulty=plan["difficulty"])
    await finish(who, ok, await summarize(who, prompt) if ok else "")



# ----------------------------- REGISTRO DELLE MODIFICHE: cosa e' stato fatto, quando e da chi (si apre col bottone "History") -----------------------------
CLOG_FILE = HERE / ".hq_changelog.json"
CLOG_KEEP = 1500
_clog_lock = __import__("threading").Lock()


def clog_load() -> list:
    try:
        d = json.loads(CLOG_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def clog(kind: str, by: str, text: str, detail: str = "", builder: str = "") -> dict:
    """Aggiunge una voce: kind = world | task | settings | memory; by = agente o "luca"; il sito la riceve in diretta."""
    e = {"id": f"{int(time.time() * 1000):x}", "at": int(time.time()), "kind": kind, "by": by, "text": text[:300], "detail": (detail or "")[:400]}
    if builder and builder != by:
        e["builder"] = builder
    try:
        with _clog_lock:
            d = clog_load()
            d.append(e)
            CLOG_FILE.write_text(json.dumps(d[-CLOG_KEEP:], ensure_ascii=False), encoding="utf-8")
    except Exception as ex:
        print("clog:", ex, file=sys.stderr, flush=True)
    try:
        asyncio.get_running_loop().create_task(broadcast({"type": "changelog", "entry": e}))
    except RuntimeError:
        pass
    return e


@app.get("/api/changelog")
async def api_changelog(kind: str = "", limit: int = 400):
    d = clog_load()
    if kind:
        d = [e for e in d if e.get("kind") == kind]
    return d[-max(1, min(CLOG_KEEP, limit)):][::-1]


# ----------------------------- CHAT TRA AGENTI (seconda bolla): cosa si dicono fra loro -----------------------------
CHATTER_FILE = HERE / ".hq_chatter.json"
CHATTER_KEEP = 120
try:
    chatter_hist: list[dict] = json.loads(CHATTER_FILE.read_text(encoding="utf-8"))[-CHATTER_KEEP:]
except Exception:
    chatter_hist = []


async def chatter(frm: str, to: str, text: str, topic: str = ""):
    """Un messaggio fra agenti (to = un agente oppure "all"). Va nella seconda chat e resta salvato."""
    msg = {"id": f"{int(time.time() * 1000):x}{random.randrange(16):x}", "from": frm, "to": to, "text": text[:400], "at": int(time.time()), "topic": topic}
    chatter_hist.append(msg)
    del chatter_hist[:-CHATTER_KEEP]
    try:
        CHATTER_FILE.write_text(json.dumps(chatter_hist, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    await broadcast({"type": "chatter", "msg": msg})


@app.get("/api/chatter")
async def api_chatter():
    return chatter_hist


# ----------------------------- MONDO: gli agenti costruiscono, abbelliscono le scrivanie e allargano l'isola -----------------------------
# Tutto e' persistente (.hq_world.json) e i PARAMETRI stanno in .hq_world_settings.json (modificabili dal pannello "World").
# Costo: le idee le propone SOLO il modello locale (ollama, gratis) con un prompt minuscolo e un tetto di chiamate al giorno;
# finito il tetto (o senza ollama) si sceglie a caso, a costo zero. Claude/Codex/Agy non vengono MAI usati per costruire.
WORLD_FILE = HERE / ".hq_world.json"
WORLD_SET_FILE = HERE / ".hq_world_settings.json"
WORLD_BAK = HERE / ".hq_world_backup.json"
WORLD_DEFAULTS = {
    "enabled": True,              # gli agenti costruiscono da soli
    "interval_min_s": 420,        # fra una costruzione e la successiva: a caso tra min e max (7-20 min)
    "interval_max_s": 1200,
    "ai_calls_per_day": 12,       # tetto di chiamate al modello locale per le idee (poi: scelta casuale, 0 costo)
    "builders": ["ollama", "kilo"],  # chi "esegue" nella storia; il calcolo vero e' sempre ollama locale o a caso
    "only_when_quiet": True,      # niente costruzioni mentre qualcuno lavora a un task
    "watchers_only": False,       # False = costruiscono e chiacchierano anche a pagina chiusa (True = solo se qualcuno guarda)
    "max_island_level": 3,        # l'isola cresce da 10x10 fino a (10 + 2*livello)
    "max_items_per_season": 18,   # costruzioni per stagione
    "max_desk_decos": 3,          # abbellimenti per scrivania (oltre al tappeto)
    "island_growth_chance": 0.12, # probabilita' che una costruzione sia un ampliamento (quando serve spazio)
    "desk_chance": 0.30,          # probabilita' che sia un abbellimento di scrivania
}
WORLD_LIMITS = {"interval_min_s": (60, 86400), "interval_max_s": (60, 172800), "ai_calls_per_day": (0, 500),
                "max_island_level": (0, 5), "max_items_per_season": (0, 60), "max_desk_decos": (0, 6),
                "island_growth_chance": (0.0, 1.0), "desk_chance": (0.0, 1.0)}
BUILD_CATALOG = {   # cosa si puo' costruire in ogni stagione (disegnato dal client)
    "winter": ["snowman", "pine", "gift", "xtree", "bench", "campfire", "lamp"],
    "autumn": ["atree", "pumpkin", "hay", "lamp", "bench", "campfire", "leafpile", "fence"],
    "summer": ["palm", "umbrella", "castle", "board", "bench", "towel", "lamp"],
    "spring": ["ctree", "shroom", "flower", "flowerbed", "bench", "lamp", "fence"],
}
KIND_LABEL = {"snowman": "snowman", "pine": "pine tree", "gift": "pile of gifts", "xtree": "decorated tree", "bench": "bench", "campfire": "campfire",
              "lamp": "lantern post", "atree": "autumn tree", "pumpkin": "pumpkin", "hay": "hay bale", "leafpile": "leaf pile", "fence": "little fence",
              "palm": "palm tree", "umbrella": "beach umbrella", "castle": "sand castle", "board": "surfboard", "towel": "beach towel",
              "ctree": "cherry tree", "shroom": "mushroom", "flower": "flower", "flowerbed": "flower bed"}
DESK_DECOS = ["plant", "mug", "lamp", "books", "flag", "garland", "cactus", "rug"]
DECO_LABEL = {"plant": "little plant", "mug": "steaming mug", "lamp": "desk lamp", "books": "stack of books", "flag": "pennant",
              "garland": "string of lights", "cactus": "tiny cactus", "rug": "rug"}
ZONES = ["plaza", "edge", "desk"]
_world_lock = __import__("threading").Lock()
_world_busy = [False]


def world_settings() -> dict:
    try:
        d = json.loads(WORLD_SET_FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    out = dict(WORLD_DEFAULTS)
    for k, v in d.items():
        if k in WORLD_DEFAULTS and type(v) == type(WORLD_DEFAULTS[k]) or (k in WORLD_DEFAULTS and isinstance(WORLD_DEFAULTS[k], float) and isinstance(v, int)):
            out[k] = v
    for k, (lo, hi) in WORLD_LIMITS.items():
        out[k] = type(WORLD_DEFAULTS[k])(max(lo, min(hi, out[k])))
    out["builders"] = [b for b in out["builders"] if b in ("ollama", "kilo")] or ["ollama"]
    if out["interval_max_s"] < out["interval_min_s"]:
        out["interval_max_s"] = out["interval_min_s"]
    return out


def world_settings_save(patch: dict) -> dict:
    cur = world_settings()
    for k, v in (patch or {}).items():
        if k in WORLD_DEFAULTS:
            cur[k] = v
    cur = {k: cur[k] for k in WORLD_DEFAULTS}
    WORLD_SET_FILE.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return world_settings()


def world_fresh() -> dict:
    return {"island": 0, "seq": 0, "items": [], "desk": {a: [] for a in AGENTS}, "log": [], "ai": {"day": "", "calls": 0, "total": 0}, "next_at": 0}


def world_load() -> dict:
    try:
        w = json.loads(WORLD_FILE.read_text(encoding="utf-8"))
    except Exception:
        w = {}
    f = world_fresh()
    for k in f:
        w.setdefault(k, f[k])
    for a in AGENTS:
        w["desk"].setdefault(a, [])
    return w


def world_save(w: dict):
    with _world_lock:
        WORLD_FILE.write_text(json.dumps(w, ensure_ascii=False, indent=1), encoding="utf-8")


def world_view() -> dict:
    w, s = world_load(), world_settings()
    season = season_name()
    return {"island": w["island"], "items": w["items"], "desk": w["desk"], "log": w["log"][-30:], "settings": s, "season": season,
            "catalog": BUILD_CATALOG, "next_at": w["next_at"], "ai": w["ai"],
            "caps": {"items": s["max_items_per_season"], "level": s["max_island_level"], "desk": s["max_desk_decos"]}, "has_backup": WORLD_BAK.exists()}


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _ai_budget_ok(w: dict, s: dict) -> bool:
    if w["ai"].get("day") != _today():
        w["ai"] = {"day": _today(), "calls": 0, "total": w["ai"].get("total", 0)}
    return w["ai"]["calls"] < s["ai_calls_per_day"]


def _propose_ollama(author: str, season: str, action: str, options: list[str], extra: str = "") -> dict | None:
    """Una sola chiamata minuscola al modello LOCALE (nessun costo in token a pagamento)."""
    import urllib.request
    if not OLLAMA_MODEL or not shutil.which("ollama"):
        return None
    zones = "plaza (middle), edge (outer border) or desk (near a desk)"
    if action == "item":
        q = (f"You are {author}, a tiny pixel-art helper on a floating island in {season}. Choose ONE thing to build for fun and a zone. "
             f"Things: {', '.join(options)}. Zones: {zones}. {extra}Reply ONLY with JSON like {{\"kind\":\"{options[0]}\",\"zone\":\"edge\"}}")
    else:
        q = (f"You are {author}, a tiny pixel-art helper in {season}. Pick ONE decoration for your desk. Options: {', '.join(options)}. "
             f"{extra}Reply ONLY with JSON like {{\"deco\":\"{options[0]}\"}}")
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/generate", method="POST", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"model": OLLAMA_MODEL, "prompt": q, "stream": False, "format": "json",
                                                      "options": {"num_predict": 40, "temperature": 0.9}}).encode())
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(json.load(r).get("response", "{}"))
    except Exception:
        return None


def _least_used(options: list[str], used: list[str]) -> str:
    low = min(used.count(o) for o in options)
    return random.choice([o for o in options if used.count(o) == low])


async def world_build(force: bool = False, author: str = "", season: str = "") -> dict | None:
    """Una costruzione: sceglie l'autore, l'azione (oggetto / abbellimento scrivania / ampliamento isola), chiede l'idea (locale o a caso), salva e annuncia."""
    if _world_busy[0]:
        return None
    _world_busy[0] = True
    try:
        s, w = world_settings(), world_load()
        season = season if season in BUILD_CATALOG else season_name()
        pool = [a for a in AGENTS if state[a]["status"] == "idle" and state[a].get("mood") not in ("error", "broke", "annoyed") and is_available(a)]
        if author and author in AGENTS:
            pool = [author]
        if not pool:
            return None
        who = random.choice(pool)
        items_now = [i for i in w["items"] if i.get("season") == season]
        can_item = len(items_now) < s["max_items_per_season"]
        can_desk = len(w["desk"].get(who, [])) < s["max_desk_decos"] + (0 if "rug" in w["desk"].get(who, []) else 1)
        can_island = w["island"] < s["max_island_level"] and len(items_now) >= 4 + 4 * w["island"]
        acts = []
        if can_item: acts += ["item"] * 6
        if can_desk: acts += ["desk"] * max(1, round(10 * s["desk_chance"]))
        if can_island: acts += ["island"] * max(1, round(10 * s["island_growth_chance"]))
        if not acts:
            return None
        action = random.choice(acts)
        builder = random.choice(s["builders"])
        if builder == who:
            builder = who
        use_ai = _ai_budget_ok(w, s)
        ev = {"by": who, "builder": builder, "season": season, "action": action, "at": int(time.time()), "ai": False}
        if action == "item":
            opts = BUILD_CATALOG[season]
            used = [i["kind"] for i in items_now]
            pick = None
            if use_ai:
                pick = await asyncio.to_thread(_propose_ollama, who, season, "item", opts, f"Already built here: {', '.join(sorted(set(used))) or 'nothing'}. Prefer something new. ")
                if pick is not None:
                    w["ai"]["calls"] += 1; w["ai"]["total"] += 1; ev["ai"] = True
            kind = pick.get("kind") if isinstance(pick, dict) and pick.get("kind") in opts else _least_used(opts, used)
            if used.count(kind) >= 3:
                kind = _least_used(opts, used)
            zone = pick.get("zone") if isinstance(pick, dict) and pick.get("zone") in ZONES else random.choice(["plaza", "edge", "edge", "desk"])
            if zone == "desk":
                zone = "desk:" + random.choice(AGENTS if who not in AGENTS else [who, who, random.choice(AGENTS)])
            w["seq"] += 1
            it = {"id": f"i{w['seq']}", "kind": kind, "season": season, "zone": zone, "seed": random.getrandbits(31), "by": who, "builder": builder, "at": ev["at"]}
            w["items"].append(it)
            ev.update({"kind": kind, "zone": zone, "id": it["id"], "text": f"built a {KIND_LABEL.get(kind, kind)}"})
        elif action == "desk":
            owner = who if random.random() < 0.8 else random.choice(AGENTS)
            have = w["desk"].get(owner, [])
            opts = [d for d in DESK_DECOS if d not in have] or []
            if not opts:
                return None
            pick = None
            if use_ai:
                pick = await asyncio.to_thread(_propose_ollama, who, season, "desk", opts, f"Your desk already has: {', '.join(have) or 'nothing'}. ")
                if pick is not None:
                    w["ai"]["calls"] += 1; w["ai"]["total"] += 1; ev["ai"] = True
            deco = pick.get("deco") if isinstance(pick, dict) and pick.get("deco") in opts else random.choice(opts)
            w["desk"].setdefault(owner, []).append(deco)
            ev.update({"deco": deco, "owner": owner, "text": f"added a {DECO_LABEL.get(deco, deco)} to {META_NAME.get(owner, owner)}'s desk"})
        else:
            w["island"] += 1
            ev.update({"level": w["island"], "text": f"made the island bigger (level {w['island']})"})
        w["log"].append(ev)
        del w["log"][:-60]
        w["next_at"] = time.time() + random.uniform(s["interval_min_s"], max(s["interval_min_s"], s["interval_max_s"]))
        world_save(w)
    finally:
        _world_busy[0] = False
    clog("world", ev["by"], ev.get("text", ""), f"{ev['season']} · {'idea from the local model' if ev.get('ai') else 'random pick'}", ev.get("builder", ""))
    await world_announce(ev)
    return ev


def _wlabel(ev: dict) -> str:
    if ev["action"] == "item":
        return KIND_LABEL.get(ev["kind"], ev["kind"])
    if ev["action"] == "desk":
        return DECO_LABEL.get(ev["deco"], ev["deco"])
    return "bigger island"


async def world_announce(ev: dict):
    """Racconta la costruzione nella chat fra agenti (e nei fumetti) e avvisa il sito."""
    who, bld, nm = ev["by"], ev["builder"], META_NAME
    label = _wlabel(ev)
    try:
        if ev["action"] == "island":
            ask = random.choice(["There's no room left, let's make the island bigger!", "Everyone's cramped. Shall we stretch the island?", "I'd love more space for all of us!"])
        elif ev["action"] == "desk":
            owner = ev["owner"]
            ask = f"{'My' if owner == who else nm[owner] + chr(39) + 's'} desk looks a bit plain. Could we add a {label}?"
        else:
            where = {"plaza": "in the middle", "edge": "by the edge"}.get(ev["zone"].split(":")[0], f"near {nm.get(ev['zone'].split(':')[-1], 'a desk')}'s desk")
            ask = random.choice([f"I'd love a {label} {where}.", f"What about a {label} {where}?", f"Let's build a {label} {where}!"])
        if bld != who:
            await say(who, ask, 7, to=bld)
            await asyncio.sleep(3)
            await say(bld, random.choice([f"Sure, {nm[who]}! On it.", f"Leave it to me, {nm[who]}.", "Ooh, nice idea. Building now!"]), 7, to=who)
            await asyncio.sleep(3)
        else:
            await say(who, ask.replace("I'd love", "I'll build").replace("What about", "I'll build").replace("Let's build", "I'll build"), 7, to="all")
            await asyncio.sleep(2)
        await broadcast({"type": "world", "world": world_view(), "event": ev})
        await asyncio.sleep(2)
        done = random.choice([f"There! A {label}. Lovely.", f"Ta-da! {label.capitalize()} ready.", "Done! Looks great."]) if ev["action"] != "island" else random.choice(["Stretching the edges... done! More room.", "There, the island grew!"])
        await say(bld, done, 7, to=who if bld != who else "all")
        if bld != who:
            await asyncio.sleep(2)
            await say(who, random.choice([f"Thank you, {nm[bld]}!", "Perfect, I love it.", "Wonderful!"]), 6, to=bld)
    except Exception:
        await broadcast({"type": "world", "world": world_view(), "event": ev})


async def world_loop():
    """Ogni 30 s controlla se e' ora di costruire qualcosa (rispettando i parametri)."""
    await asyncio.sleep(45)
    while True:
        try:
            s, w = world_settings(), world_load()
            if w["next_at"] == 0:
                w["next_at"] = time.time() + random.uniform(60, s["interval_min_s"]); world_save(w)
            due = time.time() >= w["next_at"]
            quiet = not (s["only_when_quiet"] and any(state[a]["status"] in ("working", "waiting") for a in AGENTS))
            watched = bool(clients) or not s["watchers_only"]
            if s["enabled"] and due and quiet and watched:
                await world_build()
        except Exception as e:
            print("world_loop:", e, file=sys.stderr, flush=True)
        await asyncio.sleep(30)


@app.get("/api/world")
async def api_world():
    return world_view()


@app.post("/api/world/settings")
async def api_world_settings(body: dict):
    old = world_settings(); new = world_settings_save(body)
    ch = [f"{k}: {old[k]} → {new[k]}" for k in new if new[k] != old.get(k)]
    if ch:
        clog("settings", "luca", "changed the World settings", "; ".join(ch))
    v = world_view(); await broadcast({"type": "world", "world": v}); return v


@app.post("/api/world/build")
async def api_world_build(body: dict = None):
    body = body or {}
    ev = await world_build(force=True, author=str(body.get("agent", "")), season=str(body.get("season", "")))
    return {"ok": bool(ev), "event": ev, "world": world_view()}


@app.post("/api/world/undo-reset")
async def api_world_undo_reset():
    if not WORLD_BAK.exists():
        return world_view()
    w = json.loads(WORLD_BAK.read_text(encoding="utf-8")); world_save(w); WORLD_BAK.unlink()
    clog("world", "luca", "undid the world reset: everything was restored")
    v = world_view(); await broadcast({"type": "world", "world": v, "reset": True}); return v


@app.post("/api/world/reset")
async def api_world_reset():
    try:
        WORLD_BAK.write_text(WORLD_FILE.read_text(encoding="utf-8"), encoding="utf-8")      # copia di sicurezza: si puo' annullare
    except Exception:
        pass
    w = world_fresh(); world_save(w)
    clog("world", "luca", "reset the whole world (island, objects and desk extras erased)", "can be undone from the World panel")
    v = world_view(); await broadcast({"type": "world", "world": v, "reset": True}); return v


# ----------------------------- NOTIFICHE PUSH (anche a telefono bloccato / app chiusa) -----------------------------
PUSH_FILE = HERE / ".hq_push.json"
_push_lock = __import__("threading").Lock()


def _push_load() -> dict:
    if PUSH_FILE.exists():
        return json.loads(PUSH_FILE.read_text(encoding="utf-8"))
    return {}


def _push_save(d: dict):
    PUSH_FILE.write_text(json.dumps(d), encoding="utf-8")


def push_keys() -> dict:
    """Chiavi VAPID: create una volta sola e conservate."""
    with _push_lock:
        d = _push_load()
        if "private_pem" not in d:
            from py_vapid import Vapid
            from cryptography.hazmat.primitives import serialization
            import base64
            v = Vapid(); v.generate_keys()
            d["private_pem"] = v.private_pem().decode()
            pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            d["public"] = base64.urlsafe_b64encode(pub).decode().rstrip("=")
            d["subs"] = []
            _push_save(d)
        return d


def season_name() -> str:
    m = time.localtime().tm_mon
    return "winter" if m == 12 or m < 3 else "spring" if m < 6 else "summer" if m < 9 else "autumn"


PUSH_TITLES = {"winter": "🎄 Agent HQ", "spring": "🌸 Agent HQ", "summer": "🏖️ Agent HQ", "autumn": "🍂 Agent HQ"}


def push_all(agent: str, ok: bool, task: str):
    d = push_keys()
    if not d.get("subs"):
        return
    from pywebpush import webpush, WebPushException
    body = f"{agent.upper()} finished: {task[:140]}" if ok else f"{agent.upper()} could not finish: {task[:90]}"
    payload = json.dumps({"title": PUSH_TITLES[season_name()], "body": body, "season": season_name(), "ok": ok})
    keep = []
    for sub in d["subs"]:
        try:
            webpush(sub, payload, vapid_private_key=d["private_pem"], vapid_claims={"sub": "mailto:agent-hq@example.com"}, ttl=3600)
            keep.append(sub)
        except WebPushException as e:
            if getattr(e.response, "status_code", 0) not in (404, 410):
                keep.append(sub)
        except Exception:
            keep.append(sub)
    if len(keep) != len(d["subs"]):
        with _push_lock:
            d2 = _push_load(); d2["subs"] = keep; _push_save(d2)


@app.get("/api/push/key")
async def api_push_key():
    return {"key": (await asyncio.to_thread(push_keys))["public"]}


@app.post("/api/push/sub")
async def api_push_sub(request: Request):
    sub = await request.json()
    await asyncio.to_thread(push_keys)
    with _push_lock:
        d = _push_load()
        d["subs"] = [x for x in d["subs"] if x.get("endpoint") != sub.get("endpoint")] + [sub]
        _push_save(d)
    return {"ok": True, "n": len(d["subs"])}


@app.post("/api/push/test")
async def api_push_test():
    await asyncio.to_thread(push_all, "claude", True, "Test notification")
    return {"ok": True}


SW_JS = """self.addEventListener('install',e=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(clients.claim()));
self.addEventListener('push',e=>{let d={};try{d=e.data.json()}catch(_){}
 const em={winter:'🔔',spring:'🌸',summer:'🏖️',autumn:'🍂'}[d.season]||'🔔';
 e.waitUntil(self.registration.showNotification(d.title||'Agent HQ',{body:d.body||'',tag:'hq-done',renotify:true,
  vibrate:d.season==='winter'?[120,60,120,60,120,60,300]:[200,100,200],
  icon:'data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><text y=".9em" font-size="90">'+em+'</text></svg>')}))});
self.addEventListener('notificationclick',e=>{e.notification.close();
 e.waitUntil(clients.matchAll({type:'window',includeUncontrolled:true}).then(l=>l.length?l[0].focus():clients.openWindow('./')))});
"""


@app.get("/sw.js")
async def sw():
    from fastapi.responses import Response
    return Response(SW_JS, media_type="application/javascript", headers={"Cache-Control": "no-store"})


# ----------------------------- VOCI NEURALI (edge-tts, gratis) -----------------------------
TTS_VOICES = {   # tutte inglesi; Agy e' una donna
    "ollama": ("en-GB-RyanNeural", "+0%", "+0Hz"),
    "kilo": ("en-US-BrianMultilingualNeural", "+4%", "+0Hz"),
    "codex": ("en-US-AndrewMultilingualNeural", "+0%", "+0Hz"),
    "claude": ("en-AU-WilliamMultilingualNeural", "+0%", "+0Hz"),
    "agy": ("en-US-AvaMultilingualNeural", "+4%", "+2Hz"),
    "santa": ("en-US-ChristopherNeural", "-12%", "-14Hz"),
}
TTS_DIR = HERE / ".tts_cache"


@app.get("/api/tts")
async def api_tts(agent: str, text: str):
    import hashlib
    from fastapi.responses import FileResponse, Response
    import edge_tts
    voice, rate, pitch = TTS_VOICES.get(agent, TTS_VOICES["claude"])
    text = re.sub(r"\s+", " ", text)[:300]
    TTS_DIR.mkdir(exist_ok=True)
    f = TTS_DIR / (hashlib.sha1(f"{voice}{rate}{pitch}{text}".encode()).hexdigest() + ".mp3")
    if not f.exists():
        try:
            await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(str(f))
        except Exception:
            return Response(status_code=503)
    return FileResponse(f, media_type="audio/mpeg", headers={"Cache-Control": "max-age=86400"})


@app.get("/")
async def index():
    return HTMLResponse((HERE / "index.html").read_text(encoding="utf-8"))


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not _is_local(ws.scope, ws.headers, ws.client):
        origin = ws.headers.get("origin", "")
        same = origin.split("://")[-1].split("/")[0] == ws.headers.get("host", "x")
        ip = ws.headers.get("x-forwarded-for", "").split(",")[0].strip() or (ws.client.host if ws.client else "?")
        if not same or not auth.device_for(ws.cookies.get(auth.COOKIE), ws.headers.get("user-agent", ""), ip):
            await ws.close(code=1008)
            return
    await ws.accept()
    clients.add(ws)
    await ws.send_text(json.dumps({"type": "init", "state": state, "project": str(PROJECT_DIR),
                                   "model": OLLAMA_MODEL, "agents": AGENTS,
                                   "available": {a: is_available(a) for a in AGENTS}, "usage": usage_info(),
                                   "locks": [{"file": f, "agent": a} for f, a in locked_by.items()], "memory": mem_load(),
                                   "annoyance": {a: round(annoy_now(a)) for a in AGENTS},
                                   "world": world_view(), "chatter": chatter_hist[-60:]}))
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            if msg.get("type") == "task" and str(msg.get("prompt", "")).strip():
                mode = msg.get("mode", "auto")
                th = asyncio.create_task(handle_task(msg["prompt"].strip(), mode if mode in AGENTS else "auto"))
                task_handles.add(th)
                th.add_done_callback(task_handles.discard)
            elif msg.get("type") == "stop":
                asyncio.create_task(stop_all())
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)


if __name__ == "__main__":
    if sys.stdout is None or sys.stderr is None:  # pythonw (avvio automatico): niente console -> log su file
        _log = open(HERE / "hq.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or _log
        sys.stderr = sys.stderr or _log
    if not OLLAMA_MODEL:
        OLLAMA_MODEL = detect_ollama_model()
    print(f"Agent HQ  |  progetto: {PROJECT_DIR}  |  modello Ollama: {OLLAMA_MODEL or 'NESSUNO (router euristico)'}")
    print(f"Apri http://{HOST}:{PORT}")
    first_pw = auth.ensure()
    if first_pw:
        print("PASSWORD (mostrata una volta sola):", first_pw)
    print(f"Locale (senza password): http://127.0.0.1:{LOCAL_PORT}  |  da fuori (con login): porta {PUBLIC_PORT}")

    async def serve_both():
        asyncio.create_task(usage_loop())
        asyncio.create_task(banter_loop())
        asyncio.create_task(world_loop())
        cfgs = [uvicorn.Config(app, host=HOST, port=p, log_level="warning") for p in (PUBLIC_PORT, LOCAL_PORT)]
        await asyncio.gather(*(uvicorn.Server(c).serve() for c in cfgs))
    asyncio.run(serve_both())
