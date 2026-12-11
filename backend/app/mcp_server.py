"""Connecteur MCP partagé : UniC AI vu depuis Claude et ChatGPT.

Protocole MCP (« Model Context Protocol », transport HTTP simple) sur `/mcp`, sans dépendance nouvelle.
Le patron se connecte avec son e-mail et son mot de passe (OAuth + PKCE S256). Le jeton est une session
de `auth.py`, visible dans « Appareils », révocable, limitée à MCP et liée au client et à la ressource.

Règles (AGENTS.md) :
- Les deux assistants ont les mêmes outils de LECTURE et de BROUILLON (devis, factures, bons de livraison).
  Rien n'est envoyé, publié, payé, supprimé ni planifié. Ces gestes restent des clics du patron dans l'appli.
- Les outils sont ceux de l'assistant (`agent.AgentSession`) : un seul moteur, pas de second calcul ni de second PDF.
- Le connecteur se coupe d'un réglage (`claude_connector` = « 0 ») : `/mcp` répond alors 403.
- Le callback ChatGPT est une URL HTTPS exacte ; Claude et le loopback de Claude Code restent compatibles.
  L'identification d'émetteur RFC 9207 permet à ChatGPT d'utiliser son callback stable.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import re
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
REDIRECT_HOSTS = ("claude.ai", "claude.com")
CHATGPT_REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect"
OAUTH_SCOPE = "unic:read-draft"
# Claude Code installé sur le PC revient vers l'ordinateur lui-même (« loopback », RFC 8252) : seule cette machine reçoit le code.
LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
CODE_SECONDS = 300
_MAX_FAILS, _WINDOW = 10, 600.0
_REGISTER_MAX, _REGISTER_WINDOW = 20, 600.0

# Outils ouverts à Claude : lecture et brouillons seulement (jamais d'envoi, de publication, de paiement ni de suppression).
MCP_TOOLS = (
    "get_prices", "calculate_materials", "business_calc", "list_documents", "get_document", "explain_quote", "quote_margin",
    "client_statement", "list_unpaid", "list_directory", "list_agenda", "list_tracking", "business_report", "cash_forecast",
    "site_memory", "list_memory", "method",
    "create_quote", "revise_document", "create_invoice", "create_balance_invoice", "create_delivery_note",
)
DRAFT_TOOLS = frozenset({"create_quote", "revise_document", "create_invoice", "create_balance_invoice", "create_delivery_note"})
# Les relevés et rapports peuvent enregistrer un Artifact/PDF, même si leur nom décrit une consultation.
WRITE_TOOLS = DRAFT_TOOLS | {"client_statement", "business_report"}
DESTRUCTIVE_TOOLS = frozenset({"revise_document"})   # retire/remplace des lignes ou réémet une facture existante

INSTRUCTIONS = ("UniC AI, l'appli d'UniC Plaquiste (Dakar) : prix de la grille, calculs de matériaux, devis, factures, bons de livraison, "
                "clients, impayés, agenda. Les prix viennent de la grille et des réglages du patron : n'en invente jamais. "
                "Tu peux lire et préparer des brouillons ; l'envoi, la publication et le paiement restent des clics du patron dans l'appli.")

CLAUDE_DEVICE = "Claude (connecteur)"   # nom de la session remise à Claude (liste des appareils)
CHATGPT_DEVICE = "ChatGPT (connecteur)"
_claude_hashes: dict[str, bool] = {}   # nom conservé : main.py s'en sert pour isoler tous les jetons MCP
_codes: dict[str, dict] = {}   # code à usage unique : jeton, client, ressource, redirect, PKCE et expiration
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
    """Compatibilité main.py : les jetons de Claude ET ChatGPT n'ouvrent jamais le reste de l'API."""
    from app.models import AuthSession
    h = hashlib.sha256((token or "").encode()).hexdigest()
    if h not in _claude_hashes:
        row = db.query(AuthSession.device).filter(AuthSession.token_hash == h).first()
        if row is None:
            return False
        _claude_hashes[h] = row[0] in (CLAUDE_DEVICE, CHATGPT_DEVICE)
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
            read_only = name not in WRITE_TOOLS
            schemes = [{"type": "oauth2", "scopes": [OAUTH_SCOPE]}]
            out.append({"name": name, "description": t.get("description", ""),
                        "inputSchema": t.get("input_schema") or {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": read_only, "destructiveHint": name in DESTRUCTIVE_TOOLS,
                                        "idempotentHint": read_only, "openWorldHint": False},
                        "securitySchemes": schemes, "_meta": {"securitySchemes": schemes}})
    return out


def call_tool(db: Session, name: str, args: dict) -> dict:
    if name not in MCP_TOOLS:
        return {"content": [{"type": "text", "text": f"Outil non ouvert au connecteur : {name}"}], "isError": True}
    from app.agent import AgentSession
    from app.security import get_current_user
    user = get_current_user(db)
    session = AgentSession(db, user.id)
    session.audit_prefix = "mcp-connecteur "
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
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Paramètres invalides"}}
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
                        headers={"WWW-Authenticate": f'Bearer resource_metadata="{meta}", scope="{OAUTH_SCOPE}"',
                                 "Cache-Control": "no-store"})


def _token_binding(db: Session, token: str) -> tuple[object, dict | None]:
    """Métadonnées sans secret dans le magasin existant ; aucune nouvelle table d'authentification."""
    from app.models import AuthSession
    h = hashlib.sha256(token.encode()).hexdigest()
    session = db.query(AuthSession).filter(AuthSession.token_hash == h).first()
    if session is None:
        return None, None
    row = db.get(AppSetting, "mcp_token:" + session.id)
    if row is None:
        return session, None
    try:
        value = json.loads(row.value)
    except (ValueError, TypeError):
        value = {}
    return session, value if isinstance(value, dict) else {}


