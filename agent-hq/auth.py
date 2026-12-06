"""Accesso protetto per Agent HQ quando e' raggiunto da internet (Tailscale Funnel).

- Password richiesta SOLO la prima volta su ogni dispositivo.
- Dopo il login il dispositivo riceve un cookie lungo e casuale (HttpOnly, Secure, SameSite=Strict),
  legato al suo User-Agent: se il cookie viene copiato su un altro browser/dispositivo non vale.
- Elenco dei dispositivi riconosciuti, con revoca.
- Anti forza bruta: blocco dopo troppi tentativi sbagliati.

Per cambiare la password (e scollegare tutti i dispositivi):  python auth.py reset
"""
import hashlib
import hmac
import json
import secrets
import sys
import time
from pathlib import Path

STORE = Path(__file__).resolve().parent / ".hq_auth.json"
COOKIE = "hq_dev"
COOKIE_MAX_AGE = 365 * 24 * 3600
MAX_FAILS_IP, MAX_FAILS_ALL, WINDOW = 5, 12, 15 * 60

_fails_ip: dict[str, list[float]] = {}
_fails_all: list[float] = []


def _load() -> dict:
    if STORE.exists():
        return json.loads(STORE.read_text(encoding="utf-8"))
    return {}


def _save(d: dict):
    STORE.write_text(json.dumps(d, indent=1), encoding="utf-8")


def _hash_pw(pw: str, salt: bytes) -> str:
    return hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def reset_password() -> str:
    """Genera una nuova password, scollega tutti i dispositivi. Ritorna la password in chiaro."""
    pw = "-".join(secrets.token_hex(2) for _ in range(5))  # es. a3f1-9c20-77be-0d4a-51e9
    salt = secrets.token_bytes(16)
    _save({"salt": salt.hex(), "pw": _hash_pw(pw, salt), "devices": {}, "log": []})
    return pw


def ensure() -> str | None:
    """Se non esiste una password la crea e la ritorna (mostrata una volta sola)."""
    if not _load().get("pw"):
        return reset_password()
    return None


def _ua_hash(ua: str) -> str:
    return hashlib.sha256((ua or "").encode()).hexdigest()


def _label(ua: str) -> str:
    u = ua or ""
    for k, v in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
                 ("Macintosh", "Mac"), ("Linux", "Linux")):
        if k in u:
            return v + (" · Chrome" if "Chrome" in u else " · Safari" if "Safari" in u else "")
    return "Dispositivo sconosciuto"


def _log(d: dict, text: str):
    d.setdefault("log", []).append({"t": time.time(), "text": text})
    d["log"] = d["log"][-60:]


def locked(ip: str) -> bool:
    now = time.time()
    _fails_ip[ip] = [t for t in _fails_ip.get(ip, []) if now - t < WINDOW]
    _fails_all[:] = [t for t in _fails_all if now - t < WINDOW]
    return len(_fails_ip[ip]) >= MAX_FAILS_IP or len(_fails_all) >= MAX_FAILS_ALL


def login(password: str, ua: str, ip: str) -> str | None:
    """Ritorna il valore del cookie se la password e' giusta, altrimenti None."""
    d = _load()
    ok = False
    try:
        ok = hmac.compare_digest(_hash_pw(password or "", bytes.fromhex(d["salt"])), d["pw"])
    except Exception:
        pass
    if not ok:
        _fails_ip.setdefault(ip, []).append(time.time())
        _fails_all.append(time.time())
        _log(d, f"Password errata da {ip} ({_label(ua)})")
        _save(d)
        return None
    dev_id, token = secrets.token_hex(6), secrets.token_urlsafe(32)
    d["devices"][dev_id] = {"th": hashlib.sha256(token.encode()).hexdigest(), "uah": _ua_hash(ua), "label": _label(ua),
                            "ip": ip, "created": time.time(), "last": time.time()}
    _log(d, f"Nuovo dispositivo riconosciuto: {_label(ua)} da {ip}")
    _save(d)
    return f"{dev_id}.{token}"


def device_for(cookie_value: str | None, ua: str, ip: str = "") -> str | None:
    """Id del dispositivo se il cookie e' valido E l'User-Agent e' quello registrato, altrimenti None."""
    if not cookie_value or "." not in cookie_value:
        return None
    dev_id, token = cookie_value.split(".", 1)
    d = _load()
    dev = d.get("devices", {}).get(dev_id)
    if not dev:
        return None
    if not hmac.compare_digest(dev["th"], hashlib.sha256(token.encode()).hexdigest()):
        return None
    if dev["uah"] != _ua_hash(ua):
        _log(d, f"Cookie del dispositivo {dev['label']} usato da un browser diverso ({ip}): RIFIUTATO")
        _save(d)
        return None
    if time.time() - dev.get("last", 0) > 600:  # aggiorna "ultimo accesso" al massimo ogni 10 minuti
        dev["last"], dev["ip"] = time.time(), ip or dev["ip"]
        _save(d)
    return dev_id


def devices() -> list[dict]:
    d = _load()
    return [{"id": i, "label": v["label"], "ip": v["ip"], "created": v["created"], "last": v["last"]}
            for i, v in d.get("devices", {}).items()]


def revoke(dev_id: str) -> bool:
    d = _load()
    if dev_id in d.get("devices", {}):
        _log(d, f"Dispositivo {d['devices'][dev_id]['label']} scollegato")
        del d["devices"][dev_id]
        _save(d)
        return True
    return False


def recent_log() -> list[dict]:
    return _load().get("log", [])[-15:]


LOGIN_HTML = """<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent HQ</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0e1020;color:#e8ecff;font:16px system-ui}
form{background:#171a30;border:1px solid #2c3158;border-radius:12px;padding:26px;width:min(92vw,340px);text-align:center}
h1{font-size:18px;margin:0 0 6px}p{color:#8d95c4;font-size:13px;margin:0 0 16px}
input{width:100%;padding:12px;border-radius:8px;border:1px solid #2c3158;background:#0e1124;color:#e8ecff;font:inherit;margin-bottom:12px}
button{width:100%;padding:12px;border:0;border-radius:8px;background:#c0392b;color:#fff;font:700 15px system-ui}
.e{color:#ff7b7b;font-size:13px;min-height:18px;margin-top:10px}</style></head><body>
<form method="post" action="login"><h1>🎄 Agent HQ</h1>
<p>Nuovo dispositivo: inserisci la password. Non ti verra' piu' chiesta su questo telefono.</p>
<input type="password" name="password" placeholder="Password" autocomplete="current-password" autofocus required>
<button>Entra</button><div class="e">__ERR__</div></form></body></html>"""

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "reset":
        print("Nuova password:", reset_password(), "(tutti i dispositivi sono stati scollegati)")
    else:
        print(__doc__)
