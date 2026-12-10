"""Connecteur Claude : UniC AI vu depuis Claude (claude.ai, Claude sur téléphone et ordinateur, Claude Code).

Protocole MCP (« Model Context Protocol », transport HTTP simple) sur `/mcp`, sans dépendance nouvelle.
Claude se connecte avec l'e-mail et le mot de passe du patron (OAuth 2.1 + PKCE, le standard des connecteurs Claude) :
le jeton remis à Claude est une session ordinaire de `auth.py` (visible dans « Appareils », révocable comme les autres).

Règles (AGENTS.md) :
- Claude n'a que des outils de LECTURE et de BROUILLON (devis, factures, bons de livraison) : rien n'est envoyé,
  publié, payé, supprimé ni planifié depuis Claude. Ces gestes restent des clics du patron dans l'appli.
- Les outils sont ceux de l'assistant (`agent.AgentSession`) : un seul moteur, pas de second calcul ni de second PDF.
- Le connecteur se coupe d'un réglage (`claude_connector` = « 0 ») : `/mcp` répond alors 403.
- Seules les adresses de retour de Claude (claude.ai, claude.com) et celle de l'ordinateur lui-même (Claude Code sur le PC,
  `http://localhost`) sont acceptées : un autre site ne peut pas obtenir de jeton.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import secrets
import threading
import time
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import __version__, ratelimit
from app.database import SessionLocal, get_db
from app.models import AppSetting

logger = logging.getLogger("unic.mcp")

router = APIRouter(tags=["claude"])       # routes publiques du protocole (hors /api)
api_router = APIRouter(tags=["claude"])   # réglage, derrière le code d'accès de /api

SETTING_KEY = "claude_connector"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
REDIRECT_HOSTS = ("claude.ai", "claude.com")   # retour OAuth : Claude seulement
# Claude Code installé sur le PC revient vers l'ordinateur lui-même (« loopback », RFC 8252) : seule cette machine reçoit le code.
LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
CODE_SECONDS = 300
_MAX_FAILS, _WINDOW = 10, 600.0

# Outils ouverts à Claude : lecture et brouillons seulement (jamais d'envoi, de publication, de paiement ni de suppression).
MCP_TOOLS = (
    "get_prices", "calculate_materials", "business_calc", "list_documents", "get_document", "explain_quote", "quote_margin",
    "client_statement", "list_unpaid", "list_directory", "list_agenda", "list_tracking", "business_report", "cash_forecast",
    "site_memory", "list_memory", "method",
    "create_quote", "revise_document", "create_invoice", "create_balance_invoice", "create_delivery_note",
)

INSTRUCTIONS = ("UniC AI, l'appli d'UniC Plaquiste (Dakar) : prix de la grille, calculs de matériaux, devis, factures, bons de livraison, "
                "clients, impayés, agenda. Les prix viennent de la grille et des réglages du patron : n'en invente jamais. "
                "Tu peux lire et préparer des brouillons ; l'envoi, la publication et le paiement restent des clics du patron dans l'appli.")

CLAUDE_DEVICE = "Claude (connecteur)"   # nom de la session remise à Claude (liste des appareils)
_claude_hashes: dict[str, bool] = {}   # empreinte de jeton -> session de Claude ? (une session ne change pas d'appareil)
_codes: dict[str, dict] = {}   # code d'autorisation -> {token, redirect_uri, challenge, exp} (5 min, un seul usage)
_lock = threading.Lock()


# ---------- réglage ----------

def enabled(db: Session) -> bool:
    row = db.get(AppSetting, SETTING_KEY)
    return not (row and row.value == "0")   # actif par défaut, coupé par « 0 »


def set_enabled(db: Session, on: bool) -> bool:
    row = db.get(AppSetting, SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value="1" if on else "0"))
    else:
        row.value = "1" if on else "0"
    db.commit()
    return on


def claude_only(db: Session, token: str) -> bool:
    """Le jeton remis à Claude n'ouvre que `/mcp` : jamais le reste de l'API (envoi de mails, paiements, réglages…)."""
    from app.models import AuthSession
    h = hashlib.sha256((token or "").encode()).hexdigest()
    if h not in _claude_hashes:
        row = db.query(AuthSession.device).filter(AuthSession.token_hash == h).first()
        if row is None:
            return False
        _claude_hashes[h] = row[0] == CLAUDE_DEVICE
    return _claude_hashes[h]


def base_url(request: Request) -> str:
    from app.config import settings
    if settings.unic_public_url:
        return settings.unic_public_url.rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host.split(',')[0].strip()}"


# ---------- outils ----------

def tool_list() -> list[dict]:
    from app.agent import TOOLS
    by_name = {t["name"]: t for t in TOOLS}
    out = []
    for name in MCP_TOOLS:
        t = by_name.get(name)
        if t:
            out.append({"name": name, "description": t.get("description", ""),
                        "inputSchema": t.get("input_schema") or {"type": "object", "properties": {}}})
    return out


def call_tool(db: Session, name: str, args: dict) -> dict:
    if name not in MCP_TOOLS:
        return {"content": [{"type": "text", "text": f"Outil non ouvert à Claude : {name}"}], "isError": True}
    from app.agent import AgentSession
    from app.security import get_current_user
    user = get_current_user(db)
    session = AgentSession(db, user.id)
    session.audit_prefix = "claude-connecteur "
    out = session(name, args if isinstance(args, dict) else {})
    db.commit()
    error = isinstance(out, dict) and bool(out.get("error"))
    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _rpc(db: Session, msg: dict) -> dict | None:
    """Une requête JSON-RPC ; None pour une notification (pas de réponse)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Requête invalide"}}
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:
        return None
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "unic-ia", "title": "UniC IA", "version": __version__},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_list()}
        elif method == "tools/call":
            result = call_tool(db, str(params.get("name") or ""), params.get("arguments") or {})
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Méthode inconnue : {method}"}}
    except Exception:
        logger.exception("MCP : échec de %s", method)
        db.rollback()
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Erreur interne du serveur."}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _bearer(request: Request) -> str:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


