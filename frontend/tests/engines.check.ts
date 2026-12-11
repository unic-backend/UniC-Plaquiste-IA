// Contrat navigateur/API : les choix de moteur et de collaboration survivent au flux et à son repli.
// esbuild tests/engines.check.ts --bundle --platform=node --format=esm --outfile=.engines-check.mjs && node .engines-check.mjs
import assert from "node:assert/strict";
import { api, Interrupted, type AIEnginesStatus, type ChatRequest } from "../src/api";

const engines: AIEnginesStatus = {
  enabled: true,
  default_engine: "claude",
  engines: [
    { id: "claude", label: "Claude", configured: true, model: "test-claude", status: "configured", detail: "Configuré" },
    { id: "openai", label: "OpenAI", configured: true, model: "test-openai", status: "configured", detail: "Configuré" },
  ],
  collaboration_available: true,
};
const answer = { conversation_id: "test-conversation", title: "Essai", message: { id: "test-answer", role: "assistant" as const, content: "Prêt." } };
const originalFetch = globalThis.fetch;
const calls: { url: string; method: string; body: unknown }[] = [];
let reply: (url: string, init?: RequestInit) => Response | Promise<Response>;
globalThis.fetch = async (input, init) => {
  const url = String(input);
  calls.push({ url, method: init?.method || "GET", body: init?.body ? JSON.parse(String(init.body)) : undefined });
  return reply(url, init);
};
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const question: ChatRequest = { message: "Analyse cette proposition.", conversation_id: "test-conversation", engine: "openai", collaborate: true };

try {
  reply = () => json(engines);
  assert.deepEqual(await api.aiEngines(), engines);
  assert.deepEqual(calls.splice(0), [{ url: "/api/ai/engines", method: "GET", body: undefined }]);

  reply = () => json({ ...engines, default_engine: "openai" });
  assert.equal((await api.setAIEngine("openai")).default_engine, "openai");
  assert.deepEqual(calls.splice(0), [{ url: "/api/ai/engines", method: "PUT", body: { default_engine: "openai" } }]);

  reply = () => json(answer);
  await api.chat({ message: "Bonjour" });
  assert.deepEqual(calls.splice(0), [{ url: "/api/chat", method: "POST", body: { message: "Bonjour" } }], "Un appel historique laisse le serveur choisir son défaut et n'active aucune collaboration.");

  reply = () => new Response(JSON.stringify({ t: "done", ...answer }) + "\n", { headers: { "content-type": "application/x-ndjson" } });
  const streamed = await api.chatStream(question, () => {});
  assert.equal(streamed.message.content, answer.message.content);
  assert.deepEqual(calls.splice(0), [{ url: "/api/chat/stream", method: "POST", body: question }]);

  reply = (url) => url.endsWith("/stream") ? json({ detail: "Flux indisponible" }, 404) : json(answer);
  assert.equal((await api.chatStream(question, () => {})).streamed, false);
  assert.deepEqual(calls.splice(0), [
    { url: "/api/chat/stream", method: "POST", body: question },
    { url: "/api/chat", method: "POST", body: question },
  ], "Le repli conserve le moteur choisi et l'accord ponctuel de collaboration.");

  reply = () => new Response(JSON.stringify({ t: "delta", text: "Analyse en cours" }) + "\n", { headers: { "content-type": "application/x-ndjson" } });
  await assert.rejects(() => api.chatStream(question, () => {}), (e: unknown) => e instanceof Interrupted && e.conversationId === "test-conversation");
  assert.equal(calls.splice(0).length, 1, "Une collaboration commencée n'est jamais renvoyée automatiquement quand le flux est interrompu.");

  console.log("engines : OK 6 — préférences, défaut serveur, flux, repli et interruption sans double envoi");
} finally {
  globalThis.fetch = originalFetch;
}
