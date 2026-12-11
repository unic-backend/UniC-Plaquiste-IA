"""Couche d'abstraction AIProvider — cloud, local, vision, embeddings. Aucun fournisseur n'est verrouillé."""

from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

import json
from dataclasses import dataclass

import httpx

from app.config import settings

logger = logging.getLogger("unic.ai")


@dataclass
class AIResult:
    text: str
    provider: str
    model: str
    available: bool
    error: str = ""
    raw: dict | None = None
    error_kind: str = ""   # classification de l'échec : quota | auth | request | network | server | refusal | other


# Crédit ou quota réellement épuisé. Les mots « credit » ou « balance » seuls ne suffisent pas : une autre erreur qui les cite (outil, requête
# refusée) passait pour un crédit épuisé alors que la Console affichait du crédit.
CREDIT_RE = re.compile(r"credit balance|(?:insufficient|low|negative|zero|no)\s+(?:funds|balance|credits?)|balance (?:is )?too low|"
                       r"out of credits?|payment required|\bquota\b", re.I)
_SECRET_RE = re.compile(r"\b(?:sk|vk|ghp|github_pat)[-_][A-Za-z0-9_\-]{8,}")


def server_reason(exc: Exception, limit: int = 110) -> str:
    """Raison donnée par le serveur du fournisseur, courte et sans aucune clé : pour que le patron voie la vraie cause."""
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    text = re.sub(r"\s+", " ", str(getattr(exc, "message", "") or exc)).strip()
    text = _SECRET_RE.sub("…", text)
    text = text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
    return f"HTTP {status} : {text}" if status else text


def classify_exc(exc: Exception) -> str:
    """Classe un échec fournisseur : rate | quota | auth | request | network | server | other.

    « rate » (429, temporaire) et « quota » (402 / crédit épuisé) justifient TOUS DEUX la bascule vers
    Vibecode, mais seul « quota » (et « auth ») refroidit Claude : un 429 est transitoire, Claude est
    réessayé au message suivant. Une erreur de requête (400/404/422) ou un refus ne sera pas résolu
    par un autre fournisseur.
    """
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    msg = str(getattr(exc, "message", "") or exc).lower()
    name = type(exc).__name__.lower()
    if status == 429 or "rate limit" in msg or "rate_limit" in msg or "too many requests" in msg:
        return "rate"
    if status == 402 or CREDIT_RE.search(msg):
        return "quota"
    if status in (401, 403) or "api key" in msg or "authentication" in msg or "unauthorized" in msg or "forbidden" in msg:
        return "auth"
    if status in (400, 404, 422) or "invalid" in msg or "bad request" in msg or "not found" in msg or "unknown model" in msg or "model" in msg and "not" in msg:
        return "request"
    if status and status >= 500:
        return "server"
    if "timeout" in name or "connection" in name or "connect" in name or "network" in name or "unreachable" in msg:
        return "network"
    return "other"


def explain_error(exc: Exception, who: str = "Claude", key_env: str = "ANTHROPIC_API_KEY",
                  console: str = "console.anthropic.com › Plans & Billing") -> str:
    """Raison lisible d'un échec fournisseur (jamais la clé, jamais le texte brut du serveur sans nettoyage)."""
    status = getattr(exc, "status_code", None)
    msg = str(getattr(exc, "message", "") or exc).lower()
    kind = classify_exc(exc)
    if kind == "quota" and status != 429:
        hint = f" Crédit positif sur la Console ? Alors la clé {key_env} sur Render vient d'une autre organisation." if who == "Claude" else ""
        return f"crédit {who} épuisé selon le serveur ({server_reason(exc)}). Recharge sur {console}.{hint}"
    if status == 401:
        return f"clé API refusée (vérifie {key_env} sur Render)"
    if status == 403:
        return f"accès refusé par {who} (permission du compte ou de la clé)"
    if status == 404:
        return "modèle introuvable ou non autorisé pour ta clé"
    if status == 429:
        return "trop de requêtes en même temps : réessaie dans une minute"
    if kind == "server":
        return f"{who} est surchargé ou en panne : réessaie dans un instant"
    if status == 400:
        return f"requête refusée par {who} ({msg[:120]})"
    name = type(exc).__name__
    if kind == "network":
        return f"connexion à {who} impossible ou trop lente : réessaie"
    return name


class AIProvider:
    id = "base"
    kind = "chat"

    def health(self) -> dict:
        raise NotImplementedError

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        raise NotImplementedError


