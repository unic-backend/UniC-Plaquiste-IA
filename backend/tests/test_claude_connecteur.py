"""Connecteur MCP : Claude et ChatGPT s'authentifient, avec uniquement lecture et brouillons."""
import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.main import app

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture
def c(monkeypatch):
    from app import auth, mcp_server, ratelimit
    from app.config import settings
    monkeypatch.setattr(settings, "unic_access_code", "code-test-mcp")
    monkeypatch.setattr(settings, "unic_public_url", "")
    auth._cache.clear()
    mcp_server._claude_hashes.clear()
    mcp_server._codes.clear()
    ratelimit.reset("mcp-register:testclient")
    with TestClient(app) as client:
        # mot de passe choisi avec le code d'accès (marche que le compte existe déjà ou non)
        r = client.put("/api/auth/account", headers={"X-Access-Code": "code-test-mcp"},
                       json={"email": "patron@exemple.com", "password": "Connecteur-Claude-1"})
        assert r.status_code == 200
        client.put("/api/claude-connector", headers={"X-Access-Code": "code-test-mcp"}, json={"enabled": True})
        registration = client.post("/oauth/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude"})
        assert registration.status_code == 201
        client.claude_client_id = registration.json()["client_id"]
        yield client


def _auth_params(c, **over):
    p = {"response_type": "code", "client_id": c.claude_client_id, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
         "code_challenge_method": "S256", "state": "etat-123"}
    p.update(over)
    return p


def _code(c, password="Connecteur-Claude-1"):
    r = c.post("/oauth/authorize", data={**_auth_params(c), "email": "patron@exemple.com", "password": password},
               follow_redirects=False)
    return r


def _token(c):
    r = _code(c)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    t = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": REDIRECT,
                                     "code_verifier": VERIFIER, "client_id": c.claude_client_id})
    assert t.status_code == 200
    return t.json()["access_token"]


def _rpc(c, tok, method, params=None, mid=1):
    return c.post("/mcp", headers={"Authorization": f"Bearer {tok}"},
                  json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def test_metadonnees_et_401_sans_jeton(c):
    rs = c.get("/.well-known/oauth-protected-resource").json()
    assert rs["resource"].endswith("/mcp") and rs["authorization_servers"]
    a = c.get("/.well-known/oauth-authorization-server").json()
    assert a["code_challenge_methods_supported"] == ["S256"] and a["token_endpoint"].endswith("/oauth/token")
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
    assert c.post("/mcp", headers={"Authorization": "Bearer uat_faux"}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401


def test_seul_claude_peut_s_inscrire_et_se_faire_rediriger(c):
    assert c.post("/oauth/register", json={"redirect_uris": ["https://pirate.example/cb"]}).status_code == 400
    assert c.post("/oauth/register", json={"redirect_uris": ["http://claude.ai/cb"]}).status_code == 400
    assert c.post("/oauth/register", json={"redirect_uris": ["https://claude.ai.pirate.example/cb"]}).status_code == 400
    # Claude Code sur le PC : retour vers l'ordinateur lui-même seulement (jamais un autre site en http)
    assert c.post("/oauth/register", json={"redirect_uris": ["http://localhost:53682/callback"]}).status_code == 201
    assert c.post("/oauth/register", json={"redirect_uris": ["http://127.0.0.1:8765/callback"]}).status_code == 201
    assert c.post("/oauth/register", json={"redirect_uris": ["http://localhost.pirate.example/cb"]}).status_code == 400
    assert c.post("/oauth/register", json={"redirect_uris": ["http://pirate.example/cb"]}).status_code == 400
    ok = c.post("/oauth/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude"})
    assert ok.status_code == 201 and ok.json()["client_id"].startswith("claude-")
    assert c.get("/oauth/authorize", params=_auth_params(c, redirect_uri="https://pirate.example/cb")).status_code == 400
    bad = c.get("/oauth/authorize", params=_auth_params(c, code_challenge_method="plain"), follow_redirects=False)
    assert bad.status_code == 302
    assert parse_qs(urlparse(bad.headers["location"]).query)["error"] == ["invalid_request"]
    page = c.get("/oauth/authorize", params=_auth_params(c))
    assert page.status_code == 200 and "Autoriser Claude" in page.text
    assert "https://claude.ai" in page.headers["content-security-policy"]   # la redirection vers Claude n'est pas bloquée


def test_mauvais_mot_de_passe_puis_pkce(c):
    bad = _code(c, password="faux")
    assert bad.status_code == 200 and "incorrect" in bad.text
    r = _code(c)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(REDIRECT) and q["state"] == ["etat-123"]
    # vérificateur faux : refusé, et le code ne sert plus
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                        "client_id": c.claude_client_id, "redirect_uri": REDIRECT,
                                        "code_verifier": "w" * 64}).status_code == 400
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                        "client_id": c.claude_client_id, "redirect_uri": REDIRECT,
                                        "code_verifier": VERIFIER}).status_code == 400


