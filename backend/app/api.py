from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import exists, or_
from sqlalchemy.orm import Session, joinedload, object_session, selectinload

from app import learned
from app.capabilities import _connectors, health_dashboard, registry_snapshot, release_memory
from app.config import settings
from app.database import SLOW_QUERIES, get_db
from app.documents import UploadRejected, process_file, save_upload, search_pages
from app.models import (
    AppSetting,
    LearnedAnswer,
    Artifact,
    AuditLog,
    CompanySettings,
    ConstructionSite,
    Conversation,
    Customer,
    DeliveryNote,
    EmailDraft,
    Invoice,
    KnowledgeArticle,
    Material,
    MaterialPrice,
    Message,
    Project,
    PurchaseOrder,
    Quotation,
    Service,
    StoredFile,
    Supplier,
    Task,
    User,
    utcnow,
)
from app import pricecheck
from app.cover import ensure_cover_letter, make_cover_letter
from app import ai as ai_mod
from app.orchestrator import AssistantReply, handle_turn
from app.security import get_current_user, require_roles
from app.services import (
    calc_fixings,
    read_upload,
    NUMBER_RE,
    _taken_numbers,
    client_name_of,
    apply_payment,
    approve_entity,
    balance_message,
    build_balance_pdf,
    reliquat_data,
    audit,
    company_dict,
    generate_invoice_pdf,
    generate_po_pdf,
    generate_quote_pdf,
    invoice_from_quote,
    client_initials,
    document_number,
    next_number,
)
from app.models import QuotationItem

router = APIRouter()

# Texte obligatoire : espaces retirés aux deux bouts, jamais vide, longueur bornée.
# Sans cela, une fiche client, un matériau ou un projet pouvait être enregistré SANS NOM
# (l'interface affiche alors une ligne vide, et le numéro du devis finit par « XXX »).
RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


# ---------- auth ----------

class UserOut(BaseModel):
    id: str
    email: str
    name: str
    role: str


class LoginIn(BaseModel):
    email: str = Field(max_length=255)
    password: str = Field(max_length=200)
    device: str = Field(default="", max_length=120)


class AccountIn(BaseModel):
    email: str = Field(max_length=255)
    password: str = Field(max_length=200)
    current_password: str = Field(default="", max_length=200)


_login_fails: dict[str, list[float]] = {}
_LOGIN_GLOBAL_MAX = 150   # frein de dernier recours (attaque répartie), toutes sources confondues, sur 15 minutes ; la limite par source (8) fait le vrai travail


@router.get("/auth/status")
def auth_status(db: Session = Depends(get_db)):
    from app import auth
    return {"account": auth.account_ready(db), "code_required": bool(settings.unic_access_code)}


@router.post("/auth/login")
def auth_login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    import time as _time
    from app import auth
    from app.ratelimit import client_ip
    ip = client_ip(request)   # source fiable (fin de X-Forwarded-For) : un attaquant seul ne peut ni contourner sa limite ni épuiser celle des autres
    recent = [t for t in _login_fails.get(ip, []) if _time.time() - t < 900]
    # Plafond global élevé : ne bloque que si l'attaque est répartie sur de nombreuses sources ; le code d'accès reste utilisable.
    total = sum(1 for ts in _login_fails.values() for t in ts if _time.time() - t < 900)
    if len(recent) >= 8 or total >= _LOGIN_GLOBAL_MAX:
        raise HTTPException(429, "Trop d'essais. Réessaie dans 15 minutes.")
    try:
        token = auth.login(db, body.email, body.password, body.device)
    except auth.AuthError as exc:
        _login_fails[ip] = recent + [_time.time()]
        if len(recent) + 1 == 8:   # une seule trace par source bloquée (pas une ligne par essai : la base ne grossit pas sous attaque)
            audit(db, None, "login_blocked", "ip", ip[:64], "8 mots de passe faux en 15 minutes : source bloquée 15 minutes.")
            db.commit()
        if len(_login_fails) > 5000:   # mémoire bornée
            _login_fails.clear()
        raise HTTPException(401, str(exc))
    _login_fails.pop(ip, None)
    audit(db, None, "login", "appareil", (body.device or "Appareil")[:64], f"IP {ip}")   # trace de chaque connexion (briefing, Journal)
    db.commit()
    return {"token": token}


@router.post("/auth/logout")
def auth_logout(request: Request, db: Session = Depends(get_db)):
    from app import auth
    auth.logout(db, request.headers.get("x-access-code", ""))
    db.commit()
    return {"ok": True}