def _mcp_token_valid(db: Session, token: str, resource: str) -> bool:
    from app import auth
    if not auth.token_valid(db, token):
        return False
    session, binding = _token_binding(db, token)
    if session is None:
        return False
    if binding is None:
        # Les sessions Claude et de l'appli déjà émises restent valables. ChatGPT n'a aucun mode de repli.
        return session.device != CHATGPT_DEVICE
    return binding.get("resource") == resource and binding.get("scope") == OAUTH_SCOPE \
        and bool(binding.get("client_id")) and str(binding.get("issuer") or "") + "/mcp" == resource


@router.post("/mcp")
async def mcp_post(request: Request):
    from fastapi.concurrency import run_in_threadpool
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON illisible"}}, status_code=400)

    def work():
        db = SessionLocal()
        try:
            if not _mcp_token_valid(db, _bearer(request), base_url(request) + "/mcp"):
                return _unauthorized(request)
            if not enabled(db):
                return JSONResponse({"error": "Connecteur Claude et ChatGPT coupé dans UniC IA (Connecteurs)."}, status_code=403)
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


# ---------- OAuth partagé (compte UniC du patron, PKCE, client et ressource liés) ----------

@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource(request: Request):
    b = base_url(request)
    return {"resource": b + "/mcp", "authorization_servers": [b], "bearer_methods_supported": ["header"],
            "resource_name": "UniC IA", "scopes_supported": [OAUTH_SCOPE]}


@router.get("/.well-known/oauth-authorization-server")
def authorization_server(request: Request):
    b = base_url(request)
    return {"issuer": b, "authorization_endpoint": b + "/oauth/authorize", "token_endpoint": b + "/oauth/token",
            "registration_endpoint": b + "/oauth/register", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"], "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": [OAUTH_SCOPE],
            "authorization_response_iss_parameter_supported": True}