class CloudAIProvider(AIProvider):
    """OpenAI-compatible : mêmes outils UniC, avec exécution locale et résultats vérifiables."""

    id = "cloud"
    kind = "chat"
    MAX_ROUNDS = 8

    @staticmethod
    def uses_responses(model: str) -> bool:
        # GPT-6 appelle les fonctions via Responses. Les alias pro historiques ci-dessous
        # sont aussi documentés Responses-only ; leur disponibilité relève du compte API.
        # Les autres modèles/endpoints OpenAI-compatibles gardent Chat Completions.
        return bool(re.match(r"^(?:gpt-6(?:[.-]|$)|(?:gpt-5-pro|o3-pro)(?:-|$))", model or ""))

    def health(self) -> dict:
        ok = bool(settings.openai_api_key)
        return {
            "id": self.id,
            "available": ok,
            "model": settings.openai_model if ok else None,
            "status": "ok" if ok else "not_configured",
            "detail": "" if ok else "OPENAI_API_KEY absent. Le moteur métier UniC fonctionne sans LLM.",
        }

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        model = kwargs.get("model") or settings.openai_model
        if not settings.openai_api_key:
            return AIResult("", self.id, model, False, "OPENAI_API_KEY absent.", error_kind="auth")
        responses = self.uses_responses(model)
        url = settings.openai_base_url.rstrip("/") + ("/responses" if responses else "/chat/completions")
        headers = {"Authorization": f"Bearer {settings.openai_api_key}", "Content-Type": "application/json"}
        history = [{k: v for k, v in m.items() if k != "cache"} for m in messages]
        payload = {
            "model": model,
            "input" if responses else "messages": history,
        }
        # Les modèles de raisonnement refusent temperature et l'ancien max_tokens.
        reasoning = bool(re.match(r"^(?:gpt-[5-9](?:[.-]|$)|o[1-9](?:[.-]|$))", model or ""))
        token_key = "max_output_tokens" if responses else "max_completion_tokens" if reasoning else "max_tokens"
        payload[token_key] = kwargs.get("max_tokens", 8000)
        if responses:
            # Rejeu stateless dans CET appel : aucune réponse stockée côté API, aucun
            # previous_response_id. Le raisonnement chiffré reste opaque et n'est pas journalisé.
            payload.update(store=False, include=["reasoning.encrypted_content"])
        elif not reasoning:
            payload["temperature"] = kwargs.get("temperature", 0.2)
        tools, names = [], set()
        for tool in kwargs.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else {
                "name": tool.get("name"), "description": tool.get("description", ""),
                "parameters": tool.get("input_schema") or tool.get("parameters") or {"type": "object", "properties": {}},
                "strict": False,  # schémas UniC existants : leurs arguments facultatifs restent facultatifs
            }
            if isinstance(fn, dict) and fn.get("name"):
                fn = dict(fn)
                fn.setdefault("strict", False)
                tools.append({"type": "function", **fn} if responses else {"type": "function", "function": fn})
                names.add(fn["name"])
        handler = kwargs.get("tool_handler")
        if tools and handler is not None:
            payload["tools"], payload["parallel_tool_calls"] = tools, False
        else:
            names.clear()
        used: list[str] = []
        tally: list[dict] = []
        completed: dict[str, tuple[str, str]] = {}
        rounds = max(1, min(16, int(kwargs.get("max_rounds") or self.MAX_ROUNDS)))
        raw = {"tools_used": used, "usage": tally, "sources": []}
        try:
            with httpx.Client(timeout=180) as client:
                for turn in range(rounds + 1):
                    cb = STREAM_CB.get()
                    if cb is not None:
                        cb({"t": "status", "text": "OpenAI travaille sur le dossier UniC…"})
                    if turn == rounds and payload.get("tools"):
                        payload["tool_choice"] = "none"   # un dernier appel pour expliquer les résultats, sans autre action
                    r = client.post(url, headers=headers, json=payload)
                    r.raise_for_status()
                    data = r.json()
                    u = data.get("usage") or {}
                    if u:
                        cached = int((u.get("input_tokens_details" if responses else "prompt_tokens_details") or {}).get("cached_tokens") or 0)
                        tally.append({"input": max(0, int(u.get("input_tokens" if responses else "prompt_tokens") or 0) - cached),
                                      "output": int(u.get("output_tokens" if responses else "completion_tokens") or 0), "cache_read": cached,
                                      "cache_write": 0, "web": 0})
                    if responses:
                        output = data.get("output") or []
                        if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
                            raise ValueError("Réponse OpenAI mal formée.")
                        contents = [c for item in output if item.get("type") == "message" for c in item.get("content") or []]
                        refused = any(c.get("type") == "refusal" for c in contents)
                        if refused or (data.get("incomplete_details") or {}).get("reason") == "content_filter":
                            return AIResult("", self.id, model, False, "refusal", raw=raw, error_kind="refusal")
                        if data.get("error"):
                            error = data["error"]
                            raise RuntimeError(str(error.get("code") or "") + ": " + str(error.get("message") or "Échec du fournisseur."))
                        if data.get("status") != "completed":
                            # Une fonction partiellement générée n'est jamais exécutée, même
                            # si ses arguments paraissent décodables. Pas de relance payante.
                            return AIResult("", self.id, model, False,
                                            "Réponse OpenAI incomplète ou interrompue ; aucun nouvel outil n'a été exécuté.",
                                            raw=raw, error_kind="request")
                        functions = [item for item in output if item.get("type") == "function_call"]
                        if any(item.get("status") not in (None, "completed") for item in functions):
                            raise ValueError("Appel d'outil incomplet.")
                        calls = [{"id": item.get("call_id"), "type": "function", "function": {
                            "name": item.get("name"), "arguments": item.get("arguments")}} for item in functions]
                        # Tous les items sont nécessaires : reasoning.encrypted_content,
                        # message.phase, function_call et leurs identifiants restent intacts.
                        history.extend(output)
                        final = [item for item in output if item.get("type") == "message" and item.get("phase") == "final_answer"]
                        if final:
                            contents = [c for item in final for c in item.get("content") or []]
                        text = "\n".join(c.get("text") or "" for c in contents if c.get("type") == "output_text")
                    else:
                        message = data["choices"][0]["message"]
                        refused = bool(message.get("refusal"))
                        calls = message.get("tool_calls") or []
                        text = message.get("content") or ""
                        if calls:
                            history.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
                    if refused:
                        return AIResult("", self.id, model, False, "refusal", raw=raw, error_kind="refusal")
                    if not calls:
                        return AIResult(text, self.id, str(data.get("model") or model), bool(text),
                                        "" if text else "Réponse OpenAI vide.", raw=raw)
                    if turn == rounds:
                        return AIResult("", self.id, model, False,
                                        "La limite d'étapes est atteinte ; les actions déjà effectuées restent enregistrées.", raw=raw)
                    for call in calls:
                        call_id = str(call.get("id") or "")
                        fn = call.get("function") or {}
                        name, arguments = str(fn.get("name") or ""), str(fn.get("arguments") or "{}")
                        signature = name + "\n" + arguments
                        if not call_id:
                            raise ValueError("Appel d'outil sans identifiant.")
                        if call_id in completed:
                            previous, result = completed[call_id]
                            if previous != signature:
                                raise ValueError("Identifiant d'outil réutilisé pour une autre action.")
                        else:
                            try:
                                args = json.loads(arguments)
                            except (ValueError, TypeError):
                                args = None
                            if call.get("type") != "function" or name not in names or handler is None:
                                out = {"error": "Outil non autorisé pour cette demande."}
                            elif not isinstance(args, dict):
                                out = {"error": "Arguments invalides : un objet JSON est requis."}
                            else:
                                if cb is not None:
                                    cb({"t": "status", "text": TOOL_LABELS.get(name, "Je travaille…")})
                                used.append(name)   # avant exécution : même une erreur ne doit pas faire rejouer l'action
                                out = handler(name, args)
                            result = json.dumps(out, ensure_ascii=False, default=str)[:20000]
                            completed[call_id] = signature, result
                        history.append({"type": "function_call_output", "call_id": call_id, "output": result} if responses else
                                       {"role": "tool", "tool_call_id": call_id, "content": result})
        except Exception as exc:
            return AIResult("", self.id, model, False, "OpenAI : " + server_reason(exc), raw=raw,
                            error_kind=classify_exc(exc))
        return AIResult("", self.id, model, False, "Réponse OpenAI indisponible.", raw=raw)