@router.put("/auth/account")
def auth_account(body: AccountIn, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Choisir / changer son e-mail et son mot de passe. Avec le code d'accès (mot de passe oublié), l'ancien n'est pas demandé."""
    import secrets as _secrets
    from app import auth
    given = request.headers.get("x-access-code", "")
    code = settings.unic_access_code
    by_code = bool(code) and _secrets.compare_digest(given.encode(), code.encode())
    if not code:
        by_code = not given.startswith("uat_")
    try:
        auth.set_account(db, body.email, body.password, body.current_password, by_access_code=by_code)
        token = auth.login(db, body.email, body.password, "Cet appareil")
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    audit(db, user.id, "account_change", "compte", "", "par le code d'accès" if by_code else "par le mot de passe actuel")
    db.commit()
    return {"ok": True, "token": token}


@router.get("/auth/devices")
def auth_devices(request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import auth
    return {"devices": auth.devices(db, request.headers.get("x-access-code", "")), "account": auth.account_ready(db),
            "email": user.email if auth.account_ready(db) else ""}


@router.post("/auth/logout-others")
def auth_logout_others(request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Bouton « Déconnecter les autres appareils » (Réglages › Mon compte) : seul cet appareil reste connecté."""
    from app import auth
    ended = auth.logout_others(db, request.headers.get("x-access-code", ""))
    audit(db, user.id, "logout_others", "appareils", str(ended))
    db.commit()
    return {"ok": True, "deconnectes": ended}


@router.get("/auth/me")
def me(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app import auth
    try:
        auth.touch(db, request.headers.get("x-access-code", ""))
        db.commit()
    except Exception:
        db.rollback()
    return UserOut(id=user.id, email=user.email, name=user.name, role=user.role)


# ---------- conversations / chat ----------

class ChatIn(BaseModel):
    message: str = ""
    conversation_id: str | None = None
    file_ids: list[str] = Field(default_factory=list)
    project_id: str | None = None
    deep: bool = False  # raisonnement profond (Claude) à la demande
    voice: bool = False  # mode vocal UniC : réponses parlées, courtes, sans Markdown
    locked: bool = False  # téléphone verrouillé (Hey UniC) : aucune donnée de l'entreprise, aucun outil
    tracking_key: str | None = None  # conversation intégrée à la fiche d'un client du suivi (ou « _all »)
    code: bool = False  # travail de UniC Code : conversation à part (hors de la liste du chat), tous les outils + les développeurs, mode profond
    engine: Literal["auto", "claude", "openai"] | None = None  # absence = choix enregistré, auto = chaîne historique
    collaborate: bool = False  # revue croisée payante, uniquement pour cette demande explicite


def _default_engine(db: Session) -> str:
    row = db.get(AppSetting, "chat_engine")
    return row.value if row and row.value in ai_mod.ENGINE_IDS else "auto"


@router.get("/ai/engines")
def ai_engines(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return ai_mod.engines_status(_default_engine(db))


class ChatEngineIn(BaseModel):
    default_engine: Literal["auto", "claude", "openai"]


@router.put("/ai/engines")
def ai_engine_set(body: ChatEngineIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    info = ai_mod.engines_status(body.default_engine)
    if body.default_engine != "auto" and not next(e["configured"] for e in info["engines"] if e["id"] == body.default_engine):
        raise HTTPException(422, "Configure d'abord la clé API de ce moteur sur le serveur.")
    row = db.get(AppSetting, "chat_engine")
    if row is None:
        db.add(AppSetting(key="chat_engine", value=body.default_engine))
    else:
        row.value = body.default_engine
    audit(db, user.id, "update", "ai_engine", body.default_engine)
    db.commit()
    return info


def _chat_engine(db: Session, body: ChatIn) -> str:
    selected = body.engine or _default_engine(db)
    info = ai_mod.engines_status(selected)
    if body.collaborate and body.locked:
        raise HTTPException(422, "Déverrouille UniC avant de lancer une collaboration sur tes dossiers.")
    if body.collaborate and not info["collaboration_available"]:
        raise HTTPException(503, "La collaboration exige les clés API Claude et OpenAI, et l'IA activée.")
    if selected != "auto":
        ready = next(e["configured"] for e in info["engines"] if e["id"] == selected)
        if not info["enabled"] or not ready:
            raise HTTPException(503, "Le moteur choisi est désactivé ou sa clé API n'est pas configurée.")
    return selected


class TranslateIn(BaseModel):
    text: str = Field(default="", max_length=1200)
    source: str = Field(default="fr", max_length=5)
    target: str = Field(default="en", max_length=5)
    context: list[dict] = Field(default_factory=list, max_length=12)


class IntentIn(BaseModel):
    text: str = Field(default="", max_length=800)
    hint: bool = False   # le téléphone a déjà repéré (même mal prononcé) un mot d'appel ou de message


@router.post("/unic/intent")
def unic_intent(body: IntentIn, user: User = Depends(get_current_user)):
    """UniC vocal : ce que le patron a dit est-il « appelle X » ou « envoie un SMS à X » ? Le serveur n'exécute rien."""
    from app import phone_intent
    return phone_intent.parse(body.text, body.hint)


@router.post("/unic/translate")
def unic_translate(body: TranslateIn, user: User = Depends(get_current_user)):
    """Interprète : traduit une phrase. Aucun outil, aucune donnée de l'entreprise, rien d'enregistré."""
    from app import translate as tr
    try:
        return {"text": tr.translate(body.text, body.source, body.target, body.context)}
    except tr.TranslateError as exc:
        raise HTTPException(503 if "IA" in str(exc) or "pour le moment" in str(exc) else 400, str(exc))


@router.get("/unic/languages")
def unic_languages(user: User = Depends(get_current_user)):
    from app import translate as tr
    return tr.LANGUAGES


@router.post("/unic/polish")
def unic_polish(body: IntentIn, user: User = Depends(get_current_user)):
    """SMS dicté : orthographe et grammaire corrigées, sens inchangé (le patron l'entend avant d'envoyer)."""
    from app import phone_intent
    return {"message": phone_intent.polish(body.text)}


@router.get("/conversations")
def list_conversations(
    q: str = "",
    archived: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = db.query(Conversation).filter(Conversation.user_id == user.id, or_(Conversation.kind.is_(None), Conversation.kind.notin_(("suivi", "code"))))
    query = query.filter(Conversation.archived.is_(True)) if archived else query.filter(or_(Conversation.archived.is_(None), Conversation.archived.is_(False)))
    if q:   # le titre OU ce qui a été écrit dedans : on retrouve « la conversation où on a parlé du plafond de Mme Fall »
        query = query.filter(or_(Conversation.title.ilike(f"%{q}%"),
                                 exists().where(Message.conversation_id == Conversation.id, Message.content.ilike(f"%{q}%"))))
    rows = query.order_by(Conversation.pinned.desc(), Conversation.updated_at.desc()).limit(80).all()
    return [
        {"id": c.id, "title": c.title, "pinned": bool(c.pinned), "archived": bool(c.archived),
         "updated_at": c.updated_at.isoformat() if c.updated_at else None}
        for c in rows
    ]


class ConversationPatch(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    pinned: bool | None = None
    archived: bool | None = None


@router.patch("/conversations/{cid}")
def patch_conversation(cid: str, body: ConversationPatch, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Épingler / renommer : l'ordre par date de dernière activité n'est pas touché."""
    c = db.get(Conversation, cid)
    if c is None or c.user_id != user.id:
        raise HTTPException(404, "Conversation introuvable")
    if body.title is not None:
        title = " ".join(body.title.split())
        if not title:
            raise HTTPException(422, "Le nom ne peut pas être vide")
        c.title = title
    if body.pinned is not None:
        c.pinned = body.pinned
    if body.archived is not None:
        c.archived = body.archived
        if body.archived:
            c.pinned = False   # une conversation rangée n'est plus épinglée
    db.commit()
    return {"id": c.id, "title": c.title, "pinned": bool(c.pinned), "archived": bool(c.archived)}


@router.post("/conversations")
def new_conversation(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    c = Conversation(user_id=user.id, title="Nouvelle conversation")
    db.add(c)
    db.commit()
    return {"id": c.id, "title": c.title}


@router.get("/conversations/{cid}")
def get_conversation(cid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    c = db.get(Conversation, cid)
    if c is None or c.user_id != user.id:
        raise HTTPException(404, "Conversation introuvable")
    msgs = (
        db.query(Message)
        .filter(Message.conversation_id == c.id)
        .order_by(Message.created_at.asc())
        .all()
    )
    ok_ids = learned.validated_ids(db, [m.id for m in msgs if m.role == "assistant"])
    return {
        "id": c.id,
        "title": c.title,
        "project_id": c.project_id,
        "working": c.id in RUNNING,   # UniC travaille encore sur la dernière demande
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "validated": m.id in ok_ids,
                "meta": json.loads(m.meta_json or "{}"),
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    }


@router.post("/messages/{mid}/validate")
def validate_message(mid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """👍 : la réponse devient du savoir validé, réutilisable quand Claude est indisponible."""
    try:
        learned.validate(db, mid)
    except learned.LearnError as exc:
        raise HTTPException(400, str(exc))
    db.commit()
    return {"validated": True, "total": db.query(LearnedAnswer).count()}


@router.delete("/messages/{mid}/validate")
def unvalidate_message(mid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    learned.forget(db, mid)
    db.commit()
    return {"validated": False, "total": db.query(LearnedAnswer).count()}


@router.delete("/conversations/{cid}")
def delete_conversation(cid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    c = db.get(Conversation, cid)
    if c is None or c.user_id != user.id:
        raise HTTPException(404, "Conversation introuvable")
    db.delete(c)
    db.commit()
    return {"ok": True}


# Conversations dont la réponse est en cours : le travail continue sur le serveur même si l'appli est quittée.
RUNNING: set[str] = set()
CANCELLED: set[str] = set()   # conversations dont le patron a demandé l'arrêt : le flux s'interrompt à la prochaine étape


def _tracking_conv(db: Session, user: User, key: str) -> Conversation:
    """Conversation propre à la fiche d'un client : une seule, retrouvée à chaque ouverture, hors de la liste des conversations."""
    from app import tracking
    title = f"Suivi · {key}"
    conv = db.query(Conversation).filter(Conversation.user_id == user.id, Conversation.kind == "suivi", Conversation.title == title).first()
    if conv is None:
        group = tracking._group(db).get(key)
        if key != "_all" and group is None:
            raise HTTPException(404, "Client introuvable dans le suivi")
        name = group["client"] if group else ""
        conv = Conversation(user_id=user.id, title=title, kind="suivi", state_json=json.dumps({"focus": {"key": key, "client": name}}, ensure_ascii=False))
        db.add(conv)
        db.flush()
    return conv


def _chat_turn(db: Session, user: User, body: ChatIn, on_start=None, steps: list[str] | None = None) -> dict:
    engine = _chat_engine(db, body)
    if body.tracking_key:
        conv = _tracking_conv(db, user, body.tracking_key)
    elif body.conversation_id:
        conv = db.get(Conversation, body.conversation_id)
        if conv is None or conv.user_id != user.id:
            raise HTTPException(404, "Conversation introuvable")
        if body.code and conv.kind != "code":
            raise HTTPException(404, "Travail introuvable")
    else:
        conv = Conversation(user_id=user.id, title="Nouvelle conversation", project_id=body.project_id, kind="code" if body.code else None)
        db.add(conv)
        db.flush()
    code = bool(body.code or conv.kind == "code")
    text = (body.message or "").strip()
    if not text and not body.file_ids:
        raise HTTPException(400, "Message vide")
    names = [{"id": f.id, "filename": f.filename, "mime": f.mime_type} for f in (db.get(StoredFile, i) for i in body.file_ids) if f is not None]
    user_msg = Message(conversation_id=conv.id, role="user", content=text or "[fichier]",
                       meta_json=json.dumps({"files": names}, ensure_ascii=False) if names else "{}")
    db.add(user_msg)
    db.flush()
    if conv.title == "Nouvelle conversation" and text:
        conv.title = text[:80]
    db.commit()   # la demande est enregistrée tout de suite : retrouvable même si l'appli est fermée pendant le travail
    if on_start:
        on_start(conv.id)
    CANCELLED.discard(conv.id)
    RUNNING.add(conv.id)
    try:
        with ai_mod.engine_context(engine):
            reply = handle_turn(db, conv, user, text or "Analyse le fichier.", body.file_ids, body.deep, body.voice, body.locked,
                                code=code, collaborate=body.collaborate)
    except HTTPException:
        raise
    except ai_mod.Cancelled:   # « Arrêter » : ce qui était déjà fait reste, le reste s'arrête là
        db.rollback()
        reply = AssistantReply(content="⏹ Arrêté à ta demande.")
    except Exception:
        db.rollback()   # la demande reste ; une réponse claire remplace le silence
        db.add(Message(conversation_id=conv.id, role="assistant",
                       content="Je n'ai pas pu terminer cette tâche (erreur interne). Redemande-la et je la reprends.", meta_json="{}"))
        db.commit()
        raise
    finally:
        RUNNING.discard(conv.id)
        CANCELLED.discard(conv.id)
        release_memory()
    meta = {
        "structured": reply.structured,
        "artifacts": reply.artifacts,
        "capabilities": reply.capabilities,
        "engine": engine,
        "collaboration": body.collaborate,
    }
    if code and steps:
        meta["steps"] = list(dict.fromkeys(steps))[:40]   # ce que l'IA a fait, dans l'ordre (afficher son travail)
    asst = Message(
        conversation_id=conv.id, role="assistant", content=reply.content,
        meta_json=json.dumps(meta, ensure_ascii=False),
    )
    db.add(asst)
    conv.updated_at = utcnow()
    db.commit()
    return {
        "conversation_id": conv.id,
        "title": conv.title,
        "message": {
            "id": asst.id,
            "role": "assistant",
            "content": reply.content,
            "meta": meta,
        },
    }


@router.post("/chat")
def chat(body: ChatIn, background: BackgroundTasks, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import memory as mem

    pending: list[str] = []
    tok = mem.AFTER_REPLY.set(pending)
    try:
        out = _chat_turn(db, user, body)
    finally:
        mem.AFTER_REPLY.reset(tok)
    for t in pending:
        background.add_task(mem.extract_in_background, t)   # après l'envoi de la réponse
    return out


class ReceiptPatch(BaseModel):
    amount: float | None = None
    kind: str | None = None
    method: str | None = None
    note: str | None = None
    received_on: str | None = None   # AAAA-MM-JJ


class StopIn(BaseModel):
    conversation_id: str


@router.post("/chat/stop")
def chat_stop(body: StopIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Bouton « Arrêter » : demande l'arrêt du travail en cours sur cette conversation."""
    c = db.get(Conversation, body.conversation_id)
    if c is None or c.user_id != user.id:
        raise HTTPException(404, "Conversation introuvable")
    running = c.id in RUNNING
    if running:
        CANCELLED.add(c.id)
    return {"ok": True, "running": running}


@router.post("/chat/stream")
def chat_stream(body: ChatIn, user: User = Depends(get_current_user)):
    """Même réponse que /chat, mais en flux (une ligne JSON par événement) : statut, texte au fil de l'eau, puis « done »."""
    import logging
    import queue
    import threading

    from fastapi.responses import StreamingResponse

    from app import ai
    from app.database import SessionLocal

    from app import memory as mem

    q: queue.Queue = queue.Queue()
    uid = user.id
    pending: list[str] = []

    holder: dict = {"cid": body.conversation_id}

    steps: list[str] = []

    def sink(ev):
        if holder["cid"] and holder["cid"] in CANCELLED:
            raise ai.Cancelled()   # arrêt demandé : coupe le flux avant la prochaine étape (texte, outil)
        if ev.get("t") == "status" and ev.get("text") and ev["text"] != "Je réfléchis…":
            steps.append(str(ev["text"]))
        q.put(ev)

    def on_start(cid):
        holder["cid"] = cid
        q.put({"t": "conv", "conversation_id": cid})

    def worker():
        db = SessionLocal()
        tok = ai.STREAM_SINK.set(sink)
        mtok = mem.AFTER_REPLY.set(pending)
        try:
            q.put({"t": "status", "text": "Je réfléchis…"})
            q.put({"t": "done", **_chat_turn(db, db.get(User, uid), body, on_start=on_start, steps=steps)})
            q.put(None)   # flux fermé : l'écran n'attend plus
            for t in pending:
                mem.extract_in_background(t)   # la mémoire se met à jour ensuite
        except HTTPException as exc:
            q.put({"t": "error", "message": str(exc.detail)})
        except Exception:
            logging.getLogger("unic.chat").exception("chat stream")
            q.put({"t": "error", "message": "Erreur interne. Réessaie dans un instant."})
        finally:
            ai.STREAM_SINK.reset(tok)
            mem.AFTER_REPLY.reset(mtok)
            db.close()
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()

    def gen():
        while True:
            try:
                ev = q.get(timeout=10)
            except queue.Empty:
                yield "\n"  # signal de vie : garde la connexion ouverte pendant les longues recherches
                continue
            if ev is None:
                return
            yield json.dumps(ev, ensure_ascii=False, default=str) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- files ----------

@router.post("/files")
async def upload_file(
    file: UploadFile = File(...),
    project_id: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    data = await read_upload(file, settings.max_upload_mb)

    def work(data: bytes):   # lecture du PDF, OCR (jusqu'à une minute) : hors de la boucle, l'appli reste fluide pendant ce temps
        try:
            rec = save_upload(data, file.filename or "fichier", file.content_type or "", user.id, project_id, db)
        except UploadRejected as exc:
            raise HTTPException(415, str(exc))
        info = process_file(rec, db)
        audit(db, user.id, "upload", "file", rec.id, rec.filename)
        db.commit()
        return rec, info
    rec, info = await run_in_threadpool(work, data)
    del data
    release_memory()
    return {
        "id": rec.id,
        "filename": rec.filename,
        "mime_type": rec.mime_type,
        "size": rec.size,
        "processing": info,
    }


@router.get("/files")
def list_files(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.query(StoredFile).order_by(StoredFile.created_at.desc()).limit(100).all()
    return [
        {
            "id": f.id, "filename": f.filename, "mime_type": f.mime_type, "size": f.size,
            "page_count": f.page_count, "processing_status": f.processing_status,
            "created_at": f.created_at.isoformat() if f.created_at else None,
        }
        for f in rows
    ]


# ---------- bibliothèque de savoir (library.py) ----------

class LibraryUrlIn(BaseModel):
    url: str = Field(..., min_length=8, max_length=2000)


class LibraryActiveIn(BaseModel):
    on: bool


def _lib(fn):
    from app import library
    try:
        return fn()
    except library.LibraryError as exc:
        raise HTTPException(400, str(exc))


@router.get("/library")
def library_list(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import library
    return {"sources": library.entries(db)}


@router.post("/library/files")
async def library_add_file(file: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Le patron ajoute sa source (PDF, livre, Word, Excel, texte) : lue hors de la boucle (un gros livre prend du temps)."""
    from app import library
    data = await read_upload(file, settings.max_upload_mb)

    def work(data: bytes):
        try:
            out = library.add_file(db, data, file.filename or "source", file.content_type or "", user.id)
        except UploadRejected as exc:
            raise HTTPException(415, str(exc))
        audit(db, user.id, "library_add", "file", out["id"], out["nom"])
        db.commit()
        return out
    out = await run_in_threadpool(work, data)
    del data
    release_memory()
    return out


@router.post("/library/url")
def library_add_url(body: LibraryUrlIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import library
    out = _lib(lambda: library.learn_page(db, body.url, user.id))
    audit(db, user.id, "library_url", "file", out["file_id"], body.url[:200])
    db.commit()
    return out


@router.post("/library/{fid}/active")
def library_set_active(fid: str, body: LibraryActiveIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Retirer une source (elle reste sur le disque, plus consultée) ou la remettre."""
    from app import library
    out = _lib(lambda: library.set_active(db, fid, body.on))
    audit(db, user.id, "library_on" if body.on else "library_off", "file", fid)
    db.commit()
    return out


# ---------- analyste d'entreprise (analyste.py) ----------

class AnalyseIn(BaseModel):
    periode: str = Field(default="ce_mois", max_length=20)
    du: str = Field(default="", max_length=10)
    au: str = Field(default="", max_length=10)


@router.get("/analyse")
def analyse_get(periode: str = "ce_mois", du: str = "", au: str = "", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Les vrais chiffres de la période (encaissé, signé, dépenses, clients, chantiers), comparés à la période d'avant."""
    from app import analyste
    try:
        return analyste.report(db, periode, du[:10], au[:10])
    except analyste.AnalyseError as exc:
        raise HTTPException(400, str(exc))


@router.post("/analyse/pdf")
def analyse_pdf(body: AnalyseIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Le même bilan en PDF, avec le graphique mois par mois."""
    from app import analyste
    try:
        art = analyste.to_pdf(db, analyste.report(db, body.periode, body.du, body.au), user.id)
    except analyste.AnalyseError as exc:
        raise HTTPException(400, str(exc))
    audit(db, user.id, "analyse_pdf", "artifact", art.id, body.periode)
    db.commit()
    return {"id": art.id, "filename": art.filename, "download_url": f"/api/artifacts/{art.id}/download"}


# ---------- trésorerie prévisionnelle (tresorerie.py) ----------

class SoldeIn(BaseModel):
    montant: float = Field(ge=-1e12, le=1e12)


class ChargeIn(BaseModel):
    libelle: str = Field(max_length=80)
    montant: float = Field(ge=0, le=1e12)
    jour: int = Field(ge=1, le=31)


class TresoOptionsIn(BaseModel):
    charges: list[ChargeIn] | None = Field(default=None, max_length=30)
    seuil: float | None = Field(default=None, ge=-1e12, le=1e12)


def _treso(fn):
    from app import tresorerie
    try:
        return fn()
    except tresorerie.TresorerieError as exc:
        raise HTTPException(400, str(exc))


@router.get("/tresorerie")
def treso_get(jours: int = 90, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Solde du jour et prévision semaine par semaine (prudent / probable), sans IA."""
    from app import tresorerie
    return tresorerie.forecast(db, jours)


@router.post("/tresorerie/solde")
def treso_balance(body: SoldeIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Le patron donne son solde du moment (caisse + banque + Wave) : point de départ de la prévision."""
    from app import tresorerie
    _treso(lambda: tresorerie.set_balance(db, body.montant))
    audit(db, user.id, "treso_balance", "setting", "tresorerie", f"{body.montant:.0f}")
    db.commit()
    return tresorerie.forecast(db)


@router.post("/tresorerie/reglages")
def treso_options(body: TresoOptionsIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Charges fixes du mois et seuil d'alerte."""
    from app import tresorerie
    charges = [c.model_dump() for c in body.charges] if body.charges is not None else None
    _treso(lambda: tresorerie.set_options(db, charges=charges, seuil=body.seuil))
    audit(db, user.id, "treso_options", "setting", "tresorerie", f"{len(charges or [])} charge(s)")
    db.commit()
    return tresorerie.forecast(db)


class VeilleIn(BaseModel):
    on: bool
    topics: list[str] = Field(default_factory=list, max_length=20)
    hour: int = Field(default=7, ge=0, le=23)


def _veille_view(db: Session) -> dict:
    from app import veille
    cfg = veille.config(db)
    return {**cfg, "running": "run" in veille.RUNNING, "max_topics": veille.MAX_TOPICS}


@router.get("/veille")
def veille_get(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _veille_view(db)


@router.post("/veille")
def veille_set(body: VeilleIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Le patron active ou coupe la veille du matin, choisit ses sujets et l'heure."""
    from app import veille
    try:
        cfg = veille.configure(db, on=body.on, topics=body.topics, hour=body.hour)
    except veille.VeilleError as exc:
        raise HTTPException(400, str(exc))
    audit(db, user.id, "veille_on" if cfg["on"] else "veille_off", "setting", "veille", ", ".join(cfg["topics"])[:300])
    db.commit()
    return _veille_view(db)


@router.post("/veille/run")
def veille_run(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """« Lancer maintenant » (clic du patron) : la veille tourne en fond, le résultat arrive dans la Bibliothèque."""
    from app import veille
    if not veille.config(db)["topics"]:
        raise HTTPException(400, "Ajoute au moins un sujet à surveiller.")
    why = veille.unavailable()
    if why:
        raise HTTPException(400, why)
    try:
        veille.start_background(user.id, manual=True)
    except veille.VeilleError as exc:
        raise HTTPException(409, str(exc))
    audit(db, user.id, "veille_run", "setting", "veille")
    db.commit()
    return {"started": True}


@router.get("/files/{fid}/search")
def file_search(fid: str, q: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rec = db.get(StoredFile, fid)
    if rec is None:
        raise HTTPException(404, "Fichier introuvable")
    return {"hits": search_pages(db, fid, q)}


@router.get("/artifacts/{aid}/download")
def download_artifact(aid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    a = db.get(Artifact, aid)
    if a is None:
        raise HTTPException(404, "Document introuvable")
    path = Path(a.path)
    if not path.exists():
        raise HTTPException(404, "Fichier absent du stockage")
    return FileResponse(path, media_type=a.mime_type, filename=a.filename)


@router.get("/artifacts/{aid}/preview")
def preview_artifact(aid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Aperçu du PDF avant téléchargement : une image par page (6 pages au plus)."""
    import base64
    import io

    a = db.get(Artifact, aid)
    if a is None or not Path(a.path).exists():
        raise HTTPException(404, "Document introuvable")
    if a.mime_type != "application/pdf":
        raise HTTPException(415, "Aperçu disponible pour les PDF seulement")
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(a.path))
        images = []
        for i in range(min(len(pdf), 6)):
            buf = io.BytesIO()
            pdf[i].render(scale=1.6).to_pil().convert("RGB").save(buf, format="JPEG", quality=82)
            images.append("data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode())
        return {"pages": len(pdf), "images": images, "filename": a.filename, "version": a.version}
    except Exception as exc:   # aperçu impossible : le téléchargement reste disponible
        raise HTTPException(503, f"Aperçu indisponible ({type(exc).__name__}). Utilisez Télécharger.")


@router.get("/files/{fid}/thumb")
def file_thumb(fid: str, size: int = 600, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Aperçu JPEG d'une photo ou de la 1re page d'un PDF (plan) : affiché en carte dans la conversation. Mis en cache."""
    import base64
    from app import pdfjob

    f = db.get(StoredFile, fid)
    if f is None or not Path(f.path).exists():
        raise HTTPException(404, "Fichier introuvable")
    size = 1600 if size > 600 else 600
    src = Path(f.path)
    thumb = src.with_name(f"{src.stem}.thumb{size}.jpg")
    if not thumb.exists():
        ext = src.suffix.lower()
        try:
            if ext == ".pdf":
                data = pdfjob.run("images", timeout=60, path=str(src), pages=[0], max_side=size, quality=80)["images"]
                if not data:
                    raise ValueError("vide")
                thumb.write_bytes(base64.b64decode(data[0]))
            elif ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
                from PIL import Image
                with Image.open(src) as img:
                    im = img.convert("RGB")
                    im.thumbnail((size, size))
                    im.save(thumb, "JPEG", quality=80)
            else:
                raise HTTPException(415, "Pas d'aperçu pour ce type de fichier")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(422, "Aperçu impossible")
        finally:
            release_memory()
    return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/files/{fid}/download")
def download_file(fid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    f = db.get(StoredFile, fid)
    if f is None:
        raise HTTPException(404, "Fichier introuvable")
    path = Path(f.path)
    if not path.exists():
        raise HTTPException(404, "Fichier absent du stockage")
    return FileResponse(path, media_type=f.mime_type, filename=f.filename)


# ---------- CRUD helpers ----------

def _paginate(q, limit: int = 100):
    return q.limit(min(limit, 200)).all()


class CustomerIn(BaseModel):
    name: RequiredText
    contact_name: OptionalText = ""
    email: OptionalText = ""
    phone: OptionalText = ""
    address: OptionalText = ""
    city: OptionalText = ""
    notes: str = ""

    @field_validator("name", "contact_name")
    @classmethod
    def _nom_propre(cls, v: str) -> str:   # « moussa ba » → « Moussa Ba »
        from app.services import nom_propre
        return nom_propre(v)


class Page:
    """Pagination commune : ?limit=&offset= (défaut 500, max 1000). Le total est dans l'en-tête X-Total-Count."""

    def __init__(self, limit: int = Query(500, ge=1, le=1000), offset: int = Query(0, ge=0)):
        self.limit, self.offset = limit, offset

    def apply(self, query, response: Response):
        response.headers["X-Total-Count"] = str(query.count())
        return query.offset(self.offset).limit(self.limit).all()


@router.get("/customers")
def customers(response: Response, page: Page = Depends(), q: str = "", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    query = db.query(Customer)
    if q:
        query = query.filter(or_(Customer.name.ilike(f"%{q}%"), Customer.code.ilike(f"%{q}%")))
    rows = page.apply(query.order_by(Customer.name), response)
    return [_customer(c) for c in rows]


@router.post("/customers")
def create_customer(body: CustomerIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    c = Customer(code=next_number(db, "customer"), **body.model_dump(), created_by=user.id)
    db.add(c)
    audit(db, user.id, "create", "customer", c.id, c.name)
    db.commit()
    return _customer(c)


@router.get("/customers/{cid}")
def get_customer(cid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "Client introuvable")
    return _customer(c)


@router.put("/customers/{cid}")
def update_customer(cid: str, body: CustomerIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "Client introuvable")
    for k, v in body.model_dump().items():
        setattr(c, k, v)
    db.commit()
    return _customer(c)


def _customer(c: Customer) -> dict:
    return {
        "id": c.id, "code": c.code, "name": c.name, "contact_name": c.contact_name,
        "email": c.email, "phone": c.phone, "address": c.address, "city": c.city, "notes": c.notes,
    }


class SupplierIn(BaseModel):
    name: RequiredText
    contact_name: OptionalText = ""
    email: OptionalText = ""
    phone: OptionalText = ""
    address: OptionalText = ""
    notes: str = ""


@router.get("/suppliers")
def suppliers(q: str = "", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    query = db.query(Supplier)
    if q:
        query = query.filter(Supplier.name.ilike(f"%{q}%"))
    return [_supplier(s) for s in query.order_by(Supplier.name).all()]


@router.post("/suppliers")
def create_supplier(body: SupplierIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    s = Supplier(code=next_number(db, "supplier"), **body.model_dump())
    db.add(s)
    db.commit()
    return _supplier(s)


@router.put("/suppliers/{sid}")
def update_supplier(sid: str, body: SupplierIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    s = db.get(Supplier, sid)
    if not s:
        raise HTTPException(404, "Fournisseur introuvable")
    for k, v in body.model_dump().items():
        setattr(s, k, v)
    db.commit()
    return _supplier(s)


def _supplier(s: Supplier) -> dict:
    return {
        "id": s.id, "code": s.code, "name": s.name, "contact_name": s.contact_name,
        "email": s.email, "phone": s.phone, "address": s.address, "notes": s.notes,
    }


class MaterialIn(BaseModel):
    sku: RequiredText
    name: RequiredText
    category: RequiredText
    unit: RequiredText
    waste_coefficient: float = Field(default=0.08, ge=0, le=0.5)   # même borne que le moteur de calcul
    notes: str = ""
    availability: str = "unknown"


class PriceIn(BaseModel):
    kind: str = Field(max_length=16)
    amount: float = Field(gt=0, le=1_000_000_000)   # même règle que la saisie en série : jamais 0 ni négatif
    currency: str = ""
    notes: str = ""


@router.get("/materials")
def materials(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (db.query(Material).options(selectinload(Material.prices)).filter(Material.is_active.is_(True))   # prix chargés d'un coup (avant : 1 requête par matériau)
            .order_by(Material.category, Material.name).all())
    locked = _engine_skus()
    out = []
    for m in rows:
        sell = None
        buy = None
        for p in m.prices:
            if p.kind == "selling" and (sell is None or p.valid_from > sell.valid_from):
                sell = p
            if p.kind == "purchase" and (buy is None or p.valid_from > buy.valid_from):
                buy = p
        out.append({
            "id": m.id, "sku": m.sku, "name": m.name, "category": m.category, "unit": m.unit,
            "waste_coefficient": m.waste_coefficient, "availability": m.availability, "notes": m.notes,
            "selling_price": sell.amount if sell else None,
            "purchase_price": buy.amount if buy else None,
            "removable": m.sku not in locked,   # les articles du calcul automatique se mettent à jour, ils ne se retirent pas
        })
    return out


def _engine_skus() -> set[str]:
    """Matériaux dont le calcul automatique des devis a besoin : on change leur prix, on ne les retire pas."""
    from app import metier
    data = metier.load()
    grid = {**data.get("prix_materiaux", {}), **data.get("prix_portes", {})}
    return {metier.sku_for(a) for a in grid} | set(metier.EXISTING_SKU.values()) | {metier.LABOR_SKU}


class QuickMaterialIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    unit: str = Field(default="u", min_length=1, max_length=16)
    price: float | None = None
    category: str = Field(default="divers", max_length=64)


@router.post("/materials/quick")
def add_material_quick(body: QuickMaterialIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Ajout d'un matériau par le patron (nom, unité, prix de vente facultatif). Le chat le connaît tout de suite.
    Un matériau retiré puis ré-ajouté est remis dans la liste (historique de ses prix gardé). Aucun prix inventé : sans prix, il reste « à saisir »."""
    import math
    from app import metier
    from app.services import current_price
    name = " ".join(body.name.split())
    unit = " ".join(body.unit.split())
    if len(name) < 2 or not unit:
        raise HTTPException(400, "Donne un nom (2 lettres minimum) et une unité.")
    price = body.price
    if price is not None and (not math.isfinite(price) or price <= 0 or price > 1_000_000_000):
        raise HTTPException(400, "Prix invalide (nombre positif attendu).")
    twin = next((m for m in db.query(Material).filter(Material.is_active.is_(True)).all() if m.name.strip().lower() == name.lower()), None)
    if twin is not None:
        raise HTTPException(400, f"« {twin.name} » existe déjà dans la liste : modifie son prix.")
    sku = metier._slug(name)
    m = db.query(Material).filter(Material.sku == sku).first()
    restored = m is not None
    if m is None:
        m = Material(sku=sku, name=name, category=(body.category.strip() or "divers"), unit=unit, waste_coefficient=0.0,
                     notes="Ajouté par le patron.")
        db.add(m)
        db.flush()
    else:
        m.name, m.unit, m.is_active = name, unit, True
    if price is not None:
        cur = current_price(db, m.id, "selling")
        if cur is None or abs(cur.amount - price) >= 0.005:
            db.add(MaterialPrice(material_id=m.id, kind="selling", amount=round(price, 2), currency=(cur.currency if cur else ""),
                                 source="saisie manuelle", created_by=user.id))
    audit(db, user.id, "material_added", "material", m.id, f"{m.sku} {name} {unit}" + (f" prix={round(price, 2)}" if price is not None else ""))
    db.commit()
    return {"id": m.id, "sku": m.sku, "name": m.name, "restored": restored}


@router.delete("/materials/{mid}")
def remove_material(mid: str, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Retire un matériau de la liste ET du chat. Rien n'est effacé : les devis déjà faits ne changent pas, l'historique des prix est gardé,
    et le ré-ajouter avec le même nom le remet. Les articles du calcul automatique ne se retirent pas."""
    m = db.get(Material, mid)
    if m is None or not m.is_active:
        raise HTTPException(404, "Matériau introuvable")
    if m.sku in _engine_skus():
        raise HTTPException(400, f"« {m.name} » sert au calcul automatique des devis : change son prix, mais il ne peut pas être retiré.")
    m.is_active = False
    audit(db, user.id, "material_removed", "material", m.id, f"{m.sku} {m.name}")
    db.commit()
    return {"ok": True, "removed": m.name,
            "note": "Retiré de la liste et du chat. Les devis déjà faits ne changent pas. Pour le remettre : ajoute-le à nouveau avec le même nom."}


@router.post("/materials")
def create_material(body: MaterialIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if db.query(Material).filter(Material.sku == body.sku).first():
        raise HTTPException(400, "SKU déjà utilisé")
    m = Material(**body.model_dump())
    db.add(m)
    db.commit()
    return {"id": m.id, "sku": m.sku}


@router.post("/materials/{mid}/prices")
def add_price(mid: str, body: PriceIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    m = db.get(Material, mid)
    if not m:
        raise HTTPException(404, "Matériau introuvable")
    if body.kind not in ("purchase", "selling"):
        raise HTTPException(400, "kind = purchase | selling")
    p = MaterialPrice(material_id=m.id, kind=body.kind, amount=body.amount,
                      currency=body.currency, notes=body.notes, created_by=user.id)
    db.add(p)
    audit(db, user.id, "price", "material", m.id, f"{body.kind}={body.amount}")
    db.commit()
    return {"id": p.id}


class BulkPriceItem(BaseModel):
    id: str
    amount: float | None = None


class BulkPricesIn(BaseModel):
    kind: str = Field(max_length=16)
    prices: list[BulkPriceItem] = Field(max_length=300)


@router.post("/materials/prices/bulk")
def add_prices_bulk(body: BulkPricesIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Saisie en série des prix d'achat (ou de vente) : une transaction, un prix inchangé n'est pas répété, une valeur
    invalide est refusée sans bloquer les autres. Les prix vides restent vides : jamais de valeur inventée."""
    import math
    from app.services import current_price
    if body.kind not in ("purchase", "selling"):
        raise HTTPException(400, "kind = purchase | selling")
    saved, unchanged, errors = 0, 0, []
    for item in body.prices:
        m = db.get(Material, item.id)
        if m is None:
            errors.append({"id": item.id, "error": "matériau introuvable"})
            continue
        amt = item.amount
        if amt is None:
            continue   # champ laissé vide : rien n'est enregistré
        if not math.isfinite(amt) or amt <= 0 or amt > 1_000_000_000:
            errors.append({"id": item.id, "sku": m.sku, "error": "montant invalide (nombre positif attendu)"})
            continue
        cur = current_price(db, m.id, body.kind)
        if cur is not None and abs(cur.amount - amt) < 0.005:
            unchanged += 1
            continue
        db.add(MaterialPrice(material_id=m.id, kind=body.kind, amount=round(amt, 2), currency=(cur.currency if cur else ""),
                             source="saisie manuelle", created_by=user.id))
        audit(db, user.id, "price", "material", m.id, f"{body.kind}={round(amt, 2)}")
        saved += 1
    db.commit()
    return {"saved": saved, "unchanged": unchanged, "errors": errors}


@router.get("/services")
def services(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.query(Service).all()
    return [
        {
            "id": s.id, "code": s.code, "name": s.name, "description": s.description, "unit": s.unit,
            "selling_price": s.selling_price, "labor_rate": s.labor_rate, "notes": s.notes,
        }
        for s in rows
    ]


class ProjectIn(BaseModel):
    name: RequiredText
    customer_id: str | None = None
    location: OptionalText = ""
    description: str = ""
    budget: float | None = Field(default=None, ge=0)
    notes: str = ""
    status: str = "active"


@router.get("/projects")
def projects(response: Response, page: Page = Depends(), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = page.apply(db.query(Project).order_by(Project.created_at.desc()), response)
    return [_project(p) for p in rows]


@router.post("/projects")
def create_project(body: ProjectIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = Project(code=next_number(db, "project"), created_by=user.id, **body.model_dump())
    db.add(p)
    db.flush()
    db.add(ConstructionSite(project_id=p.id, name=p.name, location=p.location, status="planned"))
    db.commit()
    db.refresh(p)
    return _project(p)


@router.get("/projects/{pid}")
def get_project(pid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "Projet introuvable")
    sites = db.query(ConstructionSite).filter(ConstructionSite.project_id == p.id).all()
    quotes = db.query(Quotation).filter(Quotation.project_id == p.id).all()
    invs = db.query(Invoice).filter(Invoice.project_id == p.id).all()
    data = _project(p)
    data["sites"] = [
        {
            "id": s.id, "name": s.name, "status": s.status, "progress_pct": s.progress_pct,
            "location": s.location, "notes": s.notes,
            "tasks": [{"id": t.id, "title": t.title, "status": t.status} for t in s.tasks],
        }
        for s in sites
    ]
    data["quotations"] = [{"id": q.id, "number": q.number, "status": q.status, "total": q.total} for q in quotes]
    data["invoices"] = [{"id": i.id, "number": i.number, "status": i.status, "total": i.total, "paid": i.paid} for i in invs]
    return data


class TaskIn(BaseModel):
    title: str
    notes: str = ""


@router.post("/projects/{pid}/tasks")
def add_task(pid: str, body: TaskIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404, "Projet introuvable")
    site = db.query(ConstructionSite).filter(ConstructionSite.project_id == pid).first()
    if not site:
        site = ConstructionSite(project_id=pid, name=p.name)
        db.add(site)
        db.flush()
    t = Task(site_id=site.id, title=body.title, notes=body.notes)
    db.add(t)
    db.commit()
    return {"id": t.id}


def _project(p: Project) -> dict:
    return {
        "id": p.id, "code": p.code, "name": p.name, "status": p.status, "location": p.location,
        "description": p.description, "budget": p.budget, "notes": p.notes,
        "customer_id": p.customer_id,
        "customer_name": p.customer.name if p.customer else None,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


# ---------- documents métier ----------

def _quote_out(q: Quotation, light: bool = False) -> dict:
    """`light` : ce que le tableau des devis affiche ou filtre. Sans lignes, lettre, notes ni contrôle de prix (qui interroge la base
    pour chaque ligne) : liste ~85 % plus légère et sans requêtes en plus. Le détail s'ouvre avec GET /quotes/{id}."""
    base = {
        "id": q.id, "number": q.number, "title": q.title, "client_name": _client_of(q), "status": q.status,
        "customer_id": q.customer_id, "customer_name": q.customer.name if q.customer else None,
        "client_label": q.client_label,
        "project_id": q.project_id, "currency": q.currency,
        "subtotal": q.subtotal, "vat_rate": q.vat_rate, "vat_amount": q.vat_amount,
        "total": q.total, "prices_complete": q.prices_complete,
        "artifact_id": q.artifact_id, "version": q.version,
        "created_at": q.created_at.isoformat() if q.created_at else None,
    }
    if light:
        return base
    return {**base, "cover_letter": q.cover_letter or "", "object_text": q.object_text, "site_location": q.site_location,
            "notes": q.notes, "assumptions": q.assumptions, "missing_info": q.missing_info,
            "price_check": pricecheck.check_quote(q),
            "items": [
                {
                    "id": it.id, "position": it.position, "description": it.description,
                    "quantity": it.quantity, "unit": it.unit, "unit_price": it.unit_price,
                    "total": it.total, "data_status": it.data_status, "formula": it.formula,
                }
                for it in sorted(q.items, key=lambda x: x.position)
            ]}



@router.get("/export/{kind}.{fmt}")
def export_accounting(kind: str, fmt: str, start: str = "", end: str = "", db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Export comptable (devis ou factures) en CSV ou Excel. Filtre : ?start=AAAA-MM-JJ&end=AAAA-MM-JJ."""
    from datetime import datetime, timezone
    from app import exports
    if kind not in ("quotes", "invoices") or fmt not in ("csv", "xlsx"):
        raise HTTPException(404, "Export inconnu (quotes ou invoices, csv ou xlsx).")
    try:
        d0 = datetime.fromisoformat(start).replace(tzinfo=timezone.utc) if start else None
        d1 = datetime.fromisoformat(end).replace(hour=23, minute=59, second=59, tzinfo=timezone.utc) if end else None
    except ValueError:
        raise HTTPException(400, "Date invalide : utilise AAAA-MM-JJ.")
    data = exports.rows(db, kind, d0, d1)
    audit(db, user.id, "export", kind, fmt, f"{len(data)} ligne(s)")
    db.commit()
    name = f"unic-{'devis' if kind == 'quotes' else 'factures'}-{datetime.now(timezone.utc).date().isoformat()}.{fmt}"
    if fmt == "csv":
        body, mime = exports.to_csv(data), "text/csv; charset=utf-8"
    else:
        body, mime = exports.to_xlsx(data, "Devis" if kind == "quotes" else "Factures"), \
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(body, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{name}"'})

@router.get("/quotes")
def quotes(response: Response, page: Page = Depends(), summary: bool = False, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """`?summary=1` : liste légère pour le tableau ; sans, le devis complet (lignes, lettre, contrôle de prix) comme avant."""
    query = db.query(Quotation).options(joinedload(Quotation.customer))
    if not summary:
        query = query.options(selectinload(Quotation.items))
    rows = page.apply(query.order_by(Quotation.created_at.desc()), response)
    return [_quote_out(q, light=summary) for q in rows]


@router.get("/quotes/{qid}")
def get_quote(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = db.get(Quotation, qid)
    if not q:
        raise HTTPException(404, "Devis introuvable")
    data = _quote_out(q)
    if q.artifact_id:
        a = db.get(Artifact, q.artifact_id)
        if a:
            data["download_url"] = f"/api/artifacts/{a.id}/download"
            data["filename"] = a.filename
    return data


class QuotePatch(BaseModel):
    title: str | None = None
    notes: str | None = None
    customer_id: str | None = None
    items: list[dict] | None = None


@router.patch("/quotes/{qid}")
def patch_quote(qid: str, body: QuotePatch, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = db.get(Quotation, qid)
    if not q:
        raise HTTPException(404, "Devis introuvable")
    if q.status == "approved" and user.role != "admin":
        raise HTTPException(400, "Devis approuvé : modification réservée à l'admin")
    if body.title is not None:
        q.title = body.title
    if body.notes is not None:
        q.notes = body.notes
    if body.customer_id is not None:
        q.customer_id = body.customer_id
        owner = db.get(Customer, body.customer_id)
        if owner is not None and q.status == "draft":
            # le numéro porte les initiales du client : elles suivent le client tant que le devis est un brouillon (même bloc)
            m = NUMBER_RE.match(q.number)
            init = client_initials(owner.name)
            if m and m.group(3) != init:
                renamed = f"UC-{m.group(1)}-{m.group(2)}-{init}"
                q.number = renamed if renamed not in _taken_numbers(db, renamed) else document_number(
                    db, owner.name, q.created_at.date() if q.created_at else None)
            q.client_label = ""
    if body.items is not None:
        db.query(QuotationItem).filter(QuotationItem.quotation_id == q.id).delete()
        subtotal = 0.0
        complete = True
        any_price = False
        for i, it in enumerate(body.items, start=1):
            qty = float(it.get("quantity") or 0)
            up = it.get("unit_price")
            total = None
            if up is None:
                complete = False
            else:
                up = float(up)
                total = round(qty * up, 2)
                subtotal += total
                any_price = True
            db.add(QuotationItem(
                quotation_id=q.id, position=i,
                description=it.get("description") or "",
                quantity=qty, unit=it.get("unit") or "u",
                unit_price=up if up is not None else None, total=total,
                data_status=it.get("data_status") or "confirmed",
                formula=it.get("formula") or "",
            ))
        q.prices_complete = complete and any_price
        q.subtotal = round(subtotal, 2) if any_price else None
        if q.subtotal is not None and q.vat_rate is not None:
            q.vat_amount = round(q.subtotal * q.vat_rate, 2)
            q.total = round(q.subtotal + q.vat_amount, 2)
        else:
            q.total = q.subtotal
        q.version += 1
    q.updated_at = utcnow()
    generate_quote_pdf(db, q, user.id)
    db.commit()
    db.refresh(q)
    return _quote_out(q)


@router.post("/quotes/{qid}/approve")
def approve_quote(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = db.get(Quotation, qid)
    if not q:
        raise HTTPException(404, "Devis introuvable")
    approve_entity(db, q, user.id)
    generate_quote_pdf(db, q, user.id)
    ensure_cover_letter(db, q)   # lettre d'accompagnement préparée à l'approbation
    db.commit()
    return {"status": q.status, "number": q.number, "cover_letter": q.cover_letter or ""}


class CoverLetterIn(BaseModel):
    text: str = Field(..., max_length=4000)


@router.post("/quotes/{qid}/cover-letter")
def regenerate_cover_letter(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = db.get(Quotation, qid)
    if not q:
        raise HTTPException(404, "Devis introuvable")
    q.cover_letter = make_cover_letter(db, q)
    audit(db, user.id, "cover_letter", "quotation", q.id)
    db.commit()
    return {"cover_letter": q.cover_letter}


@router.put("/quotes/{qid}/cover-letter")
def edit_cover_letter(qid: str, body: CoverLetterIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = db.get(Quotation, qid)
    if not q:
        raise HTTPException(404, "Devis introuvable")
    text = body.text.strip()
    if len(text.split()) > 250:
        raise HTTPException(400, "Lettre trop longue : 250 mots au maximum.")
    q.cover_letter = text
    db.commit()
    return {"cover_letter": q.cover_letter}


@router.post("/quotes/{qid}/invoice")
def quote_to_invoice(qid: str, kind: str = "invoice", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = db.get(Quotation, qid)
    if not q:
        raise HTTPException(404, "Devis introuvable")
    inv = invoice_from_quote(db, q, kind, user.id)
    return {"id": inv.id, "number": inv.number}


@router.get("/invoices")
def invoices(response: Response, page: Page = Depends(), summary: bool = False, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """`?summary=1` : liste légère pour le tableau (sans lignes ni détail des paiements ; « payé » et « reste » restent calculés)."""
    query = db.query(Invoice).options(selectinload(Invoice.payments), joinedload(Invoice.customer))
    if not summary:
        query = query.options(selectinload(Invoice.items))
    rows = page.apply(query.order_by(Invoice.created_at.desc()), response)
    return [_invoice(i, light=summary) for i in rows]


@router.get("/invoices/{iid}")
def get_invoice(iid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    i = db.get(Invoice, iid)
    if not i:
        raise HTTPException(404, "Facture introuvable")
    data = _invoice(i)
    if i.artifact_id:
        data["download_url"] = f"/api/artifacts/{i.artifact_id}/download"
    if i.status != "draft" and (reliquat_data(db, i)["remaining"] or 0) > 0:   # reliquat : PDF + message de rappel
        co = company_dict(db)
        cust = db.get(Customer, i.customer_id) if i.customer_id else None
        data["balance_url"] = f"/api/invoices/{i.id}/balance"
        data["balance_message"] = balance_message(db, i, (cust.contact_name or cust.name) if cust else "", i.currency or co.get("currency") or "", co.get("phone") or "")
    return data


@router.get("/invoices/{iid}/balance")
def invoice_balance_pdf(iid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    i = db.get(Invoice, iid)
    if not i:
        raise HTTPException(404, "Facture introuvable")
    if (reliquat_data(db, i)["remaining"] or 0) <= 0:
        raise HTTPException(409, "Le dossier est entièrement payé : pas de reliquat.")
    path = build_balance_pdf(db, i)
    return FileResponse(path, media_type="application/pdf", filename=path.name)


class PaymentIn(BaseModel):
    amount: float
    method: str = ""
    reference: str = ""


@router.post("/invoices/{iid}/payments")
def pay_invoice(iid: str, body: PaymentIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    i = db.get(Invoice, iid)
    if not i:
        raise HTTPException(404, "Facture introuvable")
    try:
        apply_payment(db, i, body.amount, body.method, body.reference, user.id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc))
    generate_invoice_pdf(db, i, user.id)
    db.commit()
    return _invoice(i)


@router.post("/invoices/{iid}/approve")
def approve_invoice(iid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    i = db.get(Invoice, iid)
    if not i:
        raise HTTPException(404)
    if i.total is None or any(it.unit_price is None for it in i.items):   # une facture émise porte un montant complet
        raise HTTPException(400, "Prix manquants sur cette facture : complète chaque ligne avant de l'approuver.")
    approve_entity(db, i, user.id)
    generate_invoice_pdf(db, i, user.id)
    db.commit()
    return {"status": i.status}


def _client_of(doc) -> str:
    db = object_session(doc)
    return client_name_of(db, doc) if db is not None else ""


def _invoice(i: Invoice, light: bool = False) -> dict:
    base = {
        "id": i.id, "number": i.number, "kind": i.kind, "title": i.title, "status": i.status,
        "customer_name": i.customer.name if i.customer else None,
        "client_name": _client_of(i),
        "subtotal": i.subtotal, "vat_amount": i.vat_amount, "total": i.total,
        "paid": i.paid, "remaining": i.remaining, "currency": i.currency,
        "artifact_id": i.artifact_id,
        "created_at": i.created_at.isoformat() if i.created_at else None,
    }
    if light:
        return base
    return {**base,
            "items": [
                {
                    "position": it.position, "description": it.description, "quantity": it.quantity,
                    "unit": it.unit, "unit_price": it.unit_price, "total": it.total,
                }
                for it in sorted(i.items, key=lambda x: x.position)
            ],
            "payments": [
                {"id": p.id, "amount": p.amount, "method": p.method, "reference": p.reference,
                 "paid_at": p.paid_at.isoformat() if p.paid_at else None}
                for p in i.payments
            ]}


@router.get("/purchase-orders")
def pos(response: Response, page: Page = Depends(), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = page.apply(db.query(PurchaseOrder).order_by(PurchaseOrder.created_at.desc()), response)
    return [_po(p) for p in rows]


@router.get("/purchase-orders/{oid}")
def get_po(oid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(PurchaseOrder, oid)
    if not p:
        raise HTTPException(404)
    data = _po(p)
    if p.artifact_id:
        data["download_url"] = f"/api/artifacts/{p.artifact_id}/download"
    return data


@router.post("/purchase-orders/{oid}/approve")
def approve_po(oid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(PurchaseOrder, oid)
    if not p:
        raise HTTPException(404)
    approve_entity(db, p, user.id)
    generate_po_pdf(db, p, user.id)
    db.commit()
    return {"status": p.status}


def _po(p: PurchaseOrder) -> dict:
    return {
        "id": p.id, "number": p.number, "title": p.title, "status": p.status, "total": p.total,
        "supplier_name": p.supplier.name if p.supplier else None, "client_name": _client_of(p), "artifact_id": p.artifact_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "items": [
            {"position": it.position, "description": it.description, "quantity": it.quantity,
             "unit": it.unit, "unit_price": it.unit_price, "total": it.total}
            for it in sorted(p.items, key=lambda x: x.position)
        ],
    }


@router.get("/delivery-notes")
def dns(response: Response, page: Page = Depends(), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = page.apply(db.query(DeliveryNote).order_by(DeliveryNote.created_at.desc()), response)
    return [_dn(n) for n in rows]


@router.get("/delivery-notes/{nid}")
def get_dn(nid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    n = db.get(DeliveryNote, nid)
    if not n:
        raise HTTPException(404)
    data = _dn(n)
    if n.artifact_id:
        data["download_url"] = f"/api/artifacts/{n.artifact_id}/download"
    return data


def _dn(n: DeliveryNote) -> dict:
    return {
        "id": n.id, "number": n.number, "title": n.title, "status": n.status,
        "customer_name": n.customer.name if n.customer else None, "client_name": _client_of(n), "artifact_id": n.artifact_id,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "items": [
            {"position": it.position, "description": it.description, "quantity": it.quantity, "unit": it.unit}
            for it in sorted(n.items, key=lambda x: x.position)
        ],
    }


# ---------- knowledge / settings / health ----------

@router.get("/knowledge")
def knowledge(q: str = "", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.query(KnowledgeArticle).all()
    if q:
        ql = q.lower()
        rows = [a for a in rows if ql in (a.title + a.body).lower()]
    return [{"id": a.id, "slug": a.slug, "title": a.title, "category": a.category, "body": a.body} for a in rows]


@router.get("/settings")
def get_settings(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return company_dict(db)


class SettingsIn(BaseModel):
    """Bornes volontairement larges : elles n'interdisent que l'impossible.

    Une valeur hors bornes était acceptée puis appliquée : une chute négative faisait échouer TOUS les calculs
    (500 « erreur interne » sur chaque devis), une plaque de 0 m faussait les quantités, une TVA à 500 % faussait
    les factures. Le refus arrive maintenant à la saisie, avec le message du moteur métier.
    """
    name: OptionalText | None = None
    legal_name: OptionalText | None = None
    address: OptionalText | None = None
    city: OptionalText | None = None
    country: OptionalText | None = None
    phone: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=255)
    website: str | None = Field(default=None, max_length=255)
    tax_id: str | None = Field(default=None, max_length=64)
    currency: str | None = Field(default=None, max_length=8)
    vat_rate: float | None = Field(default=None, ge=0, le=1)                  # 0 = sans TVA, 0,18 = 18 %
    quote_validity_days: int | None = Field(default=None, ge=1, le=3650)
    invoice_due_days: int | None = Field(default=None, ge=0, le=365)
    payment_terms: str | None = None
    wave_number: str | None = Field(default=None, max_length=64)
    wave_link: str | None = Field(default=None, max_length=255, pattern=r"^(https://\S+)?$")   # lien https seulement (jamais javascript:)
    default_waste: float | None = Field(default=None, ge=0, le=0.5)           # borne du moteur (0 à 50 %)
    default_margin: float | None = Field(default=None, ge=0, le=1)
    board_width_m: float | None = Field(default=None, gt=0, le=3)
    board_height_m: float | None = Field(default=None, gt=0, le=6)
    stud_spacing_m: float | None = Field(default=None, gt=0, le=2)
    ai_deep_stakes: bool | None = None
    ai_self_review: bool | None = None
    anchor_spacing_m: float | None = Field(default=None, gt=0, le=2)
    anchors_per_pack: int | None = Field(default=None, ge=1, le=10000)
    screws9_per_stud: int | None = Field(default=None, ge=1, le=20)
    screws9_per_pack: int | None = Field(default=None, ge=1, le=10000)
    notes: str | None = None


@router.put("/settings")
def put_settings(body: SettingsIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    row = db.query(CompanySettings).first()
    if row is None:
        row = CompanySettings()
        db.add(row)
    for k, v in body.model_dump(exclude_unset=True).items():
        if v is None and not CompanySettings.__table__.c[k].nullable:
            continue   # « null » sur un champ obligatoire : on garde la valeur actuelle (avant : erreur 500 « interne »)
        setattr(row, k, v)
    row.updated_at = utcnow()
    audit(db, user.id, "update", "settings", row.id)
    db.commit()
    return company_dict(db)


@router.get("/settings/signature")
def get_signature(user: User = Depends(get_current_user)):
    from app.pdfs import owner_signature_path
    p = owner_signature_path()
    if not p.exists():
        raise HTTPException(404, "Aucune signature enregistrée")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-store"})


def _save_brand_image(data: bytes, dest) -> dict:
    from app import inkimage
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "Image trop lourde (15 Mo maximum).")
    try:
        ink = inkimage.extract(inkimage.load(data))
    except inkimage.InkError as exc:
        raise HTTPException(400, str(exc))
    dest.parent.mkdir(parents=True, exist_ok=True)
    ink.save(dest, "PNG")
    return {"ok": True, "width": ink.width, "height": ink.height}


@router.put("/settings/signature")
async def put_signature(file: UploadFile = File(...), user: User = Depends(require_roles("admin", "manager")),
                        db: Session = Depends(get_db)):
    """Signature du gérant (photo sur papier blanc) : fond retiré, recadrée, encre bleu foncé, PNG transparent."""
    from app.pdfs import owner_signature_path
    out = _save_brand_image(await read_upload(file, 15, "Image"), owner_signature_path())
    audit(db, user.id, "update", "signature", "owner")
    db.commit()
    return out


@router.get("/settings/stamp")
def get_stamp(user: User = Depends(get_current_user)):
    from app.pdfs import owner_stamp_path
    p = owner_stamp_path()
    if not p.exists():
        raise HTTPException(404, "Aucun cachet enregistré")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.put("/settings/stamp")
async def put_stamp(file: UploadFile = File(...), user: User = Depends(require_roles("admin", "manager")),
                    db: Session = Depends(get_db)):
    """Cachet de l'entreprise (photo du tampon sur papier) : posé à côté de la signature sur les documents."""
    from app.pdfs import uploaded_stamp_path
    out = _save_brand_image(await read_upload(file, 15, "Image"), uploaded_stamp_path())
    audit(db, user.id, "update", "stamp", "owner")
    db.commit()
    return out


@router.delete("/settings/stamp")
def delete_stamp(user: User = Depends(require_roles("admin", "manager"))):
    from app.pdfs import uploaded_stamp_path
    uploaded_stamp_path().unlink(missing_ok=True)   # le cachet intégré reprend sa place
    return {"ok": True}


@router.delete("/settings/signature")
def delete_signature(user: User = Depends(require_roles("admin", "manager"))):
    from app.pdfs import owner_signature_path
    owner_signature_path().unlink(missing_ok=True)
    return {"ok": True}


class AppointmentIn(BaseModel):
    title: str = Field(min_length=2, max_length=255)
    start: str
    kind: str = "rdv"
    duration_min: int | None = None
    location: str = ""
    client_name: str = ""
    phone: str = ""
    notes: str = ""
    remind_minutes: int = 60


@router.get("/agenda")
def agenda_list(days: int = 30, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import agenda
    return {"rdv": [agenda.to_dict(a) for a in agenda.upcoming(db, days=max(1, min(days, 365)))], "kinds": agenda.KINDS,
            "taches_en_retard": [agenda.to_dict(a) for a in agenda.overdue_tasks(db)]}


def _feed_out(request: Request, token: str) -> dict:
    if not token:
        return {"enabled": False, "url": "", "webcal": ""}
    base = (settings.unic_public_url or str(request.base_url)).rstrip("/")
    url = f"{base}/api/public/agenda/{token}.ics"
    return {"enabled": True, "url": url, "webcal": "webcal://" + url.split("://", 1)[-1]}


@router.get("/agenda/feed")
def agenda_feed(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Lien d'abonnement du calendrier du téléphone (coupé tant que le patron ne l'active pas)."""
    from app import agenda
    return _feed_out(request, agenda.feed_token(db))


class FeedIn(BaseModel):
    on: bool


@router.post("/agenda/feed")
def agenda_feed_set(body: FeedIn, request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Clic du patron : active (nouveau lien, l'ancien cesse de marcher) ou coupe l'abonnement."""
    from app import agenda
    token = agenda.set_feed(db, body.on)
    audit(db, user.id, "agenda_feed_on" if body.on else "agenda_feed_off", "agenda", "feed")
    db.commit()
    return _feed_out(request, token)


@router.get("/public/agenda/{token}.ics")
def agenda_public_ics(token: str, db: Session = Depends(get_db)):
    """Abonnement lu par le calendrier du téléphone : seul le lien secret ouvre ; coupé ou faux → introuvable."""
    from app import agenda
    if not agenda.feed_matches(db, token):
        raise HTTPException(404, "Introuvable")
    return Response(agenda.ics(db), media_type="text/calendar; charset=utf-8",
                    headers={"Cache-Control": "private, max-age=900", "Content-Disposition": 'inline; filename="unic-agenda.ics"'})


@router.get("/public/video-media/{token}", include_in_schema=False)
def video_media_public(token: str, db: Session = Depends(get_db)):
    """Média du patron téléchargé par GitHub pendant une fabrication qu'il a lancée : lien secret, ouvert 72 h, sinon introuvable."""
    from app import video_media
    p = video_media.public_path(db, token)
    if p is None:
        raise HTTPException(404, "Introuvable")
    return FileResponse(p, media_type=video_media.media_type(p), headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


@router.post("/agenda")
def agenda_create(body: AppointmentIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import agenda
    try:
        a, clash = agenda.create(db, **body.model_dump())
    except agenda.AgendaError as exc:
        raise HTTPException(400, str(exc))
    db.commit()
    return {"rdv": agenda.to_dict(a), "conflits": [agenda.line(c) for c in clash]}


@router.patch("/agenda/{aid}")
def agenda_update(aid: str, body: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import agenda
    from app.models import Appointment
    a = db.get(Appointment, aid)
    if a is None:
        raise HTTPException(404, "Rendez-vous introuvable")
    if body.get("status") in ("planned", "done", "cancelled"):
        a.status = body["status"]
    if body.get("start"):
        try:
            s = agenda.parse_dt(body["start"])
        except agenda.AgendaError as exc:
            raise HTTPException(400, str(exc))
        dur = (agenda._aware(a.end_at) - agenda._aware(a.start_at)) if a.end_at else None
        a.start_at = s
        if dur:
            a.end_at = s + dur
    db.commit()
    return {"rdv": agenda.to_dict(a)}


@router.post("/worker/poll")
def worker_poll(body: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Appelé en boucle par l'appli Windows : signale le PC en ligne et récupère une question à traiter."""
    from app import localworker
    hold = 0.0 if body.get("hold") == 0 else localworker.POLL_HOLD
    return {"job": localworker.next_job(None, str(body.get("model") or "")[:64], hold=hold)}


@router.post("/worker/result/{jid}")
def worker_result(jid: str, body: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import localworker
    ok = localworker.finish(db, jid, str(body.get("text") or ""), str(body.get("model") or ""), ok=bool(body.get("ok", True)))
    return {"ok": ok}


@router.get("/worker/status")
def worker_status(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import localworker
    return localworker.status(db)


@router.get("/leads")
def leads_list(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import sitechat
    return [{"id": l.id, "name": l.name, "phone": l.phone, "area": l.area, "need": l.need, "surface": l.surface,
             "status": l.status, "created_at": l.created_at.isoformat() if l.created_at else None} for l in sitechat.new_leads(db, 90)]


@router.patch("/leads/{lid}")
def leads_update(lid: str, body: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app.models import WebLead
    lead = db.get(WebLead, lid)
    if lead is None:
        raise HTTPException(404, "Prospect introuvable")
    if body.get("status") in ("new", "contacted", "done"):
        lead.status = body["status"]
    db.commit()
    return {"ok": True, "status": lead.status}


@router.get("/invoices-unpaid")
def invoices_unpaid(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import unpaid
    u = unpaid.unpaid(db)
    company = company_dict(db).get("name") or "UniC Plaquiste"
    for r in u["en_retard"] + u["a_venir"]:
        r["relance"] = unpaid.reminder_text(r, company)
    return u


# ---------- suivi des encaissements (argent seulement) ----------

class DecisionIn(BaseModel):
    decision: str


class ReceiptIn(BaseModel):
    quote_id: str
    amount: float
    kind: str = "avance"
    method: str = ""
    note: str = ""
    received_on: str | None = None   # AAAA-MM-JJ
    mail_id: str | None = None


def _tracked(fn):
    from app import tracking
    try:
        return fn()
    except tracking.TrackingError as exc:
        raise HTTPException(400, str(exc))


@router.get("/tracking")
def tracking_overview(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return tracking.overview(db)


@router.get("/tracking/mail")
def tracking_mail(refresh: bool = False, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    note = ""
    if refresh:
        try:
            from app import connectors as _cx
            _cx.sync_inbox(db, 20)
        except Exception as exc:   # boîte non configurée ou injoignable : on montre ce qu'on a déjà lu
            note = str(exc)
    return {"suggestions": tracking.mail_hints(db), "note": note}


@router.post("/tracking/mail/{mail_id}/dismiss")
def tracking_mail_dismiss(mail_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    tracking.dismiss_mail(db, mail_id)
    return {"ok": True}


@router.post("/tracking/receipts")
def tracking_add_receipt(body: ReceiptIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from datetime import datetime as _dt, timezone as _tz
    from app import tracking
    q = db.get(Quotation, body.quote_id)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    when = None
    if body.received_on:
        try:
            when = _dt.strptime(body.received_on, "%Y-%m-%d").replace(hour=12, tzinfo=_tz.utc)
        except ValueError:
            raise HTTPException(400, "Date invalide")
    return _tracked(lambda: tracking.record_receipt(db, q, body.amount, body.kind, body.method, body.note, user.id, when, body.mail_id))


@router.patch("/tracking/receipts/{rid}")
def tracking_edit_receipt(rid: str, body: ReceiptPatch, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from datetime import datetime as _dt, timezone as _tz
    from app import tracking
    when = None
    if body.received_on:
        try:
            when = _dt.strptime(body.received_on, "%Y-%m-%d").replace(hour=12, tzinfo=_tz.utc)
        except ValueError:
            raise HTTPException(400, "Date invalide")
    return _tracked(lambda: tracking.update_receipt(db, rid, user.id, body.amount, body.kind, body.method, body.note, when))


@router.delete("/tracking/receipts/{rid}")
def tracking_cancel_receipt(rid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.cancel_receipt(db, rid, user.id))


class ExpenseIn(BaseModel):
    label: str = Field(..., min_length=1, max_length=255)
    amount: float = Field(..., gt=0)
    category: str = "autre"
    spent_on: str | None = None   # AAAA-MM-JJ
    note: str = Field("", max_length=500)


@router.get("/tracking/quotes/{qid}/expenses")
def tracking_expenses(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Dépenses d'un chantier (devis accepté) et ce qu'il rapporte."""
    from app import tracking
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    return tracking.expenses(db, q)


@router.post("/tracking/quotes/{qid}/expenses")
def tracking_add_expense(qid: str, body: ExpenseIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from datetime import datetime as _dt, timezone as _tz
    from app import tracking
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    when = None
    if body.spent_on:
        try:
            when = _dt.strptime(body.spent_on, "%Y-%m-%d").replace(hour=12, tzinfo=_tz.utc)
        except ValueError:
            raise HTTPException(400, "Date invalide")
    return _tracked(lambda: tracking.add_expense(db, q, body.label, body.amount, body.category, user.id, when, body.note))


@router.delete("/tracking/expenses/{eid}")
def tracking_cancel_expense(eid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Erreur de saisie : la dépense est annulée (gardée dans le journal, plus comptée)."""
    from app import tracking
    return _tracked(lambda: tracking.cancel_expense(db, eid, user.id))


# ---------- équipe et paie (team.py) ----------

TEAM = require_roles("admin", "manager")


def _team(fn):
    from app import team
    try:
        return fn()
    except team.TeamError as exc:
        raise HTTPException(400, str(exc))


def _worker_or_404(db: Session, wid: str):
    from app.models import Worker
    w = db.get(Worker, wid)
    if w is None:
        raise HTTPException(404, "Ouvrier introuvable")
    return w


def _day(value: str | None):
    from datetime import datetime as _dt, timezone as _tz
    if not value:
        return None
    try:
        return _dt.strptime(value, "%Y-%m-%d").replace(hour=12, tzinfo=_tz.utc)
    except ValueError:
        raise HTTPException(400, "Date invalide")


class WorkerIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    pay_mode: str = Field("jour", pattern="^(jour|tache)$")
    day_rate: float | None = Field(default=None, ge=0)
    phone: str = Field("", max_length=40)
    role: str = Field("", max_length=64)


class WorkIn(BaseModel):
    days: float | None = Field(default=None, gt=0, le=31)
    amount: float | None = Field(default=None, gt=0)
    label: str = Field("", max_length=200)
    quote_id: str | None = None
    day: str | None = None   # AAAA-MM-JJ


class WorkerPayIn(BaseModel):
    amount: float = Field(..., gt=0)
    kind: str = Field("paie", pattern="^(avance|paie)$")
    method: str = Field("", max_length=64)
    note: str = Field("", max_length=500)
    day: str | None = None


@router.get("/team")
def team_overview(db: Session = Depends(get_db), user: User = Depends(TEAM)):
    from app import team
    return team.overview(db)


@router.post("/team/workers")
def team_add_worker(body: WorkerIn, db: Session = Depends(get_db), user: User = Depends(TEAM)):
    from app import team
    w = _team(lambda: team.add_worker(db, body.name, body.pay_mode, body.day_rate, body.phone, body.role, user.id))
    return team.summary(db, w)


@router.get("/team/workers/{wid}")
def team_worker(wid: str, db: Session = Depends(get_db), user: User = Depends(TEAM)):
    from app import team
    return team.summary(db, _worker_or_404(db, wid))


@router.post("/team/workers/{wid}/work")
def team_add_work(wid: str, body: WorkIn, db: Session = Depends(get_db), user: User = Depends(TEAM)):
    from app import team
    w = _worker_or_404(db, wid)
    q = db.get(Quotation, body.quote_id) if body.quote_id else None
    if body.quote_id and q is None:
        raise HTTPException(404, "Chantier introuvable")
    return _team(lambda: team.record_work(db, w, days=body.days, amount=body.amount, label=body.label, quote=q, day=_day(body.day), user_id=user.id))


@router.post("/team/workers/{wid}/payments")
def team_add_payment(wid: str, body: WorkerPayIn, db: Session = Depends(get_db), user: User = Depends(TEAM)):
    from app import team
    w = _worker_or_404(db, wid)
    return _team(lambda: team.record_payment(db, w, body.amount, body.kind, body.method, body.note, _day(body.day), user.id))


@router.delete("/team/entries/{eid}")
def team_cancel(eid: str, db: Session = Depends(get_db), user: User = Depends(TEAM)):
    """Erreur de saisie : annulée (gardée au journal), jamais effacée."""
    from app import team
    return _team(lambda: team.cancel(db, eid, user.id))


@router.post("/tracking/quotes/{qid}/decision")
def tracking_decision(qid: str, body: DecisionIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    return _tracked(lambda: tracking.set_decision(db, q, body.decision, user.id))


@router.post("/tracking/quotes/{qid}/balance-invoice")
def tracking_balance_invoice(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    inv = _tracked(lambda: tracking.balance_invoice(db, q, user.id))
    return {"id": inv.id, "numero": inv.number, "reste": round(inv.remaining or 0)}


class CollectIn(BaseModel):
    date: str | None = None   # AAAA-MM-JJ, vide = pas de rappel


class NewClientIn(BaseModel):
    name: str
    phone: str = ""
    site: str = ""
    note: str = ""


class ClientInfoIn(BaseModel):
    phone: str = ""
    note: str = ""


def _quote_or_404(db: Session, qid: str) -> Quotation:
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    return q


@router.post("/tracking/quotes/{qid}/collect")
def tracking_collect(qid: str, body: CollectIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.set_collect_date(db, _quote_or_404(db, qid), body.date, user.id))


@router.delete("/tracking/quotes/{qid}")
def tracking_remove_quote(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.remove_quote(db, _quote_or_404(db, qid), user.id))


@router.post("/tracking/quotes/{qid}/restore")
def tracking_restore_quote(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.restore_quote(db, _quote_or_404(db, qid), user.id))


@router.put("/tracking/{key}/info")
def tracking_client_info(key: str, body: ClientInfoIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.set_client_info(db, key, body.phone, body.note))


@router.post("/tracking/clients")
def tracking_new_client(body: NewClientIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.create_client(db, body.name, body.phone, body.site, body.note))


@router.get("/tracking/{key}/chat")
def tracking_chat_history(key: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    conv = db.query(Conversation).filter(Conversation.user_id == user.id, Conversation.kind == "suivi", Conversation.title == f"Suivi · {key}").first()
    if conv is None:
        return {"messages": [], "working": False}
    rows = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.created_at.asc()).limit(60).all()
    return {"messages": [{"id": m.id, "role": m.role, "content": m.content} for m in rows], "working": conv.id in RUNNING}


@router.get("/tracking/{key}/statement")
def tracking_statement(key: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Relevé de compte PDF du client (devis acceptés, versements, reste), recalculé à chaque demande."""
    from app import tracking
    path = _tracked(lambda: tracking.build_statement(db, key))
    return FileResponse(path, media_type="application/pdf", filename=path.name)


@router.get("/tracking/{key}")
def tracking_client(key: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import tracking
    return _tracked(lambda: tracking.client_file(db, key))


class MarginIn(BaseModel):
    min_margin_pct: float | None = None


@router.get("/settings/margin")
def margin_setting(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import margin
    return {"min_margin_pct": margin.get_min_margin(db)}


@router.put("/settings/margin")
def margin_setting_put(body: MarginIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Seuil de marge minimale (le patron le choisit : aucune valeur par défaut inventée). Vide = seules les ventes à perte sont signalées."""
    from app import margin
    try:
        margin.set_min_margin(db, body.min_margin_pct)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit(db, user.id, "update", "setting", "min_margin_pct", str(body.min_margin_pct))
    db.commit()
    return {"min_margin_pct": body.min_margin_pct}


@router.get("/quotes/{qid}/trace")
def quote_trace(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Pourquoi ce montant : trace d'origine du devis (mesures, formules, hypothèses, prix retenus, version du moteur)."""
    from app import provenance
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    out = provenance.explain(q)
    out["prix_changes_depuis"] = provenance.price_changed_since(db, q)
    return out


@router.get("/quotes/{qid}/margin")
def quote_margin(qid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Marge du devis (prix d'achat enregistrés contre prix de vente). Pour le patron seulement."""
    from app import margin
    q = db.get(Quotation, qid)
    if q is None:
        raise HTTPException(404, "Devis introuvable")
    return margin.analyze(q)


@router.get("/integrity")
def integrity_report(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Cohérence des documents (totaux, TVA, versements, PDF, doublons) et santé des requêtes. Détection seulement."""
    from app import integrity
    return integrity.check(db)


class AlertsIn(BaseModel):
    enabled: bool


@router.get("/alerts")
def alerts_status(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Alertes par e-mail au patron : désactivées tant qu'il ne les active pas (rien ne part sans son clic)."""
    from app import alerts
    return alerts.status(db)


@router.put("/alerts")
def alerts_set(body: AlertsIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    from app import alerts
    alerts.set_enabled(db, body.enabled)
    audit(db, user.id, "alerts_toggled", "setting", "alerts_enabled", "on" if body.enabled else "off")
    db.commit()
    return alerts.status(db)


@router.get("/quality")
def quality_report(days: int = 30, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Tableau qualité : indicateurs mesurés sur données enregistrées (lecture seule, aucun appel à Claude)."""
    from app import quality
    return quality.report(db, max(1, min(int(days), 365)))


@router.get("/evals")
def evals_status(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Banc d'essai de l'IA : dernier rapport, nombre de cas, essai en cours."""
    from app import evals
    return {"last": evals.report_last(db), "cases": len(evals.CASES), "running": "run" in evals.RUNNING,
            "weekly": evals.weekly_enabled(db), "history": evals.history(db)}


class WeeklyIn(BaseModel):
    on: bool


@router.post("/evals/weekly")
def evals_weekly(body: WeeklyIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    """Clic du patron : examen de l'IA relancé tout seul chaque semaine (≈ un essai de jetons par semaine), ou coupé."""
    from app import evals
    evals.set_weekly(db, body.on)
    audit(db, user.id, "evals_weekly_on" if body.on else "evals_weekly_off", "evals", "weekly")
    db.commit()
    return {"weekly": body.on}


@router.post("/evals/run")
def evals_run(user: User = Depends(require_roles("admin"))):
    """Lance le banc d'essai (≈ 10 appels à Claude, outils non exécutés). Une fois toutes les 10 minutes au plus."""
    from app import evals
    try:
        evals.start_background()
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "running": True}


class HiggsfieldIn(BaseModel):
    key_id: str
    secret: str


@router.get("/higgsfield")
def higgsfield_status(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import higgsfield
    return higgsfield.status(db)


@router.post("/higgsfield")
def higgsfield_connect(body: HiggsfieldIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import higgsfield
    try:
        out = higgsfield.connect(db, body.key_id, body.secret)
    except higgsfield.HiggsfieldError as exc:
        raise HTTPException(exc.status, str(exc))
    audit(db, user.id, "higgsfield_connect", "connector", "higgsfield")
    db.commit()
    return out


@router.delete("/higgsfield")
def higgsfield_disconnect(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import higgsfield
    higgsfield.disconnect(db)
    return {"connected": False}


@router.get("/backups")
def backups_list(user: User = Depends(require_roles("admin", "manager"))):
    from app import backup
    return {"backups": backup.list_local(), "status": backup.status(), "offsite": backup.offsite_available(),
            "folder": backup.REMOTE_FOLDER, "files_folder": backup.FILES_FOLDER, "every_hours": backup.EVERY_HOURS,
            "encrypted": backup.encryption_on()}


class BackupPasswordIn(BaseModel):
    password: str = Field(min_length=1, max_length=200)


@router.put("/backups/password")
def backups_password(body: BackupPasswordIn, db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    """Clic du patron : les copies déposées dans Gmail seront chiffrées avec ce mot de passe (jamais enregistré tel quel)."""
    from app import backup
    try:
        backup.set_password(body.password)
    except backup.BackupError as exc:
        raise HTTPException(400, str(exc))
    audit(db, user.id, "backup_password", "sauvegardes", "on")
    db.commit()
    return {"encrypted": True}


@router.post("/backups/purge-plain")
def backups_purge_plain(db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    """Clic du patron : renvoie tout chiffré, puis met à la corbeille Gmail les anciennes copies NON chiffrées."""
    from app import backup
    try:
        out = backup.purge_plain_remote()
    except backup.BackupError as exc:
        raise HTTPException(400, str(exc))
    finally:
        release_memory()
    audit(db, user.id, "backup_purge_plain", "sauvegardes", str(out["trashed"]))
    db.commit()
    return out


@router.delete("/backups/password")
def backups_password_off(db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    """Clic du patron : les prochaines copies Gmail ne sont plus chiffrées (celles déjà déposées le restent)."""
    from app import backup
    backup.clear_password()
    audit(db, user.id, "backup_password", "sauvegardes", "off")
    db.commit()
    return {"encrypted": False}


@router.post("/backups")
def backups_create(user: User = Depends(require_roles("admin", "manager"))):
    from app import backup
    try:
        made = backup.create("manuel")
    except backup.BackupError as exc:
        raise HTTPException(400, str(exc))
    remote = None
    if backup.offsite_available():
        try:
            remote = backup.push_offsite(made["name"])
        except backup.BackupError as exc:
            remote = {"ok": False, "error": str(exc)}
        try:
            backup.push_files_offsite()   # plans, photos, documents reçus : ce qui a changé depuis le dernier dépôt
        except (backup.BackupError, OSError) as exc:
            backup._save_status(last_files_error=str(exc)[:300])
    release_memory()
    return {**made, "offsite": remote}


@router.post("/backups/{name}/verify")
def backups_verify(name: str, user: User = Depends(require_roles("admin"))):
    """Test de restauration à blanc d'une sauvegarde (la vraie base n'est pas touchée)."""
    from app import backup
    return backup.verify(name)


@router.get("/backups/{name}/download")
def backups_download(name: str, user: User = Depends(require_roles("admin", "manager"))):
    from app import backup
    try:
        p = backup.path_of(name)
    except backup.BackupError as exc:
        raise HTTPException(404, str(exc))
    return FileResponse(p, media_type="application/zip", filename=name)


@router.post("/import/plan-a")
async def import_plan_a(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    """Dossier d'une session Claude Code (devis, factures, clients) vers le serveur : une seule base. Rejouable, rien n'est écrasé."""
    import json as _json
    from app import planb
    raw = await request.body()
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(413, "Dossier trop gros (8 Mo au plus) : découpe-le.")
    try:
        bundle = _json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Ce fichier n'est pas un dossier UniC (JSON illisible).")
    try:
        return planb.import_bundle(db, bundle, user.id)
    except planb.PlanBError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/backups/restore")
async def backups_restore(file: UploadFile = File(...), password: str = Form("", max_length=200),
                          user: User = Depends(require_roles("admin"))):
    from app import backup
    data = await read_upload(file, backup.MAX_RESTORE_MB, "Sauvegarde")
    try:
        out = await run_in_threadpool(backup.restore, data, password)   # copie de la base : hors de la boucle
    except backup.BackupError as exc:
        raise HTTPException(400, str(exc))
    finally:
        release_memory()
    return out


@router.get("/health")
def health(db: Session = Depends(get_db)):
    return health_dashboard(db)


@router.get("/connectors")
def connectors(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """État réel des connecteurs, pour les raccourcis du chat (rien de figé)."""
    return _connectors(db)


@router.get("/capabilities")
def capabilities(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return registry_snapshot(db)


@router.get("/audit")
def audit_list(db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    rows = db.query(AuditLog).order_by(AuditLog.created_at.desc()).limit(200).all()
    return [
        {
            "id": a.id, "user_id": a.user_id, "action": a.action, "entity_type": a.entity_type,
            "entity_id": a.entity_id, "details": a.details,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in rows
    ]


@router.get("/emails")
def email_drafts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app.connectors import attachments_of
    rows = db.query(EmailDraft).order_by(EmailDraft.created_at.desc()).limit(50).all()
    return [
        {
            "id": e.id, "to": e.to_addr, "subject": e.subject, "body": e.body,
            "status": e.status, "created_at": e.created_at.isoformat() if e.created_at else None,
            "reply": e.related_type == "inbox",
            "attachments": [{"id": a.id, "filename": a.filename, "mime": a.mime_type, "size": a.size} for a in attachments_of(db, e)],
        }
        for e in rows
    ]


@router.get("/search")
def global_search(q: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    qn = f"%{q}%"
    return {
        "customers": [_customer(c) for c in db.query(Customer).filter(Customer.name.ilike(qn)).limit(8)],
        "projects": [_project(p) for p in db.query(Project).filter(Project.name.ilike(qn)).limit(8)],
        "quotes": [{"id": x.id, "number": x.number, "title": x.title} for x in db.query(Quotation).filter(or_(Quotation.number.ilike(qn), Quotation.title.ilike(qn))).limit(8)],
        "invoices": [{"id": x.id, "number": x.number} for x in db.query(Invoice).filter(Invoice.number.ilike(qn)).limit(8)],
        "materials": [{"id": m.id, "sku": m.sku, "name": m.name} for m in db.query(Material).filter(or_(Material.name.ilike(qn), Material.sku.ilike(qn))).limit(8)],
        "knowledge": [{"id": a.id, "title": a.title, "slug": a.slug} for a in db.query(KnowledgeArticle).all() if q.lower() in (a.title + a.body).lower()][:8],
    }


class CalcIn(BaseModel):
    text: str | None = None
    kind: str | None = None
    length_m: float | None = None
    height_m: float | None = None
    width_m: float | None = None
    sides: int = 2
    area_m2: float | None = None


@router.post("/calc")
def calc_api(body: CalcIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app import calc as calcmod
    company = company_dict(db)
    defaults = {
        "waste": company.get("default_waste") or 0.0,
        "board_width_m": company.get("board_width_m") or 1.2,
        "board_height_m": company.get("board_height_m") or 2.0,
        "stud_spacing_m": company.get("stud_spacing_m") or 0.6,
        "fixings": calc_fixings(company),
    }
    if body.text and body.text.strip():
        r = calcmod.calculate_from_text(body.text, defaults)
        if r is None:
            raise HTTPException(400, "Calcul non interprété")
        return r.to_dict()
    # « is not None » et non « and » : 0 ou une valeur négative doit être REFUSÉ avec son message,
    # pas silencieusement transformé en « paramètres insuffisants ».
    try:
        if body.kind == "partition" and body.length_m is not None and body.height_m is not None:
            return calcmod.calculate_partition(body.length_m, body.height_m, body.sides, waste=defaults["waste"],
                                               fixing_values=defaults["fixings"]).to_dict()
        if body.kind == "ceiling" and body.length_m is not None and body.width_m is not None:
            return calcmod.calculate_ceiling(body.length_m, body.width_m, waste=defaults["waste"],
                                             fixing_values=defaults["fixings"]).to_dict()
        if body.kind == "surface" and body.length_m is not None and body.width_m is not None:
            return calcmod.calculate_surface(body.length_m, body.width_m).to_dict()
    except ValueError as exc:   # saisie impossible : on renvoie la raison du moteur, pas une erreur interne
        raise HTTPException(400, str(exc)) from exc
    raise HTTPException(400, "Paramètres insuffisants")


class PieceIn(BaseModel):
    name: str = Field("", max_length=40)
    kind: str = Field(max_length=16)
    length_m: float | None = None
    width_m: float | None = None
    height_m: float | None = None
    area_m2: float | None = None
    sides: int = 2
    doors: int = 0
    windows: int = 0
    coats: int = 2
    hydrofuge: bool = False
    moulure: bool = False
    support: str = Field("dalle", max_length=16)
    suspente_m: float | None = None


class PiecesIn(BaseModel):
    pieces: list[PieceIn] = Field(default_factory=list, max_length=40)
    entraxe_cm: int | None = None
    main_oeuvre_m2: float | None = None


class PiecesDevisIn(PiecesIn):
    client: str = Field("", max_length=120)
    lieu: str = Field("", max_length=120)
    objet: str = Field("", max_length=900)


@router.post("/calc/pieces")
def calc_pieces(body: PiecesIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Calcul par pièce SANS l'IA (moteur UniC + grille de prix) : marche même quand l'API Claude est coupée."""
    from app import pieces
    try:
        return pieces.calculate(db, [p.model_dump() for p in body.pieces], body.entraxe_cm, body.main_oeuvre_m2)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/calc/pieces/devis")
def calc_pieces_quote(body: PiecesDevisIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Devis du calcul par pièce, créé comme ceux de l'IA (numéro, prix de la grille, livraison, PDF), sans appel payant."""
    from app import pieces
    try:
        q = pieces.create_quote(db, user.id, [p.model_dump() for p in body.pieces], client=body.client, lieu=body.lieu,
                                objet=body.objet, entraxe_cm=body.entraxe_cm, labour_m2=body.main_oeuvre_m2)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"id": q.id, "numero": q.number, "total": q.total, "complet": q.prices_complete}


# ---------- Atelier : UniC se surveille, se corrige, crée ses agents ----------

ADMIN = require_roles("admin", "manager")


class RepairIn(BaseModel):
    kind: str = "fix"
    request: str = ""
    incident_id: str = ""


class GithubIn(BaseModel):
    token: str = ""
    repo: str = ""
    base: str = ""
    deploy_hook: str = ""


class AgentIn(BaseModel):
    name: str
    mission: str
    every_hours: int = 24
    tools: list[str] | None = None


class StatusIn(BaseModel):
    status: str


def _repair_call(fn, *a):
    from app import repair
    try:
        return fn(*a)
    except repair.RepairError as exc:
        raise HTTPException(exc.status, str(exc))


@router.get("/selfcare")
def selfcare_overview(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import agents, breaker, repair, secret_health, selfcare
    from app.models import AppSetting, CustomAgent, RepairJob
    selfcare.ensure_running()
    repair.sync_all(db)   # une proposition fusionnée par GitHub n'est plus « à voir » : la pastille disparaît
    last = db.get(AppSetting, "selfcheck_last")
    return {"incidents": selfcare.incidents(db, "open"), "sleeping": selfcare.sleeping(),
            "last_check": last.value if last else None, "github": repair.status(db),
            "slow_queries": list(reversed(SLOW_QUERIES)), "secrets_unreadable": secret_health.unreadable(db), "breakers": breaker.BREAKER.status(), "auto_work": selfcare.auto_enabled(db), "agents_halted": agents.halted(db), "agents_all_tools": len(agents.SAFE_TOOLS),
            # l'Atelier ne montre que SES tâches : celles de UniC Code (Claude Code) restent dans UniC Code
            "jobs": [repair.to_dict(j) for j in db.query(RepairJob).filter(RepairJob.engine != "claude_code")
                     .order_by(RepairJob.created_at.desc()).limit(20).all()],
            "agents": [agents.to_dict(a) for a in db.query(CustomAgent).order_by(CustomAgent.created_at.desc()).all()]}


class AutoIn(BaseModel):
    enabled: bool


@router.post("/selfcare/auto")
def selfcare_auto(body: AutoIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    """Active ou coupe le travail automatique (contrôle quotidien, agents planifiés). Seul le patron décide."""
    from app import selfcare
    selfcare.set_auto(db, body.enabled)
    audit(db, user.id, "auto_work_on" if body.enabled else "auto_work_off", "selfcare", "auto_work")
    db.commit()
    return {"auto_work": body.enabled}


@router.post("/selfcare/check")
def selfcare_check(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import selfcare
    selfcare.wake_sleepers()
    return selfcare.self_check(db)


@router.get("/selfcare/incidents/{iid}")
def selfcare_incident(iid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import selfcare
    from app.models import Incident
    i = db.get(Incident, iid)
    if i is None:
        raise HTTPException(404, "Incident introuvable")
    return selfcare.to_dict(i, detail=True)


@router.patch("/selfcare/incidents/{iid}")
def selfcare_incident_status(iid: str, body: StatusIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import selfcare
    from app.models import Incident
    i = db.get(Incident, iid)
    if i is None:
        raise HTTPException(404, "Incident introuvable")
    if body.status not in ("open", "ignored", "fixed"):
        raise HTTPException(400, "Statut inconnu")
    i.status = body.status
    db.commit()
    return selfcare.to_dict(i)


@router.post("/selfcare/repair")
def selfcare_repair(body: RepairIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    job = _repair_call(repair.start_job, db, body.kind, body.request, body.incident_id)
    return repair.to_dict(job)


@router.get("/selfcare/jobs/{jid}")
def selfcare_job(jid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    from app.models import RepairJob
    j = db.get(RepairJob, jid)
    if j is None:
        raise HTTPException(404, "Proposition introuvable")
    if j.status in ("proposed", "working"):   # « working » : suivi de Claude Code sur GitHub
        try:
            repair.sync(db, j)
        except (repair.RepairError, KeyError, TypeError, ValueError):   # GitHub injoignable ou réponse inattendue : état inchangé
            db.rollback()
    out = repair.to_dict(j)
    if j.status == "proposed":
        try:
            out["checks"] = repair.checks(db, j)
        except repair.RepairError as exc:
            out["checks"] = {"state": "unknown", "detail": str(exc)}
    return out


@router.get("/selfcare/release")
def selfcare_release(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    return _repair_call(repair.release, db)


@router.post("/selfcare/release/apk")
def selfcare_release_apk(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    out = _repair_call(repair.build_apk, db)
    audit(db, user.id, "apk_build", "release", "android")
    db.commit()
    return out


FINISHED_JOBS = ("merged", "closed", "failed")


class PurgeIn(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=200)


@router.post("/selfcare/jobs/purge")
def selfcare_purge(body: PurgeIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    """Clic du patron : vide l'archive. Seules les tâches terminées sont supprimées, jamais une proposition à décider."""
    from app.models import RepairJob
    rows = db.query(RepairJob).filter(RepairJob.id.in_(body.ids), RepairJob.status.in_(FINISHED_JOBS)).all()
    for j in rows:
        db.delete(j)
    audit(db, user.id, "repair_purge", "repair_job", "archive", f"{len(rows)} tâche(s)")
    db.commit()
    return {"deleted": len(rows)}


@router.delete("/selfcare/jobs/{jid}")
def selfcare_delete_job(jid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app.models import RepairJob
    j = db.get(RepairJob, jid)
    if j is None:
        raise HTTPException(404, "Tâche introuvable")
    if j.status not in FINISHED_JOBS:
        raise HTTPException(409, "Cette tâche n'est pas terminée : fusionne-la ou refuse-la d'abord.")
    db.delete(j)
    audit(db, user.id, "repair_delete", "repair_job", jid)
    db.commit()
    return {"ok": True}


@router.post("/selfcare/jobs/{jid}/merge")
def selfcare_merge(jid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    from app.models import RepairJob
    j = db.get(RepairJob, jid)
    if j is None:
        raise HTTPException(404, "Proposition introuvable")
    out = _repair_call(repair.merge, db, j)
    audit(db, user.id, "repair_merge", "repair_job", j.id, j.pr_url)
    db.commit()
    return out


@router.post("/selfcare/jobs/{jid}/close")
def selfcare_close(jid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    from app.models import RepairJob
    j = db.get(RepairJob, jid)
    if j is None:
        raise HTTPException(404, "Proposition introuvable")
    _repair_call(repair.close, db, j)
    return repair.to_dict(j)


class EngineIn(BaseModel):
    engine: str = Field(max_length=20)


@router.put("/selfcare/engine")
def selfcare_engine(body: EngineIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    """Choix du patron : moteur de l'Atelier « claude_code » (GitHub Actions, par défaut) ou « classique »."""
    from app import repair
    value = _repair_call(repair.set_engine, db, body.engine)
    audit(db, user.id, "atelier_engine", "selfcare", value)
    db.commit()
    return repair.status(db)


@router.get("/selfcare/github")
def selfcare_github(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    return repair.status(db)


@router.put("/selfcare/github")
def selfcare_github_connect(body: GithubIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    return _repair_call(repair.connect, db, body.token, body.repo, body.base, body.deploy_hook)


@router.delete("/selfcare/github")
def selfcare_github_disconnect(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import repair
    repair.disconnect(db)
    return repair.status(db)


@router.post("/agents")
def agents_create(body: AgentIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import agents
    try:
        return agents.to_dict(agents.create(db, body.name, body.mission, body.every_hours, by="owner", tools=body.tools))
    except agents.AgentError as exc:
        raise HTTPException(400, str(exc))


@router.patch("/agents/{aid}")
def agents_status(aid: str, body: StatusIn, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import agents
    from app.models import CustomAgent
    a = db.get(CustomAgent, aid)
    if a is None:
        raise HTTPException(404, "Agent introuvable")
    try:
        return agents.to_dict(agents.set_status(db, a, body.status))
    except agents.AgentError as exc:
        raise HTTPException(400, str(exc))


@router.post("/agents/halt")
def agents_halt(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    """ARRÊT D'URGENCE : plus aucun agent ne démarre (même à la main) et ceux en cours s'arrêtent à leur prochain outil."""
    from app import agents
    agents.set_halt(db, True)
    audit(db, user.id, "agents_halt", "agents", "all", "arrêt d'urgence")
    db.commit()
    return {"halted": True}


@router.post("/agents/resume")
def agents_resume(db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import agents
    agents.set_halt(db, False)
    audit(db, user.id, "agents_resume", "agents", "all", "reprise")
    db.commit()
    return {"halted": False}


@router.get("/agents/{aid}/journal")
def agents_journal(aid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    """Journal des décisions du dernier passage d'un agent (outils appelés et refusés), relié par un identifiant de corrélation."""
    from app import agents
    from app.models import CustomAgent
    a = db.get(CustomAgent, aid)
    if a is None:
        raise HTTPException(404, "Agent introuvable")
    return {"run_id": a.last_run_id, "events": agents.journal(db, a)}


@router.post("/agents/{aid}/run")
def agents_run(aid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app import agents
    from app.models import CustomAgent
    a = db.get(CustomAgent, aid)
    if a is None:
        raise HTTPException(404, "Agent introuvable")
    return {"started": agents.start(a.id)}


@router.delete("/agents/{aid}")
def agents_delete(aid: str, db: Session = Depends(get_db), user: User = Depends(ADMIN)):
    from app.models import CustomAgent
    a = db.get(CustomAgent, aid)
    if a is None:
        raise HTTPException(404, "Agent introuvable")
    db.delete(a)
    db.commit()
    return {"ok": True}
