"""OpenAI partage les outils UniC ; coopération explicite, sans doublon ni facturation simulée."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app import ai, roundtable, usage
from app.config import settings


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "llm_enabled", True)
    monkeypatch.setattr(settings, "openai_api_key", "test-openai-placeholder")
    monkeypatch.setattr(settings, "openai_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "openai_base_url", "https://api.openai.com/v1")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-claude-placeholder")
    monkeypatch.setattr(settings, "vibecode_api_key", "")
    ai.reset_circuit_breakers()
    yield
    ai.reset_circuit_breakers()


def answer(text="Terminé.", calls=None, model="gpt-4o-mini"):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = calls
    return {"model": model, "choices": [{"message": message}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 30}}}


def call(name="list_documents", arguments='{"kind":"quote"}', cid="call-1"):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": arguments}}


TOOL = {"name": "list_documents", "description": "Documents UniC", "input_schema": {
    "type": "object", "properties": {"kind": {"type": "string"}}, "required": ["kind"], "additionalProperties": False}}


def fake_http(monkeypatch, replies):
    sent = []
    pending = iter(replies)

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, *, headers, json):
            sent.append({"url": url, "payload": copy.deepcopy(json)})
            item = next(pending)
            if isinstance(item, Exception):
                raise item
            return httpx.Response(200, json=item, request=httpx.Request("POST", url))

    monkeypatch.setattr(ai.httpx, "Client", Client)
    return sent


def test_openai_executes_shared_tool_and_passes_result_once(monkeypatch, configured):
    sent = fake_http(monkeypatch, [answer(None, [call()]), answer(None, [call()]), answer("Le devis UC-42 est disponible.")])
    executed = []

    def handler(name, args):
        executed.append((name, args))
        return {"number": "UC-42"}

    res = ai.CloudAIProvider().complete([{"role": "system", "content": "Règles", "cache": True},
                                       {"role": "user", "content": "Retrouve le devis."}], tools=[TOOL], tool_handler=handler)
    assert res.available and "UC-42" in res.text
    assert executed == [("list_documents", {"kind": "quote"})]
    assert sent[0]["payload"]["tools"][0]["function"]["parameters"] == TOOL["input_schema"]
    assert sent[0]["payload"]["parallel_tool_calls"] is False
    assert "cache" not in sent[0]["payload"]["messages"][0]
    last = sent[1]["payload"]["messages"][-1]
    assert last["role"] == "tool" and last["tool_call_id"] == "call-1"
    assert json.loads(last["content"])["number"] == "UC-42"
    assert res.raw["tools_used"] == ["list_documents"]
    assert len(res.raw["usage"]) == 3
    assert res.raw["usage"][0] == {"input": 70, "output": 20, "cache_read": 30, "cache_write": 0, "web": 0}


def test_unknown_tool_and_bad_arguments_never_reach_handler(monkeypatch, configured):
    sent = fake_http(monkeypatch, [answer(None, [call("delete_all"), call(arguments="[]", cid="call-2")]), answer("Arguments à corriger.")])
    def handler(*args):
        pytest.fail("Un outil non proposé ou des arguments invalides ne doivent pas être exécutés.")
    res = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], tools=[TOOL], tool_handler=handler)
    assert res.available and res.raw["tools_used"] == []
    results = [m for m in sent[1]["payload"]["messages"] if m["role"] == "tool"]
    assert len(results) == 2 and all("error" in json.loads(m["content"]) for m in results)


@pytest.mark.parametrize("model", ["gpt-5.4", "o3"])
def test_reasoning_model_parameters(monkeypatch, configured, model):
    sent = fake_http(monkeypatch, [answer("ok", model=model)])
    result = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], model=model, max_tokens=1200)
    assert result.available
    payload = sent[0]["payload"]
    assert payload["max_completion_tokens"] == 1200
    assert "max_tokens" not in payload and "temperature" not in payload


def response_output(text=None, calls=(), model="gpt-6-astra", status="completed", extra=()):
    output = list(extra) + [dict(type="function_call", id="fc_" + c["id"], call_id=c["id"],
                                status="completed", **c["function"]) for c in calls]
    if text is not None:
        output.append({"type": "message", "id": "msg_final", "role": "assistant", "status": "completed",
                       "phase": "final_answer", "content": [{"type": "output_text", "text": text, "annotations": []}]})
    return {"id": "resp_test", "model": model, "status": status, "output": output,
            "usage": {"input_tokens": 100, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 30}}}


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-5-pro", "o3-pro-2025-06-10"])
def test_responses_transport_is_explicit_and_stateless(monkeypatch, configured, model):
    sent = fake_http(monkeypatch, [response_output("ok", model=model)])
    result = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], model=model, max_tokens=1200)
    assert result.available and result.text == "ok"
    payload = sent[0]["payload"]
    assert sent[0]["url"] == "https://api.openai.com/v1/responses"
    assert payload["max_output_tokens"] == 1200 and payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert "messages" not in payload and "previous_response_id" not in payload
    assert not {"max_tokens", "max_completion_tokens", "temperature"}.intersection(payload)


def test_responses_tool_loop_preserves_encrypted_reasoning_phase_and_call_ids(monkeypatch, configured):
    reasoning = {"type": "reasoning", "id": "rs_test", "summary": [], "encrypted_content": "opaque-test-placeholder"}
    commentary = {"type": "message", "id": "msg_progress", "role": "assistant", "status": "completed",
                  "phase": "commentary", "content": [{"type": "output_text", "text": "Je consulte le devis.", "annotations": []}]}
    first = response_output(calls=[call()], extra=[reasoning, commentary])
    sent = fake_http(monkeypatch, [first, response_output(calls=[call()]), response_output("Le devis UC-42 est disponible.")])
    executed = []
    result = ai.CloudAIProvider().complete([{"role": "system", "content": "Règles", "cache": True},
                                          {"role": "user", "content": "Retrouve le devis."}],
                                         model="gpt-6-astra", tools=[TOOL],
                                         tool_handler=lambda n, a: executed.append((n, a)) or {"number": "UC-42"})
    assert result.available and "UC-42" in result.text
    assert executed == [("list_documents", {"kind": "quote"})]
    assert all(item["url"].endswith("/responses") for item in sent)
    tool = sent[0]["payload"]["tools"][0]
    assert tool["name"] == TOOL["name"] and tool["parameters"] == TOOL["input_schema"]
    assert tool["strict"] is False and "function" not in tool
    assert sent[0]["payload"]["parallel_tool_calls"] is False
    history = sent[1]["payload"]["input"]
    assert "cache" not in history[0]
    assert history[2:-1] == first["output"]  # préserve les items complets, y compris encrypted_content et phase
    assert history[-1]["type"] == "function_call_output" and history[-1]["call_id"] == "call-1"
    assert json.loads(history[-1]["output"]) == {"number": "UC-42"}
    assert result.raw["tools_used"] == ["list_documents"] and len(result.raw["usage"]) == 3
    assert result.raw["usage"][0] == {"input": 70, "output": 20, "cache_read": 30, "cache_write": 0, "web": 0}
    assert "opaque-test-placeholder" not in json.dumps(result.raw)


def test_responses_failure_after_action_never_replays_or_switches_protocol(monkeypatch, configured):
    monkeypatch.setattr(settings, "openai_model", "gpt-6-astra")
    sent = fake_http(monkeypatch, [response_output(calls=[call()]), httpx.ReadTimeout("network timeout")])
    executed = []
    class Fallback:
        id = "local"
        def complete(self, *args, **kwargs):
            pytest.fail("Aucun repli après l'action OpenAI.")
    monkeypatch.setattr(ai, "provider_chain", lambda deep=False: [ai.CloudAIProvider(), Fallback()])
    result = ai.chat_complete([{"role": "user", "content": "q"}], tools=[TOOL],
                              tool_handler=lambda n, a: executed.append(n) or {"ok": True})
    assert not result.available and result.error_kind == "network"
    assert result.raw["tools_used"] == executed == ["list_documents"]
    assert len(sent) == 2 and all(item["url"].endswith("/responses") for item in sent)


def test_responses_refusal_records_usage_and_does_not_execute_tools(monkeypatch, configured):
    refusal = {"type": "message", "id": "msg_refusal", "role": "assistant", "status": "completed",
               "content": [{"type": "refusal", "refusal": "Cette demande est refusée."}]}
    fake_http(monkeypatch, [response_output(calls=[call()], extra=[refusal])])
    result = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], model="gpt-6-astra", tools=[TOOL],
                                         tool_handler=lambda *a: pytest.fail("Un refus n'exécute aucun outil."))
    assert not result.available and result.error_kind == "refusal"
    assert result.raw["tools_used"] == [] and result.raw["usage"][0]["output"] == 20


@pytest.mark.parametrize("failure", ["incomplete", "changed_call", "budget"])
def test_responses_incomplete_conflicting_call_and_budget_stop_actions(monkeypatch, configured, failure):
    replies = [response_output(calls=[call()])]
    if failure == "incomplete":
        replies = [response_output(calls=[call()], status="incomplete")]
    elif failure == "changed_call":
        replies.append(response_output(calls=[call(arguments='{"kind":"invoice"}')]))
    else:
        replies.append(response_output(calls=[call(cid="call-2")]))
    sent = fake_http(monkeypatch, replies)
    executed = []
    result = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], model="gpt-6-astra",
                                         tools=[TOOL], max_rounds=1 if failure == "budget" else 3,
                                         tool_handler=lambda n, a: executed.append(n) or {"ok": True})
    assert not result.available
    assert executed == ([] if failure == "incomplete" else ["list_documents"])
    if failure == "budget":
        assert sent[-1]["payload"]["tool_choice"] == "none"
    if failure == "changed_call":
        assert "réutilisé" in result.error


def test_custom_compatible_model_keeps_chat_completions_transport(monkeypatch, configured):
    monkeypatch.setattr(settings, "openai_base_url", "https://example.test/v1")
    sent = fake_http(monkeypatch, [answer("ok", model="custom-compatible")])
    result = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], model="custom-compatible")
    assert result.available and sent[0]["url"] == "https://example.test/v1/chat/completions"


def test_failure_after_tool_never_replays_with_fallback(monkeypatch, configured):
    fake_http(monkeypatch, [answer(None, [call()]), httpx.ReadTimeout("network timeout")])
    executed = []
    class Fallback:
        id = "local"
        def complete(self, *args, **kwargs):
            pytest.fail("Pas de fallback après exécution d'un outil.")
    monkeypatch.setattr(ai, "provider_chain", lambda deep=False: [ai.CloudAIProvider(), Fallback()])
    result = ai.chat_complete([{"role": "user", "content": "q"}], tools=[TOOL],
                              tool_handler=lambda n, a: executed.append(n) or {"ok": True})
    assert not result.available and result.error_kind == "network"
    assert executed == ["list_documents"] and result.raw["tools_used"] == executed


def test_tool_budget_finishes_without_executing_another_action(monkeypatch, configured):
    sent = fake_http(monkeypatch, [answer(None, [call()]), answer(None, [call(cid="call-2")])])
    executed = []
    result = ai.CloudAIProvider().complete([{"role": "user", "content": "q"}], tools=[TOOL], max_rounds=1,
                                          tool_handler=lambda n, a: executed.append(n) or {"ok": True})
    assert not result.available and "limite" in result.error
    assert executed == ["list_documents"]
    assert sent[1]["payload"]["tool_choice"] == "none"


def test_engine_choice_is_strict_and_isolated_between_threads(configured, monkeypatch):
    def selected(engine):
        with ai.engine_context(engine):
            return [p.id for p in ai.provider_chain()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(selected, ["openai", "claude"])) == [["cloud"], ["claude"]]
    assert ai.CHAT_ENGINE.get() == "auto"
    monkeypatch.setattr(settings, "openai_api_key", "")
    assert selected("openai") == []  # pas de bascule Claude quand OpenAI a été choisi
    monkeypatch.setattr(settings, "llm_enabled", False)
    assert selected("claude") == []


def test_collaboration_has_real_separate_views_without_tools(monkeypatch, configured):
    calls = []
    monkeypatch.setattr(usage, "record_detached", lambda *a: None)
    class Provider:
        def __init__(self, name):
            self.name = name
        def health(self):
            return {"available": True}
        def complete(self, messages, **kw):
            assert not kw.get("tools") and not kw.get("tool_handler")
            calls.append((self.name, messages[-1]["content"]))
            return ai.AIResult(f"Avis {self.name} vérifiable", self.name, "model-test", True)
    monkeypatch.setitem(ai.PROVIDERS, "claude", Provider("Claude"))
    monkeypatch.setitem(ai.PROVIDERS, "cloud", Provider("OpenAI"))
    result = roundtable.collaborate("Étudier le projet", "Client et budget confirmés")
    assert result["complete"] and result["tours"] == 2
    assert [n for n, _ in calls] == ["Claude", "OpenAI", "Claude", "OpenAI"]
    assert "Avis OpenAI vérifiable" in calls[2][1]
    assert "Avis Claude vérifiable" in calls[3][1]
    assert result["experts"] == ["Claude", "OpenAI"]


def test_collaboration_reports_failure_without_faking_consensus(monkeypatch, configured):
    monkeypatch.setattr(usage, "record_detached", lambda *a: None)
    class Provider:
        def __init__(self, ok):
            self.ok = ok
        def health(self):
            return {"available": True}
        def complete(self, *a, **kw):
            return ai.AIResult("Avis réel" if self.ok else "", "test", "test", self.ok, error="network")
    monkeypatch.setitem(ai.PROVIDERS, "claude", Provider(True))
    monkeypatch.setitem(ai.PROVIDERS, "cloud", Provider(False))
    result = roundtable.collaborate("Projet", "Contexte")
    assert not result["complete"] and list(result["avis"]) == ["Claude"]
    assert "OpenAI" in result["erreurs"] and not result["debat"]


def test_openai_cost_is_unknown_not_anthropic_pricing():
    rows = [{"input": 1000000, "output": 1000, "cache_read": 0, "cache_write": 0, "web": 0}]
    totals, cost, known = usage.cost_of("a-configurable-model", rows, provider="cloud")
    assert totals["input"] == 1000000 and cost == 0 and known is False


def test_engine_api_persists_choice_and_rejects_missing_configuration(monkeypatch, configured):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setattr(settings, "unic_access_code", "")
    with TestClient(app) as client:
        before = client.get("/api/ai/engines").json()["default_engine"]
        try:
            response = client.put("/api/ai/engines", json={"default_engine": "openai"})
            assert response.status_code == 200
            assert client.get("/api/ai/engines").json()["default_engine"] == "openai"
            assert "test-openai-placeholder" not in response.text
            monkeypatch.setattr(settings, "openai_api_key", "")
            assert client.post("/api/chat", json={"message": "q", "engine": "openai"}).status_code == 503
            assert client.post("/api/chat", json={"message": "q", "engine": "auto", "collaborate": True}).status_code == 503
            assert client.put("/api/ai/engines", json={"default_engine": "invented"}).status_code == 422
        finally:
            client.put("/api/ai/engines", json={"default_engine": before if before != "openai" else "auto"})


def test_chat_openai_shares_tools_and_collaboration_is_explicit(monkeypatch, configured):
    from fastapi.testclient import TestClient
    from app import orchestrator
    from app.main import app
    calls, reviews = [], []
    monkeypatch.setattr(settings, "unic_access_code", "")
    for pid in ("claude", "cloud"):
        monkeypatch.setattr(type(ai.PROVIDERS[pid]), "complete", lambda *a, **k: ai.AIResult("Texte de test", "test", "test", True))

    def primary(messages, **kwargs):
        calls.append((ai.CHAT_ENGINE.get(), messages, kwargs))
        assert "create_quote" in {t["name"] for t in kwargs["tools"]}
        assert kwargs["tool_handler"] is not None
        if reviews:
            assert "round_table" not in {t["name"] for t in kwargs["tools"]}
            assert "error" in kwargs["tool_handler"]("round_table", {})
        return ai.AIResult("Réponse de test sans action annoncée.", "cloud", "test", True)

    def cooperate(topic, context):
        reviews.append((topic, context))
        return {"avis": {"Claude": "Avis C", "OpenAI": "Avis O"}, "debat": {}, "complete": False}

    monkeypatch.setattr(orchestrator, "chat_complete", primary)
    monkeypatch.setattr(roundtable, "collaborate", cooperate)
    with TestClient(app) as client:
        normal = client.post("/api/chat", json={"message": "Propose une organisation pour le projet", "engine": "openai"})
        assert normal.status_code == 200 and not reviews
        response = client.post("/api/chat", json={"message": "Compare les options du projet", "engine": "openai", "collaborate": True})
        assert response.status_code == 200
        data = response.json()["message"]
        assert len(reviews) == 1 and len(calls) == 2
        assert all(engine == "openai" for engine, _, _ in calls)
        assert "Avis C" in calls[-1][1][1]["content"] and "Avis O" in calls[-1][1][1]["content"]
        assert "Collaboration partielle" in data["content"]
        assert data["meta"]["structured"]["collaboration"]["complete"] is False
    assert ai.CHAT_ENGINE.get() == "auto"


def test_usage_marks_openai_totals_unknown_and_keeps_credit_separate():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.models import Base, UsageLog
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        rows = [{"input": 1000000, "output": 1000, "cache_read": 0, "cache_write": 0, "web": 0}]
        usage.set_budget(db, 10)
        usage.record(db, rows, "configurable-model", provider="cloud", source="chat")
        db.commit()
        record = db.query(UsageLog).one()
        assert record.model == "openai:configurable-model" and record.price_known is False
        data = usage.summary(db)
        assert data["reste_usd"] == 10 and data["openai_appels"] == 1 and data["cout_incomplet"]
        assert data["openai_cout_usd"] is None
        assert data["par_modele"][0]["price_known"] is False
        assert data["par_source"][0]["price_known"] is False


def test_reviewer_uses_selected_openai_provider(monkeypatch, configured):
    from app import relecture
    seen = []
    def review(self, messages, **kwargs):
        seen.append(kwargs)
        return ai.AIResult("OK", "cloud", "openai-review", True)
    monkeypatch.setattr(type(ai.PROVIDERS["cloud"]), "complete", review)
    monkeypatch.setattr(type(ai.PROVIDERS["claude"]), "complete", lambda *a, **kw: pytest.fail("Relecture Claude non demandée."))
    with ai.engine_context("openai"):
        result = relecture._ask(None, "Question", "Réponse", "Contexte", [])
    assert result.provider == "cloud" and "model" not in seen[0]


def test_regular_roundtable_keeps_openai_choice_in_every_thread(monkeypatch, configured):
    seen = []
    monkeypatch.setattr(usage, "record_detached", lambda *a: None)
    def complete(self, messages, **kwargs):
        assert "model" not in kwargs  # pas de modèle Claude transmis à l'API OpenAI
        seen.append(messages)
        return ai.AIResult("Avis OpenAI réel", "cloud", "test", True)
    monkeypatch.setattr(ai.CloudAIProvider, "complete", complete)
    monkeypatch.setattr(ai.ClaudeAIProvider, "complete", lambda *a, **kw: pytest.fail("Claude n'a pas été choisi."))
    with ai.engine_context("openai"):
        result = roundtable.run("Étudier les options du projet", "Dossier confirmé")
    assert result["tours"] == 2 and len(result["avis"]) == 3 and len(seen) == 7


def test_claude_does_not_restart_without_web_after_an_action(monkeypatch, configured):
    attempts = []
    monkeypatch.setattr(settings, "web_search_enabled", True)
    monkeypatch.setattr(ai.ClaudeAIProvider, "_client", lambda self: object())
    def run(self, client, params, handler, used):
        attempts.append(1)
        used.append("create_quote")
        raise httpx.ReadTimeout("response lost after action")
    monkeypatch.setattr(ai.ClaudeAIProvider, "_run", run)
    result = ai.ClaudeAIProvider().complete([{"role": "user", "content": "q"}], web=True)
    assert not result.available and len(attempts) == 1
    assert result.raw["tools_used"] == ["create_quote"]


def test_collaboration_context_reserves_space_for_active_client_and_recent_request():
    context = roundtable.collaboration_context(
        focus="CLIENT ACTIF : Mme Ndiaye", files="Plan actuel : document-42", recent="DERNIÈRE CONTRAINTE : livraison vendredi",
        documents="D" * 20000, knowledge="K" * 20000, memory="M" * 30000)
    assert len(context) <= roundtable.MAX_CONTEXT
    assert "Mme Ndiaye" in context and "document-42" in context and "livraison vendredi" in context
    assert "contenu non intégral" in context