class LocalAIProvider(AIProvider):
    id = "local"
    kind = "chat"

    def health(self) -> dict:
        ok = bool(settings.local_ai_url)
        return {
            "id": self.id,
            "available": ok,
            "model": settings.local_ai_model if ok else None,
            "status": "ok" if ok else "not_configured",
            "detail": "" if ok else "LOCAL_AI_URL absent. Le PC atelier n'est pas requis : le cloud UniC AI continue de fonctionner.",
        }

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        if not settings.local_ai_url:
            return AIResult("", self.id, settings.local_ai_model, False, "not_configured")
        url = settings.local_ai_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": kwargs.get("model") or settings.local_ai_model or "local",
            "messages": messages,
            "temperature": kwargs.get("temperature", 0.2),
        }
        try:
            with httpx.Client(timeout=120) as client:
                r = client.post(url, json=payload)
                r.raise_for_status()
                data = r.json()
            text = data["choices"][0]["message"].get("content") or ""
            return AIResult(text, self.id, payload["model"], True, raw=data)
        except Exception as exc:
            return AIResult("", self.id, settings.local_ai_model, False, str(exc))


# Rappel de progression pour l'écran (flux en direct) : {"t": "status"|"delta"|"reset", ...}. Absent = réponse d'un bloc.
STREAM_CB: ContextVar = ContextVar("unic_stream_cb", default=None)
ROUNDS: ContextVar = ContextVar("unic_tool_rounds", default=0)   # tours d'outils permis pour CET appel (0 = valeur du fournisseur)

STREAM_SINK: ContextVar = ContextVar("unic_stream_sink", default=None)  # où vont les événements (posé par l'API)
CHAT_ENGINE: ContextVar[str] = ContextVar("unic_chat_engine", default="auto")
ENGINE_IDS = ("auto", "claude", "openai")


@contextmanager
def engine_context(engine: str):
    """Choix du patron pour CETTE demande, isolé entre conversations et réinitialisé à la sortie."""
    if engine not in ENGINE_IDS:
        raise ValueError("Moteur inconnu.")
    tok = CHAT_ENGINE.set(engine)
    try:
        yield
    finally:
        CHAT_ENGINE.reset(tok)


class Cancelled(BaseException):
    """Le patron a appuyé sur « Arrêter ». BaseException exprès : les `except Exception` des fournisseurs (repli sans flux,
    nouvel essai) ne doivent JAMAIS l'avaler, sinon la demande repartirait."""


@contextmanager
def live():
    """Active le flux en direct pour UN appel (la réponse principale), pas pour les appels annexes (mémoire…)."""
    tok = STREAM_CB.set(STREAM_SINK.get())
    try:
        yield
    finally:
        STREAM_CB.reset(tok)


def close_tool_budget(send, client, params: dict, resp, rounds: int):
    """Budget de tours d'outils épuisé alors que l'IA en demande encore : ces derniers appels ne sont PAS exécutés
    (aucune action au-delà du budget) et l'IA doit conclure en texte — fait, reste à faire — au lieu d'une réponse vide."""
    if getattr(resp, "stop_reason", "") != "tool_use":
        return resp
    note = json.dumps({"error": f"Limite de {rounds} tours d'outils atteinte : appel NON exécuté. Fais le bilan au patron : "
                       "ce qui est fait, ce qui reste à faire, et propose de continuer."}, ensure_ascii=False)
    results = [{"type": "tool_result", "tool_use_id": b.id, "content": note, "is_error": True}
               for b in resp.content if getattr(b, "type", "") == "tool_use"]
    params["messages"] = params["messages"] + [{"role": "assistant", "content": resp.content},
                                               {"role": "user", "content": results}]
    params["tool_choice"] = {"type": "none"}   # « none » est accepté par tous les modèles (contrairement à « any »)
    return send(client, params)


TOOL_LABELS = {
    "get_prices": "Je regarde les prix…", "calculate_materials": "Je calcule les quantités…",
    "create_quote": "Je prépare le devis…", "create_invoice": "Je prépare la facture…",
    "create_purchase_order": "Je prépare le bon de commande…", "create_delivery_note": "Je prépare le bon de livraison…",
    "revise_document": "Je corrige le document…", "table_info": "Je lis le tableur…", "table_query": "Je calcule sur le tableur…", "list_documents": "Je cherche dans tes documents…",
    "list_directory": "Je consulte l'annuaire…", "read_inbox": "Je lis ta boîte mail…", "search_inbox": "Je cherche dans ta boîte mail…", "read_email": "Je lis le mail…",
    "list_google_reviews": "Je regarde les avis Google…", "google_profile_audit": "J'analyse ta fiche Google…",
    "self_check": "Je me vérifie…", "list_incidents": "Je regarde mes problèmes…", "improve_myself": "Je lance ma correction…",
    "create_agent": "Je crée l'agent…", "code_app": "Je confie la modification à mon développeur…", "code_project": "Je confie le projet à mon développeur…",
    "mail_cleanup_propose": "Je repère les mails inutiles…", "business_calc": "Je fais le calcul…", "weather": "Je regarde la météo…", "exchange_rate": "Je regarde le taux de change…", "method": "Je suis la méthode…", "visit_report": "Je prépare le compte rendu…",
}


