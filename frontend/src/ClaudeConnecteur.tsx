import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import * as I from "./Icons";

/** Connecteur Claude : Claude (claude.ai, téléphone, ordinateur, Claude Code) lit l'appli et prépare des brouillons. */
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
        <h1>Claude</h1>
        <p className="lede">Branche Claude sur UniC IA : dans claude.ai, sur ton téléphone ou ton ordinateur, Claude lit tes prix, devis, factures et clients, et prépare des brouillons.</p>
        {msg && <p className="hint" role="status">{msg}</p>}
        {st && (
          <section className="card-box">
            <p className="hint ic">{st.enabled ? <><I.Check size={16} /> Connecteur actif · {st.tools} outils ouverts à Claude</> : "Connecteur coupé : Claude ne peut plus rien lire."}</p>
            <button className="btn btn-ghost btn-small" disabled={busy} onClick={toggle}>{st.enabled ? "Couper le connecteur" : "Activer le connecteur"}</button>
            {st.enabled && (
              <>
                <h3>Brancher Claude (une seule fois)</h3>
                <ol className="at-steps">
                  <li>Ouvre <b>claude.ai</b> › Paramètres › Connecteurs › <b>Ajouter un connecteur personnalisé</b>.</li>
                  <li>Nom : <b>UniC IA</b>. Adresse : <code>{st.url}</code> <button className="btn btn-ghost btn-small" onClick={copy}>Copier</button></li>
                  <li>Touche « Se connecter », puis entre l'e-mail et le mot de passe de ton compte UniC.</li>
                </ol>
              </>
            )}
          </section>
        )}
        <section className="card-box">
          <h3>À savoir</h3>
          <ul className="hint">
            <li>Claude lit et prépare des brouillons (devis, factures, bons de livraison). Il n'envoie, ne publie, ne paie et ne supprime rien : ces gestes restent tes clics dans l'appli.</li>
            <li>Claude apparaît dans tes appareils connectés : tu peux le déconnecter comme un téléphone.</li>
            <li>Couper le connecteur ici bloque Claude tout de suite.</li>
          </ul>
        </section>
      </div>
    </div>
  );
}