def _unauthorized(request: Request) -> JSONResponse:
    meta = base_url(request) + "/.well-known/oauth-protected-resource"
    return JSONResponse({"error": "invalid_token", "error_description": "Connexion à UniC IA requise."}, status_code=401,
                        headers={"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'})


@router.post("/mcp")
async def mcp_post(request: Request):
    from fastapi.concurrency import run_in_threadpool
    from app import auth
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON illisible"}}, status_code=400)

    def work():
        db = SessionLocal()
        try:
            if not auth.token_valid(db, _bearer(request)):
                return _unauthorized(request)
            if not enabled(db):
                return JSONResponse({"error": "Connecteur Claude coupé dans UniC IA (Connecteurs › Claude)."}, status_code=403)
            if isinstance(body, list):
                out = [r for r in (_rpc(db, m) for m in body[:20]) if r is not None]
                return JSONResponse(out) if out else Response(status_code=202)
            r = _rpc(db, body)
            return JSONResponse(r) if r is not None else Response(status_code=202)
        finally:
            db.close()

    return await run_in_threadpool(work)


@router.get("/mcp")
def mcp_get():
    return Response(status_code=405, headers={"Allow": "POST"})   # pas de flux serveur : réponses JSON simples


# ---------- OAuth (connexion de Claude avec l'e-mail et le mot de passe du patron) ----------

@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    b = base_url(request)
    return {"resource": b + "/mcp", "authorization_servers": [b], "bearer_methods_supported": ["header"],
            "resource_name": "UniC IA"}


@router.get("/.well-known/oauth-authorization-server")
def authorization_server(request: Request):
    b = base_url(request)
    return {"issuer": b, "authorization_endpoint": b + "/oauth/authorize", "token_endpoint": b + "/oauth/token",
            "registration_endpoint": b + "/oauth/register", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"], "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"]}


def redirect_ok(uri: str) -> bool:
    try:
        u = urlparse(uri or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme == "http" and host in LOOPBACK_HOSTS:   # Claude Code sur le PC du patron
        return True
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in REDIRECT_HOSTS)


@router.post("/oauth/register")
async def register(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and redirect_ok(u) for u in uris):
        return JSONResponse({"error": "invalid_redirect_uri", "error_description": "Seul Claude (claude.ai ou Claude Code sur ton PC) peut se connecter."},
                            status_code=400)
    return JSONResponse({"client_id": "claude-" + secrets.token_urlsafe(12), "client_id_issued_at": int(time.time()),
                         "redirect_uris": uris, "token_endpoint_auth_method": "none",
                         "grant_types": ["authorization_code"], "response_types": ["code"],
                         "client_name": str(body.get("client_name") or "Claude")[:80]}, status_code=201)


_AUTH_FIELDS = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "scope", "resource")


def _page(title: str, inner: str, status: int = 200) -> HTMLResponse:
    css = ("body{font-family:system-ui,sans-serif;background:#F4F6FB;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}"
           ".c{background:#fff;max-width:380px;width:92%;padding:28px;border-radius:16px;box-shadow:0 6px 24px rgba(20,40,120,.12)}"
           "h1{color:#1E3FA8;font-size:20px;margin:0 0 6px}p{color:#444;font-size:14px;line-height:1.45}"
           "label{display:block;font-size:13px;color:#333;margin:12px 0 4px}input{width:100%;box-sizing:border-box;padding:11px;border:1px solid #C9D2EA;border-radius:10px;font-size:15px}"
           "button{margin-top:18px;width:100%;padding:12px;border:0;border-radius:10px;background:#1E3FA8;color:#fff;font-size:15px;font-weight:600}"
           ".e{color:#B42318;font-size:13px}")
    doc = (f"<!doctype html><html lang='fr'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>{html.escape(title)}</title><style>{css}</style></head><body><div class='c'>{inner}</div></body></html>")
    # le formulaire renvoie vers Claude après connexion : la redirection doit être permise par la politique de sécurité
    csp = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://claude.ai https://*.claude.ai http://localhost:* http://127.0.0.1:* "
           "https://claude.com https://*.claude.com; frame-ancestors 'none'; base-uri 'none'")
    return HTMLResponse(doc, status_code=status, headers={"Content-Security-Policy": csp, "Cache-Control": "no-store"})


def _check_auth_params(p: dict) -> str | None:
    if p.get("response_type") != "code":
        return "Demande invalide (type de réponse)."
    if not redirect_ok(p.get("redirect_uri", "")):
        return "Seul Claude (claude.ai ou Claude Code sur ton PC) peut se connecter à UniC IA."
    if p.get("code_challenge_method") != "S256" or len(p.get("code_challenge", "")) < 43:
        return "Demande invalide (PKCE manquant)."
    return None


def _form(p: dict, error: str = "") -> HTMLResponse:
    hidden = "".join(f"<input type='hidden' name='{k}' value='{html.escape(p.get(k, ''), quote=True)}'>" for k in _AUTH_FIELDS)
    err = f"<p class='e'>{html.escape(error)}</p>" if error else ""
    inner = ("<h1>Connecter Claude à UniC IA</h1>"
             "<p>Claude pourra lire tes prix, devis, factures et clients, et préparer des brouillons. "
             "Rien n'est envoyé, publié ni payé sans ton clic dans l'appli.</p>" + err +
             "<form method='post' action='/oauth/authorize'>" + hidden +
             "<label for='email'>E-mail du compte UniC</label><input id='email' name='email' type='email' autocomplete='username' required>"
             "<label for='password'>Mot de passe</label><input id='password' name='password' type='password' autocomplete='current-password' required>"
             "<button type='submit'>Autoriser Claude</button></form>")
    return _page("Connecter Claude", inner)


@router.get("/oauth/authorize")
def authorize_page(request: Request):
    p = {k: request.query_params.get(k, "") for k in _AUTH_FIELDS}
    bad = _check_auth_params(p)
    if bad:
        return _page("Connexion refusée", f"<h1>Connexion refusée</h1><p>{html.escape(bad)}</p>", 400)
    return _form(p)


def _purge() -> None:
    now = time.time()
    with _lock:
        stale = [c for c, v in _codes.items() if v["exp"] < now]
        tokens = [_codes.pop(c)["token"] for c in stale]
    if tokens:   # code jamais échangé : la session créée pour lui est fermée
        from app import auth
        db = SessionLocal()
        try:
            for t in tokens:
                auth.logout(db, t)
            db.commit()
        finally:
            db.close()


@router.post("/oauth/authorize")
async def authorize_submit(request: Request):
    from fastapi.concurrency import run_in_threadpool
    from app import auth
    form = await request.form()
    p = {k: str(form.get(k) or "") for k in _AUTH_FIELDS}
    bad = _check_auth_params(p)
    if bad:
        return _page("Connexion refusée", f"<h1>Connexion refusée</h1><p>{html.escape(bad)}</p>", 400)
    ip = "oauth:" + ratelimit.client_ip(request)
    if ratelimit.blocked(ip, _MAX_FAILS, _WINDOW):
        return _form(p, "Trop d'essais. Réessaie dans 10 minutes.")

    def work():
        db = SessionLocal()
        try:
            if not enabled(db):
                return None, "Connecteur Claude coupé dans UniC IA (Connecteurs › Claude)."
            try:
                token = auth.login(db, str(form.get("email") or ""), str(form.get("password") or ""), device=CLAUDE_DEVICE)
            except auth.AuthError as exc:
                return None, str(exc)
            db.commit()
            return token, ""
        finally:
            db.close()

    token, error = await run_in_threadpool(work)
    if not token:
        ratelimit.fail(ip, _WINDOW)
        return _form(p, error)
    ratelimit.reset(ip)
    await run_in_threadpool(_purge)
    code = secrets.token_urlsafe(32)
    with _lock:
        _codes[code] = {"token": token, "redirect_uri": p["redirect_uri"], "challenge": p["code_challenge"],
                        "exp": time.time() + CODE_SECONDS}
    query = {"code": code, **({"state": p["state"]} if p["state"] else {})}
    sep = "&" if "?" in p["redirect_uri"] else "?"
    return RedirectResponse(p["redirect_uri"] + sep + urlencode(query), status_code=302)


def _pkce_ok(verifier: str, challenge: str) -> bool:
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return 43 <= len(verifier) <= 128 and secrets.compare_digest(digest, challenge)


@router.post("/oauth/token")
async def token(request: Request):
    from app.auth import SESSION_DAYS
    form = await request.form()
    fail = lambda d: JSONResponse({"error": "invalid_grant", "error_description": d}, status_code=400,   # noqa: E731
                                  headers={"Cache-Control": "no-store"})
    if form.get("grant_type") != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    with _lock:
        entry = _codes.pop(str(form.get("code") or ""), None)   # un seul usage, même en cas d'échec
    if entry is None or entry["exp"] < time.time():
        return fail("Code expiré ou déjà utilisé.")
    if str(form.get("redirect_uri") or entry["redirect_uri"]) != entry["redirect_uri"] \
            or not _pkce_ok(str(form.get("code_verifier") or ""), entry["challenge"]):
        from app import auth
        db = SessionLocal()
        try:
            auth.logout(db, entry["token"])
            db.commit()
        finally:
            db.close()
        return fail("Vérification PKCE refusée.")
    return JSONResponse({"access_token": entry["token"], "token_type": "Bearer", "expires_in": SESSION_DAYS * 86400},
                        headers={"Cache-Control": "no-store"})


# ---------- réglage dans l'appli (/api/claude-connector, derrière le code d'accès) ----------

class ConnectorIn(BaseModel):
    enabled: bool


@api_router.get("/claude-connector")
def connector_status(request: Request, db: Session = Depends(get_db)):
    return {"enabled": enabled(db), "url": base_url(request) + "/mcp", "tools": len(tool_list())}


@api_router.put("/claude-connector")
def connector_set(body: ConnectorIn, request: Request, db: Session = Depends(get_db)):
    set_enabled(db, body.enabled)
    return connector_status(request, db)