class ClaudeAIProvider(AIProvider):
    """API Claude via le SDK officiel `anthropic`. Raisonnement profond à la demande, recherche Internet intégrée."""

    id = "claude"
    kind = "chat"
    # `_20260209` : recherche avec filtrage dynamique (Opus 4.6+ / 5.x, Sonnet 4.6 / 5.x). Les autres modèles (Haiku 4.5 d'UniC vocal…)
    # refusent cette version : il leur faut la recherche de base `_20250305`. Sinon la requête échouait et l'IA répondait « pas d'accès à Internet ».
    WEB_TOOL = {"type": "web_search_20260209", "name": "web_search"}
    WEB_TOOL_BASIC = {"type": "web_search_20250305", "name": "web_search"}
    # lecture d'une page entière (lien donné par le patron, page trouvée par la recherche) : seulement sur les modèles 5.x,
    # où cette version ne demande aucun en-tête bêta ; ailleurs l'IA garde la recherche seule
    FETCH_TOOL = {"type": "web_fetch_20260209", "name": "web_fetch"}
    FETCH_MAX_USES = 4
    _DYNAMIC_WEB_RE = re.compile(r"^claude-(?:opus-(?:5|4-[6-9])|sonnet-(?:5|4-[6-9]))")

    @classmethod
    def web_tool(cls, model: str) -> dict:
        return cls.WEB_TOOL if cls._DYNAMIC_WEB_RE.match(model or "") else cls.WEB_TOOL_BASIC

    def health(self) -> dict:
        ok = bool(settings.anthropic_api_key)
        return {
            "id": self.id,
            "available": ok,
            "model": settings.anthropic_model if ok else None,
            "status": "ok" if ok else "not_configured",
            "detail": "" if ok else "ANTHROPIC_API_KEY absent. Raisonnement profond Claude NON DISPONIBLE.",
        }

    def _client(self):
        import anthropic

        opts = {"api_key": settings.anthropic_api_key, "timeout": 180.0, "max_retries": 2}
        if settings.anthropic_base_url:
            opts["base_url"] = settings.anthropic_base_url
        return anthropic.Anthropic(**opts)

    @staticmethod
    def _send(client, params: dict):
        """Essaie le repli serveur (refus de sécurité → modèle de secours) ; sans lui si l'API le rejette."""
        import anthropic

        from app import usage

        cb = STREAM_CB.get()
        resp = None
        if cb is not None:
            try:
                resp = ClaudeAIProvider._send_stream(client, params, cb)
            except Exception:  # flux impossible : on retombe sur l'appel classique (le texte déjà affiché est effacé)
                cb({"t": "reset"})
        if resp is None:
            try:
                resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
            except anthropic.BadRequestError:
                resp = client.messages.create(**params)
        usage.tally(resp)
        return resp

    @staticmethod
    def _send_stream(client, params: dict, cb):
        """Même requête en flux : le texte arrive mot à mot, les recherches Internet sont annoncées."""
        import anthropic

        def attempt(manager):
            with manager as stream:
                for ev in stream:
                    kind = getattr(ev, "type", "")
                    if kind == "content_block_start" and getattr(ev.content_block, "type", "") == "server_tool_use":
                        cb({"t": "status", "text": "Je cherche sur Internet…"})
                    elif kind == "content_block_start" and getattr(ev.content_block, "type", "") == "thinking":
                        cb({"t": "status", "text": "Je réfléchis…"})
                    elif kind == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                        cb({"t": "delta", "text": ev.delta.text})
                return stream.get_final_message()

        cb({"t": "reset"})
        try:
            return attempt(client.beta.messages.stream(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params))
        except anthropic.BadRequestError:
            cb({"t": "reset"})
            return attempt(client.messages.stream(**params))

    @staticmethod
    def _text_and_sources(resp) -> tuple[str, list[dict]]:
        parts, sources, seen = [], [], set()
        for block in resp.content or []:
            if getattr(block, "type", "") != "text":
                continue
            parts.append(block.text)
            for cit in getattr(block, "citations", None) or []:
                url = getattr(cit, "url", None)
                if url and url not in seen:
                    seen.add(url)
                    sources.append({"title": getattr(cit, "title", "") or url, "url": url})
        return "".join(parts).strip(), sources

    MAX_ROUNDS = 8  # tours d'outils maximum par réponse (une tâche complexe peut en demander plus : max_rounds, borné à 16)

    def _run(self, client, params: dict, handler, used: list[str]):
        """Boucle : pause_turn (recherche longue) et tool_use (connecteurs). Rend la dernière réponse."""
        rounds = ROUNDS.get() or self.MAX_ROUNDS
        resp = self._send(client, params)
        for _ in range(rounds):
            stop = getattr(resp, "stop_reason", "")
            if stop == "pause_turn":
                params["messages"] = params["messages"] + [{"role": "assistant", "content": resp.content}]
            elif stop == "tool_use" and handler is not None:
                results = []
                for block in resp.content:
                    if getattr(block, "type", "") != "tool_use":
                        continue
                    used.append(block.name)
                    cb = STREAM_CB.get()
                    if cb is not None:
                        cb({"t": "status", "text": TOOL_LABELS.get(block.name, "Je travaille…")})
                    out = handler(block.name, dict(block.input or {}))
                    item = {"type": "tool_result", "tool_use_id": block.id,
                            "content": json.dumps(out, ensure_ascii=False, default=str)[:20000]}
                    if isinstance(out, dict) and out.get("error"):
                        item["is_error"] = True
                    results.append(item)
                params["messages"] = params["messages"] + [
                    {"role": "assistant", "content": resp.content},
                    {"role": "user", "content": results},  # tous les résultats dans UN seul message
                ]
            else:
                break
            resp = self._send(client, params)
        return close_tool_budget(self._send, client, params, resp, rounds) if handler is not None else resp

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        rtok = ROUNDS.set(max(1, min(16, int(kwargs["max_rounds"]))) if kwargs.get("max_rounds") else 0)
        try:
            return self._complete(messages, **kwargs)
        finally:
            ROUNDS.reset(rtok)

    def _complete(self, messages: list[dict], **kwargs) -> AIResult:
        model = kwargs.get("model") or settings.anthropic_model
        if not settings.anthropic_api_key:
            return AIResult("", self.id, model, False, "not_configured")
        sys_msgs = [m for m in messages if m["role"] == "system"]
        turns = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
        params: dict = {"model": model, "max_tokens": kwargs.get("max_tokens", 8000), "messages": turns}
        if any(m.get("cache") for m in sys_msgs):
            # Cache de prompt (réduit le prix des textes qui se répètent à chaque message ; le contenu lu par l'IA ne change pas) :
            # la partie stable (règles) est marquée ; la partie qui varie (mémoire, base, fichiers) vient après, sans marque.
            params["system"] = [{"type": "text", "text": m["content"], **({"cache_control": {"type": "ephemeral"}} if m.get("cache") else {})}
                                for m in sys_msgs if m["content"]]
        elif sys_msgs:
            params["system"] = "\n\n".join(m["content"] for m in sys_msgs)
        if kwargs.get("effort"):
            params["output_config"] = {"effort": kwargs["effort"]}
        if kwargs.get("thinking"):
            params["thinking"] = {"type": "adaptive"}   # raisonnement profond (ex. atelier de réparation)
        web = bool(kwargs.get("web")) and settings.web_search_enabled
        client_tools = list(kwargs.get("tools") or [])
        handler = kwargs.get("tool_handler")
        max_uses = int(kwargs.get("web_max_uses") or settings.web_search_max_uses)   # recherche approfondie : plus de recherches (research.py)
        fetch = web and bool(kwargs.get("fetch")) and bool(self._DYNAMIC_WEB_RE.match(model or ""))
        tools = ([{**self.web_tool(model), "max_uses": max_uses}] if web else []) \
            + ([{**self.FETCH_TOOL, "max_uses": int(kwargs.get("fetch_max_uses") or self.FETCH_MAX_USES)}] if fetch else []) + client_tools
        if tools:
            params["tools"] = tools
        used: list[str] = []
        from app import usage as _usage
        tally: list[dict] = []
        _tok = _usage.TALLY.set(tally)
        try:
            client = self._client()
            try:
                resp = self._run(client, params, handler, used)
            except Exception as exc:
                if not web or used:
                    raise
                # la recherche Internet est refusée (non activée sur le compte Anthropic ?) : on répond sans elle
                logger.warning("Recherche Internet refusée (modèle %s) : %s", model, explain_error(exc))   # visible : sans trace, l'IA disait « pas d'accès à Internet » sans raison connue
                params["messages"], web, used = turns, False, []
                if client_tools:
                    params["tools"] = client_tools
                else:
                    params.pop("tools", None)
                resp = self._run(client, params, handler, used)
            if getattr(resp, "stop_reason", "") == "refusal":
                return AIResult("", self.id, model, False, "refusal", raw={"tools_used": used, "usage": tally}, error_kind="refusal")
            text, sources = self._text_and_sources(resp)
            if web and sources and not kwargs.get("sources_raw"):
                text += "\n\n**Sources**\n" + "\n".join(f"- [{s['title']}]({s['url']})" for s in sources[:6])
            return AIResult(text, self.id, model, bool(text), "" if text else "empty",
                            raw={"tools_used": used, "usage": tally, "sources": sources if web else []})
        except Exception as exc:  # la clé n'apparaît jamais dans le message
            return AIResult("", self.id, model, False, f"claude: {explain_error(exc)}",
                            raw={"tools_used": used, "usage": tally}, error_kind=classify_exc(exc))
        finally:
            _usage.TALLY.reset(_tok)