def redirect_ok(uri: str) -> bool:
    # ChatGPT : URL exacte, sans sous-domaine, autre chemin, port, query, fragment ni identifiants.
    if uri == CHATGPT_REDIRECT_URI:
        return True
    if not isinstance(uri, str) or not uri or len(uri) > 2048 or "\\" in uri \
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):
        return False
    try:
        u = urlparse(uri)
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return False
    if u.username is not None or u.password is not None or u.fragment:
        return False
    if u.scheme == "http" and host in LOOPBACK_HOSTS:   # Claude Code sur le PC du patron
        return True
    return u.scheme == "https" and port in (None, 443) \
        and any(host == h or host.endswith("." + h) for h in REDIRECT_HOSTS)


def _client_name(redirect_uri: str) -> str:
    return "ChatGPT" if redirect_uri == CHATGPT_REDIRECT_URI else "Claude"


def _client(db: Session, client_id: str) -> dict | None:
    if not re.fullmatch(r"(?:claude|chatgpt)-[A-Za-z0-9_-]{16}", client_id or ""):
        return None
    row = db.get(AppSetting, "mcp_client:" + client_id)
    if row is None:
        return None
    try:
        value = json.loads(row.value)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _known_redirect(request: Request, p: dict) -> bool:
    uri = p.get("redirect_uri", "")
    if not redirect_ok(uri):
        return False
    db = SessionLocal()
    try:
        client = _client(db, p.get("client_id", ""))
        return bool(client and client.get("issuer") == base_url(request) and uri in client.get("redirect_uris", []))
    finally:
        db.close()


@router.post("/oauth/register")
async def register(request: Request):
    from fastapi.concurrency import run_in_threadpool
    # La DCR crée un petit enregistrement persistant : borner aussi les inscriptions réussies.
    key = "mcp-register:" + ratelimit.client_ip(request)
    if ratelimit.blocked(key, _REGISTER_MAX, _REGISTER_WINDOW):
        return JSONResponse({"error": "temporarily_unavailable", "error_description": "Trop d'inscriptions. Réessaie dans 10 minutes."},
                            status_code=429, headers={"Retry-After": "600", "Cache-Control": "no-store"})
    ratelimit.fail(key, _REGISTER_WINDOW)
    try:
        raw = await request.body()
        if len(raw) > 24_000:
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=413)
        body = json.loads(raw)
    except Exception:
        body = {}
    uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or not 1 <= len(uris) <= 10 or not all(isinstance(u, str) and redirect_ok(u) for u in uris):
        return JSONResponse({"error": "invalid_redirect_uri", "error_description": "Adresse de retour Claude ou ChatGPT non autorisée."},
                            status_code=400, headers={"Cache-Control": "no-store"})
    names = {_client_name(uri) for uri in uris}
    if len(names) != 1 or body.get("token_endpoint_auth_method", "none") != "none":
        return JSONResponse({"error": "invalid_client_metadata", "error_description": "Un seul assistant par client, avec PKCE sans secret."},
                            status_code=400, headers={"Cache-Control": "no-store"})
    name = names.pop()
    client_id = name.lower() + "-" + secrets.token_urlsafe(12)
    issued = int(time.time())
    public = {"client_id": client_id, "client_id_issued_at": issued, "redirect_uris": uris,
              "token_endpoint_auth_method": "none", "grant_types": ["authorization_code"],
              "response_types": ["code"], "client_name": name, "scope": OAUTH_SCOPE}

    def save():
        db = SessionLocal()
        try:
            db.add(AppSetting(key="mcp_client:" + client_id, value=json.dumps({**public, "issuer": base_url(request)})))
            db.commit()
        finally:
            db.close()

    await run_in_threadpool(save)
    return JSONResponse(public, status_code=201, headers={"Cache-Control": "no-store"})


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
    # ChatGPT n'obtient qu'une destination exacte ; pas de joker sur son domaine.
    csp = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://claude.ai https://*.claude.ai http://localhost:* http://127.0.0.1:* "
           "https://claude.com https://*.claude.com " + CHATGPT_REDIRECT_URI + "; frame-ancestors 'none'; base-uri 'none'")
    return HTMLResponse(doc, status_code=status, headers={"Content-Security-Policy": csp, "Cache-Control": "no-store",
                                                        "Referrer-Policy": "no-referrer"})


