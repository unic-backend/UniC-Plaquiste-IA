"""Connecteur Claude (MCP + OAuth) : seul Claude se connecte, avec le mot de passe du patron, et n'a que lecture et brouillons."""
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
    from app import auth
    from app.config import settings
    monkeypatch.setattr(settings, "unic_access_code", "code-test-mcp")
    auth._cache.clear()
    with TestClient(app) as client:
        # mot de passe choisi avec le code d'accès (marche que le compte existe déjà ou non)
        r = client.put("/api/auth/account", headers={"X-Access-Code": "code-test-mcp"},
                       json={"email": "patron@exemple.com", "password": "Connecteur-Claude-1"})
        assert r.status_code == 200
        client.put("/api/claude-connector", headers={"X-Access-Code": "code-test-mcp"}, json={"enabled": True})
        yield client


def _auth_params(**over):
    p = {"response_type": "code", "client_id": "claude-x", "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
         "code_challenge_method": "S256", "state": "etat-123"}
    p.update(over)
    return p


def _code(c, password="Connecteur-Claude-1"):
    r = c.post("/oauth/authorize", data={**_auth_params(), "email": "patron@exemple.com", "password": password},
               follow_redirects=False)
    return r


def _token(c):
    r = _code(c)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    t = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": REDIRECT,
                                     "code_verifier": VERIFIER, "client_id": "claude-x"})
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
    assert c.get("/oauth/authorize", params=_auth_params(redirect_uri="https://pirate.example/cb")).status_code == 400
    assert c.get("/oauth/authorize", params=_auth_params(code_challenge_method="plain")).status_code == 400
    page = c.get("/oauth/authorize", params=_auth_params())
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
                                        "code_verifier": "w" * 64}).status_code == 400
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0],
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
    page = c.get("/oauth/authorize", params=_auth_params(redirect_uri=local))
    assert page.status_code == 200 and "http://localhost:*" in page.headers["content-security-policy"]
    r = c.post("/oauth/authorize", data={**_auth_params(redirect_uri=local), "email": "patron@exemple.com",
                                         "password": "Connecteur-Claude-1"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(local + "?code=")
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    t = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": local,
                                     "code_verifier": VERIFIER})
    assert t.status_code == 200
    assert _rpc(c, t.json()["access_token"], "ping").json()["result"] == {}