class VibecodeAIProvider(AIProvider):
    """Vibecode.moe — relais compatible Anthropic Messages (doc : vibecode.moe/setup/cc), fournisseur SECONDAIRE.

    Même protocole (SDK officiel `anthropic`, base_url=https://vibecode.moe), donc mêmes familles de modèles,
    streaming et outils client. Différences VOLONTAIRES avec ClaudeAIProvider, parce que c'est un endpoint tiers :
    - pas de bêta Anthropic (`server-side-fallback`) : non garanti hors api.anthropic.com ;
    - pas d'outil serveur `web_search_20260209` : spécifique à Anthropic (la recherche Internet reste Claude) ;
    - « system » envoyé en texte simple : pas de cache_control de prompt sur le relais ;
    - si une option avancée (effort / thinking / tools) est refusée (400), UN seul réessai en requête minimale
      (texte seul) : dégradation interne, jamais une boucle, jamais un autre fournisseur.
    """

    id = "vibecode"
    kind = "chat"
    MAX_ROUNDS = 8  # tours d'outils maximum par réponse

    def health(self) -> dict:
        ok = bool(settings.vibecode_enabled and settings.vibecode_api_key)
        return {
            "id": self.id,
            "available": ok,
            "model": settings.vibecode_sonnet_model if ok else None,
            "status": "ok" if ok else "not_configured",
            "detail": "" if ok else "VIBECODE_API_KEY absent (ou VIBECODE_ENABLED=false). Relais secondaire inactif : Anthropic reste prioritaire.",
        }

    def _client(self):
        import anthropic

        # base_url SANS « /v1 » : le SDK ajoute lui-même /v1/messages (doc Vibecode : ANTHROPIC_BASE_URL=https://vibecode.moe)
        return anthropic.Anthropic(
            api_key=settings.vibecode_api_key,
            base_url=settings.vibecode_base_url or "https://vibecode.moe",
            timeout=settings.vibecode_timeout_s,
            max_retries=settings.vibecode_max_retries,   # retries internes (429/5xx/connexion) avec backoff exponentiel
        )

    @staticmethod
    def _send_stream(client, params: dict, cb):
        """Flux standard (pas de bêta) : le texte arrive mot à mot."""

        def attempt(manager):
            with manager as stream:
                for ev in stream:
                    kind = getattr(ev, "type", "")
                    if kind == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                        cb({"t": "delta", "text": ev.delta.text})
                    elif kind == "content_block_start" and getattr(ev.content_block, "type", "") == "thinking":
                        cb({"t": "status", "text": "Je réfléchis…"})
                return stream.get_final_message()

        cb({"t": "reset"})
        return attempt(client.messages.stream(**params))

    @staticmethod
    def _send(client, params: dict):
        from app import usage

        cb = STREAM_CB.get()
        resp = None
        if cb is not None:
            try:
                resp = VibecodeAIProvider._send_stream(client, params, cb)
            except Exception:  # flux impossible : on retombe sur l'appel classique (le texte déjà affiché est effacé)
                cb({"t": "reset"})
        if resp is None:
            resp = client.messages.create(**params)
        usage.tally(resp)
        return resp

    def _run(self, client, params: dict, handler, used: list[str]):
        """Boucle tool_use (connecteurs) / pause_turn. Rend la dernière réponse."""
        resp = self._send(client, params)
        for _ in range(self.MAX_ROUNDS):
            stop = getattr(resp, "stop_reason", "")
            if stop == "pause_turn":
                params["messages"] = params["messages"] + [{"role": "assistant", "content": resp.content}]
            elif stop == "tool_use" and handler is not None:
                results = []
                for block in resp.content:
                    if getattr(block, "type", "") != "tool_use":
                        continue
                    used.append(block.name)
                    cb = STREAM_CB.get()
                    if cb is not None:
                        cb({"t": "status", "text": TOOL_LABELS.get(block.name, "Je travaille…")})
                    out = handler(block.name, dict(block.input or {}))
                    item = {"type": "tool_result", "tool_use_id": block.id,
                            "content": json.dumps(out, ensure_ascii=False, default=str)[:20000]}
                    if isinstance(out, dict) and out.get("error"):
                        item["is_error"] = True
                    results.append(item)
                params["messages"] = params["messages"] + [
                    {"role": "assistant", "content": resp.content},
                    {"role": "user", "content": results},  # tous les résultats dans UN seul message
                ]
            else:
                break
            resp = self._send(client, params)
        return close_tool_budget(self._send, client, params, resp, self.MAX_ROUNDS) if handler is not None else resp

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        # L'identifiant Vibecode est toujours celui réellement envoyé (Sonnet/Opus/Haiku configurables dans .env).
        model = vibecode_model_for(kwargs.get("model"))
        if not (settings.vibecode_enabled and settings.vibecode_api_key):
            return AIResult("", self.id, model, False, "not_configured", error_kind="other")
        sys_msgs = [m for m in messages if m["role"] == "system" and isinstance(m.get("content"), str)]
        turns = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
        params: dict = {"model": model, "max_tokens": kwargs.get("max_tokens", 8000), "messages": turns}
        if sys_msgs:
            params["system"] = "\n\n".join(m["content"] for m in sys_msgs)   # texte simple, sans cache_control
        if kwargs.get("effort"):
            params["output_config"] = {"effort": kwargs["effort"]}
        if kwargs.get("thinking"):
            params["thinking"] = {"type": "adaptive"}
        tools = list(kwargs.get("tools") or [])
        handler = kwargs.get("tool_handler")
        if tools:
            params["tools"] = tools
        used: list[str] = []
        from app import usage as _usage
        tally: list[dict] = []
        _tok = _usage.TALLY.set(tally)
        try:
            client = self._client()
            try:
                resp = self._run(client, params, handler, used)
            except Exception as exc:
                import anthropic
                rich = any(k in params for k in ("output_config", "thinking", "tools"))
                if used or not (rich and isinstance(exc, anthropic.BadRequestError)):
                    raise
                # Le relais rejette une option avancée : UN seul réessai en requête minimale (texte seul).
                logger.debug("vibecode : option avancée refusée (%s), réessai en requête minimale", type(exc).__name__)
                minimal = {k: params[k] for k in ("model", "max_tokens", "messages", "system") if k in params}
                used.clear()
                resp = self._run(client, minimal, None, used)
            if getattr(resp, "stop_reason", "") == "refusal":
                return AIResult("", self.id, model, False, "refusal", raw={"tools_used": used, "usage": tally}, error_kind="refusal")
            text, _sources = ClaudeAIProvider._text_and_sources(resp)   # pas de sources web côté Vibecode
            return AIResult(text, self.id, model, bool(text), "" if text else "empty", raw={"tools_used": used, "usage": tally})
        except Exception as exc:  # la clé n'apparaît jamais dans le message
            return AIResult("", self.id, model, False,
                            f"vibecode: {explain_error(exc, who='Vibecode', key_env='VIBECODE_API_KEY', console='vibecode.moe (crédits)')}",
                            raw={"tools_used": used, "usage": tally}, error_kind=classify_exc(exc))
        finally:
            _usage.TALLY.reset(_tok)