def _check_auth_params(request: Request, p: dict) -> tuple[str, str] | None:
    if not _known_redirect(request, p):
        return "invalid_request", "Client inconnu ou adresse de retour non enregistrée. Reconnecte l'assistant à UniC IA."
    if p.get("response_type") != "code":
        return "unsupported_response_type", "Demande invalide (type de réponse)."
    if p.get("code_challenge_method") != "S256" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", p.get("code_challenge", "")):
        return "invalid_request", "Demande invalide (PKCE S256 manquant)."
    resource = p.get("resource", "")
    if (resource and resource != base_url(request) + "/mcp") or (_client_name(p["redirect_uri"]) == "ChatGPT" and not resource):
        return "invalid_target", "La ressource demandée doit être ce serveur UniC IA /mcp."
    if set(p.get("scope", "").split()) - {OAUTH_SCOPE}:
        return "invalid_scope", "Seuls la lecture et les brouillons UniC IA sont accessibles."
    return None


def _oauth_redirect(request: Request, p: dict, params: dict) -> RedirectResponse:
    # RFC 9207 : issuer EXACT dans toute réponse OAuth, y compris les erreurs renvoyées au client.
    query = {**params, "iss": base_url(request), **({"state": p["state"]} if p.get("state") else {})}
    sep = "&" if "?" in p["redirect_uri"] else "?"
    return RedirectResponse(p["redirect_uri"] + sep + urlencode(query), status_code=302,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _auth_error(request: Request, p: dict, bad: tuple[str, str]):
    if _known_redirect(request, p):
        return _oauth_redirect(request, p, {"error": bad[0], "error_description": bad[1]})
    # Ne jamais renvoyer un code, un état ni une erreur à une URL non enregistrée.
    return _page("Connexion refusée", f"<h1>Connexion refusée</h1><p>{html.escape(bad[1])}</p>", 400)


def _form(p: dict, error: str = "") -> HTMLResponse:
    name = _client_name(p["redirect_uri"])
    hidden = "".join(f"<input type='hidden' name='{k}' value='{html.escape(p.get(k, ''), quote=True)}'>" for k in _AUTH_FIELDS)
    err = f"<p class='e'>{html.escape(error)}</p>" if error else ""
    inner = (f"<h1>Connecter {name} à UniC IA</h1>"
             f"<p>{name} pourra lire tes prix, devis, factures et clients, et préparer des brouillons. "
             "Rien n'est envoyé, publié ni payé sans ton clic dans l'appli.</p>" + err +
             "<form method='post' action='/oauth/authorize'>" + hidden +
             "<label for='email'>E-mail du compte UniC</label><input id='email' name='email' type='email' autocomplete='username' required>"
             "<label for='password'>Mot de passe</label><input id='password' name='password' type='password' autocomplete='current-password' required>"
             f"<button type='submit'>Autoriser {name}</button></form>")
    return _page(f"Connecter {name}", inner)


@router.get("/oauth/authorize")
def authorize_page(request: Request):
    p = {k: request.query_params.get(k, "") for k in _AUTH_FIELDS}
    bad = _check_auth_params(request, p)
    if bad:
        return _auth_error(request, p, bad)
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
    bad = await run_in_threadpool(_check_auth_params, request, p)
    if bad:
        return await run_in_threadpool(_auth_error, request, p, bad)
    ip = "oauth:" + ratelimit.client_ip(request)
    if ratelimit.blocked(ip, _MAX_FAILS, _WINDOW):
        return _form(p, "Trop d'essais. Réessaie dans 10 minutes.")

    def work():
        db = SessionLocal()
        try:
            if not enabled(db):
                return None, "Connecteur Claude et ChatGPT coupé dans UniC IA (Connecteurs)."
            try:
                name = _client_name(p["redirect_uri"])
                device = CHATGPT_DEVICE if name == "ChatGPT" else CLAUDE_DEVICE
                token = auth.login(db, str(form.get("email") or ""), str(form.get("password") or ""), device=device)
            except auth.AuthError as exc:
                return None, str(exc)
            session, _ = _token_binding(db, token)
            if session is None:
                db.rollback()
                return None, "Impossible de créer la session. Réessaie."
            binding = {"client_id": p["client_id"], "resource": base_url(request) + "/mcp",
                       "issuer": base_url(request), "scope": OAUTH_SCOPE}
            db.add(AppSetting(key="mcp_token:" + session.id, value=json.dumps(binding)))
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
                        "exp": time.time() + CODE_SECONDS, "client_id": p["client_id"], "issuer": base_url(request),
                        "resource": base_url(request) + "/mcp", "resource_required": bool(p.get("resource"))}
    return _oauth_redirect(request, p, {"code": code})


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return secrets.compare_digest(digest, challenge)