def test_outils_lecture_et_brouillons_seulement(c):
    tok = _token(c)
    init = _rpc(c, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}).json()
    assert init["result"]["serverInfo"]["name"] == "unic-ia" and init["result"]["protocolVersion"] == "2025-06-18"
    assert c.post("/mcp", headers={"Authorization": f"Bearer {tok}"},
                  json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    names = {t["name"] for t in _rpc(c, tok, "tools/list").json()["result"]["tools"]}
    assert {"create_quote", "get_prices", "list_documents", "create_invoice"} <= names
    for interdit in ("save_email_draft", "improve_myself", "edit_file", "discard_document", "forget_memory", "record_receipt"):
        assert interdit not in names
    prix = _rpc(c, tok, "tools/call", {"name": "get_prices", "arguments": {}}).json()["result"]
    assert prix["isError"] is False and prix["content"][0]["type"] == "text"
    refus = _rpc(c, tok, "tools/call", {"name": "improve_myself", "arguments": {}}).json()["result"]
    assert refus["isError"] is True
    assert _rpc(c, tok, "inconnue").json()["error"]["code"] == -32601
    # le jeton de Claude n'ouvre pas le reste de l'API (envoi de mails, réglages…)
    assert c.get("/api/agenda", headers={"X-Access-Code": tok}).status_code == 401


def test_connecteur_se_coupe_d_un_reglage(c):
    tok = _token(c)
    H = {"X-Access-Code": "code-test-mcp"}
    assert c.get("/api/claude-connector", headers=H).json()["url"].endswith("/mcp")
    assert c.put("/api/claude-connector", headers=H, json={"enabled": False}).json()["enabled"] is False
    assert _rpc(c, tok, "ping").status_code == 403
    assert "coupé" in _code(c).text
    c.put("/api/claude-connector", headers=H, json={"enabled": True})
    assert _rpc(c, tok, "ping").json()["result"] == {}


def test_claude_code_sur_le_pc_se_connecte(c):
    local = "http://localhost:53682/callback"
    client_id = c.post("/oauth/register", json={"redirect_uris": [local]}).json()["client_id"]
    p = _auth_params(c, redirect_uri=local, client_id=client_id)
    page = c.get("/oauth/authorize", params=p)
    assert page.status_code == 200 and "http://localhost:*" in page.headers["content-security-policy"]
    r = c.post("/oauth/authorize", data={**p, "email": "patron@exemple.com",
                                         "password": "Connecteur-Claude-1"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(local + "?code=")
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    t = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": local,
                                     "code_verifier": VERIFIER, "client_id": client_id})
    assert t.status_code == 200
    assert _rpc(c, t.json()["access_token"], "ping").json()["result"] == {}


CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
RESOURCE = "http://testserver/mcp"


def _chatgpt_params(c, **over):
    r = c.post("/oauth/register", json={"redirect_uris": [CHATGPT_REDIRECT], "client_name": "ChatGPT"})
    assert r.status_code == 201
    p = _auth_params(c, client_id=r.json()["client_id"], redirect_uri=CHATGPT_REDIRECT,
                     resource=RESOURCE, scope="unic:read-draft")
    p.update(over)
    return p


def _chatgpt_code(c, p):
    r = c.post("/oauth/authorize", data={**p, "email": "patron@exemple.com", "password": "Connecteur-Claude-1"},
               follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["iss"] == ["http://testserver"] and q["state"] == [p["state"]]
    assert r.headers["cache-control"] == "no-store"
    return q["code"][0]


def _chatgpt_exchange(c, p, code, headers=None, **over):
    data = {"grant_type": "authorization_code", "client_id": p["client_id"], "redirect_uri": p["redirect_uri"],
            "resource": p["resource"], "code": code, "code_verifier": VERIFIER}
    data.update(over)
    return c.post("/oauth/token", data=data, headers=headers)


def _valid_token(token):
    from app import auth
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        return auth.token_valid(db, token)
    finally:
        db.close()


def test_chatgpt_decouverte_consentement_et_csp_stricte(c):
    resource = c.get("/.well-known/oauth-protected-resource/mcp").json()
    issuer = c.get("/.well-known/oauth-authorization-server").json()
    assert issuer["authorization_response_iss_parameter_supported"] is True
    assert resource["authorization_servers"] == [issuer["issuer"]]
    assert resource["resource"] == RESOURCE
    assert issuer["scopes_supported"] == resource["scopes_supported"] == ["unic:read-draft"]
    assert issuer["code_challenge_methods_supported"] == ["S256"]
    assert issuer["token_endpoint_auth_methods_supported"] == ["none"]
    assert issuer["grant_types_supported"] == ["authorization_code"]   # ne promet pas de refresh token
    p = _chatgpt_params(c)
    page = c.get("/oauth/authorize", params=p)
    assert page.status_code == 200 and "Autoriser ChatGPT" in page.text and "Autoriser Claude" not in page.text
    csp = page.headers["content-security-policy"]
    assert CHATGPT_REDIRECT in csp and "*.chatgpt.com" not in csp
    assert page.headers["referrer-policy"] == "no-referrer"
    status = c.get("/api/claude-connector", headers={"X-Access-Code": "code-test-mcp"}).json()
    assert status["supported_clients"] == ["Claude", "ChatGPT"]
    assert status["chatgpt_redirect_uri"] == CHATGPT_REDIRECT
    assert status["enabled"] is True and status["url"] == RESOURCE and status["tools"] > 0


@pytest.mark.parametrize("uri", [
    "http://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com.evil.example/connector_platform_oauth_redirect",
    "https://evil.chatgpt.com/connector_platform_oauth_redirect",
    "https://www.chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com:443/connector_platform_oauth_redirect",
    "https://chatgpt.com:8443/connector_platform_oauth_redirect",
    "https://user:pass@chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com@evil.example/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector_platform_oauth_redirect/",
    "https://chatgpt.com/connector_platform_oauth_redirect?next=https://evil.example",
    "https://chatgpt.com/connector_platform_oauth_redirect#fragment",
    "https://chatgpt.com/connector/oauth/arbitrary-callback",
    "https://chatgpt.com/%63onnector_platform_oauth_redirect",
    "https://chatgpt.com/\nconnector_platform_oauth_redirect",
    "https://chatgpt.com\\@evil.example/connector_platform_oauth_redirect",
    "https://user@claude.ai/api/mcp/auth_callback",
    "http://localhost:invalid/callback",
])
def test_callback_chatgpt_exact_et_pieges_refuses(c, uri):
    r = c.post("/oauth/register", json={"redirect_uris": [uri]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    page = c.get("/oauth/authorize", params=_auth_params(c, redirect_uri=uri), follow_redirects=False)
    assert page.status_code == 400 and "location" not in page.headers


def test_inscription_est_liee_a_un_seul_assistant_et_sans_secret(c):
    mixed = c.post("/oauth/register", json={"redirect_uris": [REDIRECT, CHATGPT_REDIRECT]})
    assert mixed.status_code == 400 and mixed.json()["error"] == "invalid_client_metadata"
    private = c.post("/oauth/register", json={"redirect_uris": [CHATGPT_REDIRECT], "token_endpoint_auth_method": "client_secret_post"})
    assert private.status_code == 400
    wrong = c.get("/oauth/authorize", params=_auth_params(c, redirect_uri=CHATGPT_REDIRECT, resource=RESOURCE), follow_redirects=False)
    assert wrong.status_code == 400 and "location" not in wrong.headers


def test_inscriptions_persistantes_bornees(c, monkeypatch):
    from app import mcp_server
    monkeypatch.setattr(mcp_server, "_REGISTER_MAX", 3)
    # Le client Claude de la fixture est la première inscription de cette adresse.
    for _ in range(2):
        assert c.post("/oauth/register", json={"redirect_uris": [CHATGPT_REDIRECT]}).status_code == 201
    limited = c.post("/oauth/register", json={"redirect_uris": [CHATGPT_REDIRECT]})
    assert limited.status_code == 429 and limited.headers["retry-after"] == "600"


@pytest.mark.parametrize("over,error", [
    ({"resource": "https://evil.example/mcp"}, "invalid_target"),
    ({"resource": ""}, "invalid_target"),
    ({"scope": "unic:read-draft mail:send"}, "invalid_scope"),
    ({"code_challenge_method": "plain"}, "invalid_request"),
    ({"code_challenge": "*" * 43}, "invalid_request"),
    ({"response_type": "token"}, "unsupported_response_type"),
])
def test_erreurs_oauth_chatgpt_renvoient_issuer_et_etat(c, over, error):
    p = _chatgpt_params(c, **over)
    r = c.get("/oauth/authorize", params=p, follow_redirects=False)
    assert r.status_code == 302
    location = urlparse(r.headers["location"])
    assert location.scheme == "https" and location.netloc == "chatgpt.com"
    assert location.path == "/connector_platform_oauth_redirect"
    q = parse_qs(location.query)
    assert q["error"] == [error] and q["iss"] == ["http://testserver"] and q["state"] == [p["state"]]
    assert "code" not in q and "access_token" not in q


def test_chatgpt_oauth_complet_acces_identiques_et_session_isolee(c):
    from app import auth, mcp_server
    from app.database import SessionLocal
    p = _chatgpt_params(c)
    code = _chatgpt_code(c, p)
    exchanged = _chatgpt_exchange(c, p, code)
    assert exchanged.status_code == 200 and exchanged.headers["cache-control"] == "no-store"
    assert exchanged.json()["scope"] == "unic:read-draft"
    tok = exchanged.json()["access_token"]
    assert _chatgpt_exchange(c, p, code).status_code == 400   # un seul échange possible
    db = SessionLocal()
    try:
        assert any(d["device"] == "ChatGPT (connecteur)" for d in auth.devices(db))
        assert mcp_server.claude_only(db, tok) is True   # main.py conserve exactement le même garde
    finally:
        db.close()
    init = _rpc(c, tok, "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
    assert init["serverInfo"]["name"] == "unic-ia"
    tools = {t["name"]: t for t in _rpc(c, tok, "tools/list").json()["result"]["tools"]}
    claude_tools = {t["name"] for t in _rpc(c, _token(c), "tools/list").json()["result"]["tools"]}
    assert set(tools) == claude_tools
    assert tools["get_prices"]["annotations"]["readOnlyHint"] is True
    assert tools["get_document"]["annotations"]["readOnlyHint"] is True   # _doc ajoute une carte en mémoire, pas un PDF
    assert tools["create_quote"]["annotations"]["readOnlyHint"] is False
    assert tools["create_invoice"]["annotations"]["destructiveHint"] is False
    assert tools["create_quote"]["annotations"]["idempotentHint"] is False
    for name in ("client_statement", "business_report"):
        assert tools[name]["annotations"]["readOnlyHint"] is False   # peuvent enregistrer un Artifact/PDF
        assert tools[name]["annotations"]["idempotentHint"] is False
        assert tools[name]["annotations"]["destructiveHint"] is False
    assert tools["revise_document"]["annotations"]["destructiveHint"] is True
    assert tools["revise_document"]["annotations"]["readOnlyHint"] is False
    assert tools["revise_document"]["annotations"]["idempotentHint"] is False
    assert tools["get_prices"]["securitySchemes"] == [{"type": "oauth2", "scopes": ["unic:read-draft"]}]
    assert _rpc(c, tok, "tools/call", {"name": "get_prices", "arguments": {}}).json()["result"]["isError"] is False
    for forbidden in ("improve_myself", "discard_document", "record_receipt", "forget_memory", "edit_file"):
        assert forbidden not in tools
        assert _rpc(c, tok, "tools/call", {"name": forbidden}).json()["result"]["isError"] is True
    assert c.get("/api/agenda", headers={"X-Access-Code": tok}).status_code == 401
    assert c.put("/api/claude-connector", headers={"X-Access-Code": tok}, json={"enabled": False}).status_code == 401
    assert _rpc(c, tok, "ping").status_code == 200


@pytest.mark.parametrize("over", [
    {"client_id": "chatgpt-unautreclient0000"},
    {"client_id": ""},
    {"redirect_uri": REDIRECT},
    {"redirect_uri": ""},
    {"resource": "https://evil.example/mcp"},
    {"resource": ""},
    {"code_verifier": "wrong" * 16},
])
def test_echange_chatgpt_lie_au_client_redirect_resource_et_pkce(c, over):
    from app import mcp_server
    p = _chatgpt_params(c)
    code = _chatgpt_code(c, p)
    session_token = mcp_server._codes[code]["token"]
    r = _chatgpt_exchange(c, p, code, **over)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "access_token" not in r.json() and _valid_token(session_token) is False
    assert _chatgpt_exchange(c, p, code).status_code == 400


def test_autre_client_chatgpt_legitime_ne_peut_pas_echanger_le_code(c):
    p = _chatgpt_params(c)
    other = _chatgpt_params(c)
    code = _chatgpt_code(c, p)
    assert _chatgpt_exchange(c, p, code, client_id=other["client_id"]).status_code == 400


def test_issuer_du_code_et_audience_du_jeton_sont_verifies(c):
    p = _chatgpt_params(c)
    code = _chatgpt_code(c, p)
    assert _chatgpt_exchange(c, p, code, headers={"X-Forwarded-Host": "autre.example"}).status_code == 400
    code = _chatgpt_code(c, p)
    tok = _chatgpt_exchange(c, p, code).json()["access_token"]
    wrong_resource = c.post("/mcp", headers={"Authorization": f"Bearer {tok}", "X-Forwarded-Host": "autre.example"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert wrong_resource.status_code == 401
    assert _rpc(c, tok, "ping").status_code == 200


def test_code_expire_ou_connecteur_coupe_revoque_la_session_non_remise(c):
    from app import mcp_server
    p = _chatgpt_params(c)
    code = _chatgpt_code(c, p)
    pending = mcp_server._codes[code]["token"]
    mcp_server._codes[code]["exp"] = 0
    assert _chatgpt_exchange(c, p, code).status_code == 400
    assert _valid_token(pending) is False
    code = _chatgpt_code(c, p)
    pending = mcp_server._codes[code]["token"]
    c.put("/api/claude-connector", headers={"X-Access-Code": "code-test-mcp"}, json={"enabled": False})
    assert _chatgpt_exchange(c, p, code).status_code == 400
    assert _valid_token(pending) is False


def test_session_claude_historique_reste_valide_et_chatgpt_sans_liaison_est_refuse(c):
    from app import auth, mcp_server
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        legacy = auth.login(db, "patron@exemple.com", "Connecteur-Claude-1", device=mcp_server.CLAUDE_DEVICE)
        unbound = auth.login(db, "patron@exemple.com", "Connecteur-Claude-1", device=mcp_server.CHATGPT_DEVICE)
        db.commit()
    finally:
        db.close()
    assert _rpc(c, legacy, "ping").status_code == 200
    assert c.get("/api/agenda", headers={"X-Access-Code": legacy}).status_code == 401
    assert _rpc(c, unbound, "ping").status_code == 401
    assert c.get("/api/agenda", headers={"X-Access-Code": unbound}).status_code == 401


def test_jeton_chatgpt_revoque_et_metadata_invalide_echouent_fermes(c):
    from app import auth, mcp_server
    from app.database import SessionLocal
    from app.models import AppSetting
    p = _chatgpt_params(c)
    tok = _chatgpt_exchange(c, p, _chatgpt_code(c, p)).json()["access_token"]
    db = SessionLocal()
    try:
        session, _ = mcp_server._token_binding(db, tok)
        row = db.get(AppSetting, "mcp_token:" + session.id)
        row.value = '{"issuer":null}'
        db.commit()
    finally:
        db.close()
    assert _rpc(c, tok, "ping").status_code == 401
    tok = _chatgpt_exchange(c, p, _chatgpt_code(c, p)).json()["access_token"]
    db = SessionLocal()
    try:
        auth.logout(db, tok)
        db.commit()
    finally:
        db.close()
    assert _rpc(c, tok, "ping").status_code == 401