class PCWorkerProvider(AIProvider):
    """Secours quand Claude ne répond pas : d'abord les réponses validées (Retenir), puis le modèle local du PC s'il est allumé."""
    id = "pc"
    kind = "chat"

    def health(self) -> dict:
        from app import localworker
        st = localworker.status()
        return {"id": self.id, "available": st["online"], "model": st["model"] or None,
                "status": "ok" if st["online"] else "offline",
                "detail": "" if st["online"] else "PC éteint ou appli Windows fermée : seules les réponses validées servent de secours."}

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        from app import learned, localworker
        from app.database import SessionLocal
        question = next((m["content"] for m in reversed(messages) if m.get("role") == "user" and isinstance(m.get("content"), str)), "")
        with SessionLocal() as db:
            known = learned.local_reply(db, question)
            if known:   # lecture seule : pas d'écriture pendant que la conversation s'enregistre
                return AIResult(known, "learned", "réponses validées", True)
        text, model = localworker.ask(None, messages)
        if text:
            return AIResult(text, self.id, model or "local", True)
        return AIResult("", self.id, "", False, "offline")


class VisionAIProvider(AIProvider):
    id = "vision"
    kind = "vision"

    def health(self) -> dict:
        ok = bool(settings.openai_api_key)
        return {
            "id": self.id,
            "available": ok,
            "status": "ok" if ok else "not_configured",
            "detail": "" if ok else "Vision NON DISPONIBLE sans clé cloud. Les photos sont stockées, pas interprétées.",
        }

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        return CloudAIProvider().complete(messages, **kwargs)


