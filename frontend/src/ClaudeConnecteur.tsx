import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import * as I from "./Icons";

/** Connecteur partagé : Claude et ChatGPT lisent l'appli et préparent des brouillons après autorisation du propriétaire. */
export function ClaudeConnecteur() {
  const [st, setSt] = useState<{ enabled: boolean; url: string; tools: number } | null>(null);
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => { api.claudeConnector().then(setSt).catch((e) => setMsg(e?.message || "Erreur")); }, []);
  useEffect(() => { load(); }, [load]);
  const toggle = async () => {
    if (!st) return;
    setBusy(true); setMsg("");
    try { setSt(await api.claudeConnectorSet(!st.enabled)); } catch (e: any) { setMsg(e?.message || "Erreur"); } finally { setBusy(false); }
  };
  const copy = async () => {
    if (!st) return;
    try { await navigator.clipboard.writeText(st.url); setMsg("Adresse copiée."); } catch { setMsg("Copie impossible : sélectionne l'adresse à la main."); }
  };
  return (
    <div className="page">
      <div className="page-inner">
        <h1>Claude &amp; ChatGPT</h1>
        <p className="lede">Connecte tes assistants à UniC IA pour consulter tes prix, devis, factures et clients, et préparer des brouillons depuis Claude ou ChatGPT.</p>
        {msg && <p className="hint" role="status">{msg}</p>}
        {!st && !msg && <p className="hint">Chargement du connecteur…</p>}
        {!st && msg && <button className="btn btn-line btn-small" onClick={load}>Réessayer</button>}
        {st && (
          <section className="card-box">
            <p className="hint ic">{st.enabled ? <><I.Check size={16} /> Connecteur actif · {st.tools} outils disponibles après connexion</> : "Connecteur coupé : l'accès des assistants externes est désactivé."}</p>
            <button className="btn btn-ghost btn-small" disabled={busy} onClick={toggle}>{st.enabled ? "Couper le connecteur" : "Activer le connecteur"}</button>
            {st.enabled && (
              <>
                <h3>Adresse du connecteur</h3>
                <p><code style={{ overflowWrap: "anywhere" }}>{st.url}</code> <button className="btn btn-ghost btn-small" onClick={copy}>Copier l'adresse</button></p>
                <h3>Depuis ChatGPT</h3>
                <ol className="at-steps">
                  <li>Ouvre <a href="https://chatgpt.com" target="_blank" rel="noreferrer">chatgpt.com</a> dans un navigateur, puis <b>Plugins</b> › <b>+</b> › <b>Add custom MCP server</b>.</li>
                  <li>Nom : <b>UniC IA</b>. Colle l'adresse ci-dessus et choisis l'authentification <b>OAuth</b>.</li>
                  <li>Crée le plugin, ajoute-le à ton compte, puis connecte-toi sur la page UniC avec ton e-mail et ton mot de passe. Autorise la connexion.</li>
                  <li>Dans la conversation ChatGPT, sélectionne le plugin <b>UniC IA</b> pour utiliser ses outils.</li>
                </ol>
                <p className="hint">Dans un espace Business, un administrateur ou propriétaire crée les plugins personnalisés. <a href="https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt" target="_blank" rel="noreferrer">Guide ChatGPT</a></p>
                <h3>Depuis Claude</h3>
                <ol className="at-steps">
                  <li>Ouvre <b>claude.ai</b> › Paramètres › Connecteurs › <b>Ajouter un connecteur personnalisé</b>.</li>
                  <li>Nom : <b>UniC IA</b>. Colle la même adresse du connecteur.</li>
                  <li>Touche « Se connecter », puis entre l'e-mail et le mot de passe de ton compte UniC.</li>
                </ol>
              </>
            )}
          </section>
        )}
        <section className="card-box">
          <h3>À savoir</h3>
          <ul className="hint">
            <li>Chaque assistant lit et prépare des brouillons (devis, factures, bons de livraison). Envoyer, publier, payer ou supprimer reste réservé à tes clics dans l'appli.</li>
            <li>Chaque connexion apparaît dans tes appareils connectés : tu peux la révoquer comme celle d'un téléphone.</li>
            <li>Couper le connecteur ici bloque immédiatement Claude et ChatGPT.</li>
            <li>Le choix du moteur qui répond dans UniC IA se règle séparément dans Paramètres › Moteurs IA. Les appels API ont leur propre facturation.</li>
          </ul>
        </section>
      </div>
    </div>
  );
}