def _revoke(token: str) -> None:
    from app import auth
    db = SessionLocal()
    try:
        auth.logout(db, token)
        db.commit()
    finally:
        db.close()


@router.post("/oauth/token")
async def token(request: Request):
    from fastapi.concurrency import run_in_threadpool
    from app.auth import SESSION_DAYS
    form = await request.form()
    fail = lambda d: JSONResponse({"error": "invalid_grant", "error_description": d}, status_code=400,   # noqa: E731
                                  headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    if form.get("grant_type") != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400, headers={"Cache-Control": "no-store"})
    with _lock:
        entry = _codes.pop(str(form.get("code") or ""), None)   # un seul usage, même en cas d'échec
    if entry is None:
        return fail("Code expiré ou déjà utilisé.")
    resource = str(form.get("resource") or ("" if entry["resource_required"] else entry["resource"]))
    if entry["exp"] < time.time() or str(form.get("redirect_uri") or "") != entry["redirect_uri"] \
            or str(form.get("client_id") or "") != entry["client_id"] or resource != entry["resource"] \
            or base_url(request) != entry["issuer"] or not _pkce_ok(str(form.get("code_verifier") or ""), entry["challenge"]):
        await run_in_threadpool(_revoke, entry["token"])
        return fail("Code expiré, liaison OAuth ou vérification PKCE refusée.")

    def still_valid():
        db = SessionLocal()
        try:
            client = _client(db, entry["client_id"])
            return bool(enabled(db) and client and client.get("issuer") == entry["issuer"]
                        and entry["redirect_uri"] in client.get("redirect_uris", [])
                        and _mcp_token_valid(db, entry["token"], entry["resource"]))
        finally:
            db.close()

    if not await run_in_threadpool(still_valid):
        await run_in_threadpool(_revoke, entry["token"])
        return fail("Connexion révoquée ou connecteur désactivé.")
    return JSONResponse({"access_token": entry["token"], "token_type": "Bearer", "expires_in": SESSION_DAYS * 86400,
                         "scope": OAUTH_SCOPE}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


# ---------- réglage dans l'appli (/api/claude-connector, derrière le code d'accès) ----------

class ConnectorIn(BaseModel):
    enabled: bool


@api_router.get("/claude-connector")
def connector_status(request: Request, db: Session = Depends(get_db)):
    return {"enabled": enabled(db), "url": base_url(request) + "/mcp", "tools": len(tool_list()),
            "supported_clients": ["Claude", "ChatGPT"], "chatgpt_redirect_uri": CHATGPT_REDIRECT_URI}


@api_router.put("/claude-connector")
def connector_set(body: ConnectorIn, request: Request, db: Session = Depends(get_db)):
    set_enabled(db, body.enabled)
    return connector_status(request, db)