class EmbeddingProvider(AIProvider):
    id = "embedding"
    kind = "embedding"

    def health(self) -> dict:
        key = settings.embedding_api_key or settings.openai_api_key
        return {
            "id": self.id,
            "available": bool(key),
            "model": settings.embedding_model if key else None,
            "status": "ok" if key else "not_configured",
            "detail": "" if key else "Embeddings NON DISPONIBLES. La recherche documentaire utilise l'index lexical.",
        }

    def complete(self, messages: list[dict], **kwargs) -> AIResult:
        return AIResult("", self.id, settings.embedding_model, False, "use embed()")

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        key = settings.embedding_api_key or settings.openai_api_key
        if not key:
            return None
        base = (settings.embedding_base_url or settings.openai_base_url).rstrip("/")
        try:
            with httpx.Client(timeout=60) as client:
                r = client.post(
                    base + "/embeddings",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": settings.embedding_model, "input": texts},
                )
                r.raise_for_status()
                data = r.json()
            return [d["embedding"] for d in data["data"]]
        except Exception:
            return None


def vibecode_model_for(requested: str | None) -> str:
    """Traduit l'identifiant demandé (familles Anthropic officielles) vers l'identifiant Vibecode équivalent.

    Sonnet = tâches quotidiennes (programmation, rédaction) · Opus = raisonnement et problèmes complexes ·
    Haiku = voix rapide. Les identifiants Vibecode sont configurables (.env) ; le résultat est celui
    réellement envoyé à l'API et enregistré dans AIResult.model.
    """
    req = (requested or "").lower()
    if "opus" in req:
        return settings.vibecode_opus_model
    if "haiku" in req:
        return settings.vibecode_haiku_model or settings.vibecode_sonnet_model
    return settings.vibecode_sonnet_model


def _readonly_tool_guard(handler, safe_names):
    """Enveloppe un handler d'outils pour le relais Vibecode : tout outil hors lecture seule
    (agents.SAFE_TOOLS) est refusé SANS exécution — même un nom inventé par le modèle."""
    def guarded(name, args):
        if name not in safe_names:
            return {"error": "outil non autorisé"}
        return handler(name, args)
    return guarded


# ---------- refroidisseur (circuit breaker) : après un échec « quota »/« auth », ne pas réessayer tout de suite ----------
_CB_LOCK = threading.Lock()
_CB: dict[str, tuple[float, str]] = {}   # id fournisseur -> (monotonic du dernier échec, kind)


def _cooldown_active(pid: str, kinds: tuple[str, ...] = ("quota", "auth")) -> bool:
    """Vrai si le fournisseur a échoué récemment (quota/auth) : les appels suivants sautent directement au relais."""
    window = settings.ai_quota_cooldown_s
    if window <= 0:
        return False
    with _CB_LOCK:
        hit = _CB.get(pid)
    return bool(hit and hit[1] in kinds and (time.monotonic() - hit[0]) < window)


def _mark_failure(pid: str, kind: str) -> None:
    with _CB_LOCK:
        _CB[pid] = (time.monotonic(), kind)


def reset_circuit_breakers() -> None:
    """Oublie les refroidissements (tests, rechargement de configuration)."""
    with _CB_LOCK:
        _CB.clear()


PROVIDERS: dict[str, AIProvider] = {
    "cloud": CloudAIProvider(),
    "local": LocalAIProvider(),
    "claude": ClaudeAIProvider(),
    "vibecode": VibecodeAIProvider(),
    "pc": PCWorkerProvider(),
    "vision": VisionAIProvider(),
    "embedding": EmbeddingProvider(),
}


def provider_chain(deep: bool = False) -> list[AIProvider]:
    """Ordre d'essai : Claude (Anthropic officiel) TOUJOURS en premier ; Vibecode (relais payant secondaire)
    juste après ; puis les secours locaux (PC, modèle local, OpenAI-compatible). Seuls les fournisseurs configurés sont gardés."""
    if not settings.llm_enabled:
        return []
    selected = CHAT_ENGINE.get()
    if selected != "auto":
        provider = PROVIDERS["cloud" if selected == "openai" else "claude"]
        return [provider] if provider.health()["available"] else []
    order = ["claude", "vibecode", "pc", "local", "cloud"]
    return [PROVIDERS[k] for k in order if PROVIDERS[k].health()["available"]]


def pick_chat_provider(deep: bool = False) -> AIProvider:
    chain = provider_chain(deep)
    return chain[0] if chain else PROVIDERS["local"]


def chat_complete(messages: list[dict], deep: bool = False, web: bool = False, tools: list | None = None,
                  tool_handler=None, **kwargs) -> AIResult:
    """Essaie chaque fournisseur configuré jusqu'à obtenir un texte (PC éteint → secours).

    Basculement vers Vibecode (relais payant secondaire) MAÎTRISÉ, jamais aveugle :
    - Anthropic officiel d'abord. Seuls ses échecs classés « quota » (crédit), « rate » (429), « auth »,
      « network » ou « server » autorisent l'essai de Vibecode ; une erreur de requête (400/404/422),
      un refus ou une erreur inconnue ne déclenchent PAS de bascule vers un fournisseur payant.
    - Un seul passage, ordre fixe, séquentiel : jamais deux requêtes payantes simultanées pour une même
      tâche, et jamais de retour arrière (Vibecode en échec → secours local, pas un nouvel essai Claude).
    - Tentatives limitées : le SDK gère les retries internes (429/5xx/connexion, backoff exponentiel,
      max_retries borné) ; aucun retry applicatif au-delà, aucune boucle de basculement.
    - Refroidissement : après un échec « quota » (402/crédit épuisé) ou « auth » (clé refusée) d'Anthropic,
      celui-ci n'est pas réessayé pendant AI_QUOTA_COOLDOWN_S secondes. Un 429 (« rate ») est transitoire :
      il ne refroidit PAS (Claude est réessayé au message suivant). Et le refroidissement ne s'applique que
      si Vibecode est configuré : sans relais, Claude est toujours essayé.
    - Vibecode n'a que les outils en LECTURE seule (agents.SAFE_TOOLS) : le relais ne crée, ne modifie
      ni ne supprime aucun document. Le handler est enveloppé : tout appel d'outil hors SAFE_TOOLS
      (même un nom inventé par le modèle) est refusé SANS exécution.
    """
    last = AIResult("", "none", "", False, "not_configured")
    skip_vibecode = False
    has_vibecode = PROVIDERS["vibecode"].health()["available"]   # sans relais configuré, Claude est toujours essayé
    for provider in provider_chain(deep):
        if provider.id == "vibecode" and skip_vibecode:
            continue   # l'échec précédent ne justifiait pas un appel payant (requête refusée, refus, erreur inconnue)
        if provider.id == "claude" and CHAT_ENGINE.get() == "auto" and has_vibecode and _cooldown_active("claude"):
            last = AIResult("", "claude", settings.anthropic_model, False, "cooldown_quota", error_kind="quota")
            continue   # crédit/auth récent + relais configuré : on ne martèle pas l'officiel, le relais prend le relais
        if provider.id not in ("claude", "vibecode"):   # les autres moteurs ne connaissent ni le cache ni plusieurs messages « system » : un seul, sans marque
            sysm = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
            rest = [{k: v for k, v in m.items() if k != "cache"} for m in messages if m["role"] != "system"]
            plain = ([{"role": "system", "content": sysm}] if sysm else []) + rest
        else:
            plain = messages
        opts = dict(kwargs)
        if provider.id == "claude":
            opts.setdefault("model", settings.anthropic_model if deep else settings.anthropic_fast_model)
            opts.setdefault("effort", "high" if deep else "medium")
            opts["web"] = web
            opts["tools"], opts["tool_handler"] = tools, tool_handler
            opts.setdefault("max_tokens", 16000 if deep else 8000)
        elif provider.id == "vibecode":
            # traduction de l'identifiant demandé vers l'identifiant Vibecode (Sonnet/Opus/Haiku configurables)
            wanted = opts.pop("model", None) or (settings.anthropic_model if deep else settings.anthropic_fast_model)
            opts["model"] = vibecode_model_for(wanted)
            # Le relais n'expose que les outils en LECTURE seule (agents.SAFE_TOOLS) : jamais de création de
            # documents. Le handler est enveloppé : un outil non sûr (même un nom inventé par le modèle)
            # est refusé SANS exécution.
            if tools:
                from app import agents
                safe = [t for t in tools if isinstance(t, dict) and t.get("name") in agents.SAFE_TOOLS]
                opts["tools"] = safe or None
                opts["tool_handler"] = (_readonly_tool_guard(tool_handler, agents.SAFE_TOOLS)
                                        if safe and tool_handler is not None else None)
            else:
                opts["tools"], opts["tool_handler"] = None, None
            opts.setdefault("max_tokens", 16000 if deep else 8000)
            # « web » ignoré volontairement : l'outil serveur web_search est spécifique à Anthropic, pas au relais
        elif provider.id == "cloud":
            # Les outils métier sont communs ; l'adaptation de protocole reste dans le fournisseur.
            if str(opts.get("model") or "").startswith("claude-"):
                opts.pop("model")
            opts["tools"], opts["tool_handler"] = tools, tool_handler
            opts.setdefault("max_tokens", 16000 if deep else 8000)
        res = provider.complete(plain, **opts)
        if res.available and res.text:
            return res
        if (res.raw or {}).get("tools_used"):
            return res   # une action a pu réussir avant l'échec réseau : jamais rejouée chez un autre fournisseur
        if res.error_kind == "refusal" or res.error == "refusal":
            return res
        if provider.id == "claude":
            if res.error_kind in ("quota", "auth"):
                # Refroidissement UNIQUEMENT sur crédit épuisé (402) ou clé refusée : un 429 (« rate ») est
                # transitoire, il bascule vers Vibecode mais ne refroidit pas Claude.
                _mark_failure("claude", res.error_kind)
            if res.error_kind not in ("quota", "rate", "auth", "network", "server"):
                skip_vibecode = True   # requête refusée / refus / erreur inconnue : pas de bascule aveugle vers un payant
        last = res
    return last


def deep_available() -> bool:
    key = "cloud" if CHAT_ENGINE.get() == "openai" else "claude"
    return PROVIDERS[key].health()["available"]


def engines_status(default_engine: str = "auto") -> dict:
    """Présence de configuration, sans appel payant ni affirmation que la clé a été testée."""
    engines = []
    for engine, pid, label in (("claude", "claude", "Claude"), ("openai", "cloud", "OpenAI")):
        h = PROVIDERS[pid].health()
        configured = bool(h["available"])
        engines.append({"id": engine, "label": label, "configured": configured,
                        "model": h.get("model") or "", "status": "configured" if configured else "not_configured",
                        "detail": "Clé configurée ; connexion non testée." if configured else h.get("detail", "Clé absente.")})
    return {"enabled": settings.llm_enabled, "default_engine": default_engine if default_engine in ENGINE_IDS else "auto",
            "engines": engines, "collaboration_available": settings.llm_enabled and all(e["configured"] for e in engines)}


def providers_health() -> list[dict]:
    return [p.health() for p in PROVIDERS.values()]

