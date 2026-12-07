#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
approval-service — Aprovação de domínios com quórum (Q9) e tokens por membro.

Corrige os GAP-03/04/15 da revisão:

* **GAP-03**: nada de ``<form>``/JS dentro do e-mail. Cada membro recebe um
  **link GET individual** com token; o clique abre uma **página** com os
  botões reais (Aprovar / Rejeitar / Manter pendente) que fazem **POST**.
* **GAP-04**: o GET nunca decide nada (imune a Safe Links/Mimecast que
  pré-abrem links). Só o POST da página registra o voto.
* **GAP-15/Q9**: voto individual em ``approval_responses`` (UNIQUE por
  membro/solicitação); a decisão consolida quando ``quorum_required`` votos
  idênticos são atingidos, com trava ``WHERE decision_status='pending'``
  contra corrida. Consolidação dispara o **webhook do WF-3** no n8n.

Endpoints
=========
=====================================  ======  =================================
/health                                GET     Health check
/requests/<id>/notifications           POST    Gera tokens+HTML por membro (WF-2)
/approval                              GET     Página de votação (?token=...)
/approval/vote                         POST    Registra voto + avalia quórum
/api/pending                           GET     Lista pendências (dashboard)
=====================================  ======  =================================

:Execução: ``gunicorn -w 2 -b 0.0.0.0:5200 approval_service:app``
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import sys
from collections import Counter
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple

import mysql.connector
from mysql.connector import Error as MySQLError, pooling
import requests as http_requests
from flask import Flask, jsonify, request

# ============================================================================
# CONFIG E LOGGING
# ============================================================================

logger = logging.getLogger("approval_service")
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
_fmt = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - [%(funcName)s:%(lineno)d] - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
for _h in (logging.StreamHandler(),):
    _h.setFormatter(_fmt)
    logger.addHandler(_h)
try:
    _fh = logging.FileHandler(os.environ.get("APPROVAL_LOG", "/var/log/approval_service.log"))
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)
except OSError as exc:
    logger.warning("FileHandler indisponível (%s)", exc)

DB_CONFIG = {
    "host": os.environ.get("MYSQL_HOST", "mysql"),
    "port": int(os.environ.get("MYSQL_PORT", "3306")),
    "user": os.environ.get("MYSQL_USER", "email_user"),
    "password": os.environ.get("MYSQL_PASSWORD", ""),
    "database": os.environ.get("MYSQL_DATABASE", "email_management_system"),
    "charset": "utf8mb4",
}
SECRET_KEY = os.environ.get("APPROVAL_SECRET_KEY", "")
BASE_URL = os.environ.get("APPROVAL_BASE_URL", "https://approval.empresa.com")
API_KEY = os.environ.get("APPROVAL_API_KEY", "")
N8N_WF3_WEBHOOK = os.environ.get("N8N_WF3_WEBHOOK", "")

VALID_ACTIONS = ("approved", "rejected", "hold")

app = Flask(__name__)

try:
    _pool = pooling.MySQLConnectionPool(pool_name="approval_pool", pool_size=5, **DB_CONFIG)
except MySQLError as exc:  # pragma: no cover
    logger.critical("Pool MySQL indisponível no boot: %s", exc)
    _pool = None


def _conn():
    """Obtém conexão do pool; levanta ``RuntimeError`` se pool ausente."""
    if _pool is None:
        raise RuntimeError("Pool MySQL não inicializado")
    return _pool.get_connection()


def _log_safe(value: Any) -> str:
    """
    Neutraliza quebras de linha antes de logar dado vindo da requisição
    (evita forjar linhas de log — CodeQL ``py/log-injection``).

    >>> _log_safe("a\\r\\nINFO forjado")
    'aINFO forjado'
    >>> _log_safe(42)
    '42'
    """
    return str(value).replace("\r", "").replace("\n", "")


def _get_param(key: str, default: int) -> int:
    """
    Lê parâmetro inteiro de ``system_parameters`` (Q12).

    :param key: chave do parâmetro.
    :param default: valor em caso de ausência/erro.
    """
    if not isinstance(key, str) or not key:
        raise ValueError("key deve ser str não-vazia")
    try:
        cn = _conn()
        cur = cn.cursor()
        cur.execute("SELECT param_value FROM system_parameters WHERE param_key=%s", (key,))
        row = cur.fetchone()
        cur.close(); cn.close()
        return int(row[0]) if row else default
    except (MySQLError, ValueError, TypeError) as exc:
        logger.warning("Parâmetro %s indisponível (%s); usando default %s", key, exc, default)
        return default


# ============================================================================
# FUNÇÕES PURAS (com doctest)
# ============================================================================

def hash_token(token: str) -> str:
    """
    SHA-256 hex do token (só o hash é persistido).

    :param token: token em claro.
    :raises ValueError: se vazio ou não-str.

    >>> hash_token('abc') == hashlib.sha256(b'abc').hexdigest()
    True
    >>> hash_token('')
    Traceback (most recent call last):
        ...
    ValueError: token deve ser str não-vazia
    """
    if not isinstance(token, str) or not token:
        raise ValueError("token deve ser str não-vazia")
    return hashlib.sha256(token.encode()).hexdigest()


def evaluate_quorum(votes: List[str], quorum_required: int) -> Optional[str]:
    """
    Q9: consolida decisão quando ``quorum_required`` votos IDÊNTICOS
    (``approved`` ou ``rejected``) são atingidos. Votos ``hold`` nunca
    consolidam sozinhos.

    :param votes: lista de ações votadas até agora.
    :param quorum_required: nº de votos idênticos necessários.
    :returns: ação consolidada ou ``None`` se quórum não atingido.
    :raises ValueError: parâmetros inválidos.

    >>> evaluate_quorum(['approved', 'approved'], 2)
    'approved'
    >>> evaluate_quorum(['approved', 'rejected'], 2) is None
    True
    >>> evaluate_quorum(['hold', 'hold', 'hold'], 2) is None
    True
    >>> evaluate_quorum(['rejected', 'hold', 'rejected'], 2)
    'rejected'
    >>> evaluate_quorum([], 2) is None
    True
    >>> evaluate_quorum(['approved'], 0)
    Traceback (most recent call last):
        ...
    ValueError: quorum_required deve ser int >= 1
    """
    if not isinstance(votes, list):
        raise ValueError("votes deve ser list")
    if not isinstance(quorum_required, int) or quorum_required < 1:
        raise ValueError("quorum_required deve ser int >= 1")
    counts = Counter(v for v in votes if v in ("approved", "rejected"))
    for action, n in counts.most_common():
        if n >= quorum_required:
            return action
    return None


def build_vote_page(domain: str, requester: str, subject: str,
                    token: str, member: str, expires_at: str) -> str:
    """
    Página HTML de votação (servida pelo serviço, NÃO enviada por e-mail),
    com POSTs reais — substitui o ``onclick``/``<form>`` morto do e-mail.

    :raises ValueError: se algum parâmetro obrigatório for vazio.
    """
    for label, v in (("domain", domain), ("token", token), ("member", member)):
        if not isinstance(v, str) or not v:
            raise ValueError(f"parâmetro obrigatório vazio: {label}")
    esc = lambda s: html.escape(s or "", quote=True)
    return f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Aprovação de Domínio</title>
<style>
body{{font-family:Arial,sans-serif;background:#f0f2f5;margin:0;padding:20px}}
.card{{max-width:560px;margin:30px auto;background:#fff;border-radius:10px;
box-shadow:0 2px 10px rgba(0,0,0,.1);padding:30px}}
h1{{font-size:20px;color:#333}} .info{{background:#f8f9fb;border-left:4px solid #667eea;
padding:12px;margin:10px 0;border-radius:4px;word-break:break-all}}
.btn{{display:block;width:100%;padding:14px;margin:8px 0;border:none;border-radius:6px;
font-size:16px;font-weight:bold;cursor:pointer;color:#fff}}
.ap{{background:#28a745}} .rj{{background:#dc3545}} .hd{{background:#6c757d}}
input[type=text]{{width:100%;padding:10px;border:1px solid #ccc;border-radius:6px;
box-sizing:border-box;margin:6px 0 14px 0}}
.meta{{color:#888;font-size:12px;margin-top:16px}}
</style></head><body><div class="card">
<h1>🔔 Solicitação de novo domínio</h1>
<div class="info"><strong>Domínio:</strong> {esc(domain)}</div>
<div class="info"><strong>Primeiro remetente:</strong> {esc(requester)}</div>
<div class="info"><strong>Assunto:</strong> {esc(subject)}</div>
<div class="info"><strong>Votando como:</strong> {esc(member)}</div>
<form method="POST" action="/approval/vote">
  <input type="hidden" name="token" value="{esc(token)}">
  <label>Nome da pasta (apelido) — usado se o quórum aprovar:</label>
  <input type="text" name="folder_name" value="{esc(domain.split('.')[0].capitalize())}" maxlength="100">
  <button class="btn ap" name="action" value="approved"
    onclick="return confirm('Confirmar APROVAÇÃO do domínio {esc(domain)}?')">✓ Aprovar</button>
  <button class="btn rj" name="action" value="rejected"
    onclick="return confirm('Confirmar REJEIÇÃO? E-mails futuros irão para quarentena.')">✗ Rejeitar</button>
  <button class="btn hd" name="action" value="hold">⏸ Manter pendente</button>
</form>
<p class="meta">Link válido até {esc(expires_at)}. Voto único por membro;
a decisão consolida por quórum.</p>
</div></body></html>"""


def build_notification_email(domain: str, requester: str, subject: str,
                             vote_url: str, member: str) -> str:
    """
    HTML do e-mail individual: apenas UM link/botão (âncora GET) — nenhum
    form, nenhum JS (GAP-03). Compatível com Gmail/Outlook.

    :raises ValueError: se domain/vote_url/member vazios.
    """
    for label, v in (("domain", domain), ("vote_url", vote_url), ("member", member)):
        if not isinstance(v, str) or not v:
            raise ValueError(f"parâmetro obrigatório vazio: {label}")
    esc = lambda s: html.escape(s or "", quote=True)
    return f"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="UTF-8"></head>
<body style="font-family:Arial,sans-serif;color:#333;margin:0;padding:0;background:#f0f2f5">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr><td align="center" style="padding:24px">
<table role="presentation" width="560" cellpadding="0" cellspacing="0"
 style="background:#fff;border-radius:10px;overflow:hidden">
<tr><td style="background:#667eea;color:#fff;padding:20px;text-align:center">
<h1 style="margin:0;font-size:20px">🔔 Ação requerida: novo domínio</h1></td></tr>
<tr><td style="padding:24px">
<p>Olá <strong>{esc(member)}</strong>,</p>
<p>A caixa central recebeu e-mails de um domínio sem pasta configurada:</p>
<table width="100%" style="background:#f8f9fb;border-left:4px solid #667eea;margin:12px 0">
<tr><td style="padding:12px">
<strong>Domínio:</strong> {esc(domain)}<br>
<strong>Remetente:</strong> {esc(requester)}<br>
<strong>Assunto:</strong> {esc(subject)}
</td></tr></table>
<p>Seu voto é individual e a decisão consolida por <strong>quórum</strong>.</p>
<table role="presentation" cellpadding="0" cellspacing="0" align="center" style="margin:18px auto">
<tr><td style="background:#667eea;border-radius:6px">
<a href="{esc(vote_url)}"
 style="display:inline-block;padding:14px 32px;color:#fff;text-decoration:none;font-weight:bold">
 Abrir página de votação</a></td></tr></table>
<p style="color:#888;font-size:12px">O link é pessoal e expira automaticamente.
Nenhuma ação é tomada só por abrir o link — a decisão exige confirmação na página.</p>
</td></tr></table></td></tr></table></body></html>"""


# ============================================================================
# AUTENTICAÇÃO PARA ENDPOINTS DE MÁQUINA
# ============================================================================

def require_api_key(f):
    """Protege endpoints chamados pelo n8n (não os de humano)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        provided = request.headers.get("X-Api-Key", "")
        if not API_KEY or not hmac.compare_digest(provided, API_KEY):
            logger.warning("API key inválida de %s em %s",
                           _log_safe(request.remote_addr), _log_safe(request.path))
            return jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


# ============================================================================
# ROTAS
# ============================================================================

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "healthy", "ts": datetime.utcnow().isoformat()}), 200


@app.route("/requests/<int:request_id>/notifications", methods=["POST"])
@require_api_key
def build_notifications(request_id: int):
    """
    Chamado pelo WF-2 (primeira notificação e lembretes Q7).

    Gera 1 token por membro do grupo (upsert: lembrete reaproveita/renova o
    token não usado) e devolve a lista de e-mails prontos para o n8n enviar:

    ``{"emails": [{"to": ..., "subject": ..., "html": ...}, ...]}``
    """
    try:
        cn = _conn()
        cur = cn.cursor(dictionary=True)
        cur.execute(
            "SELECT p.*, g.members, g.quorum_required FROM pending_domain_requests p "
            "JOIN approval_groups g ON g.id = COALESCE(p.approval_group_id, "
            " (SELECT id FROM approval_groups WHERE is_active=TRUE ORDER BY id LIMIT 1)) "
            "WHERE p.id=%s", (request_id,))
        req = cur.fetchone()
        if req is None:
            cur.close(); cn.close()
            return jsonify({"error": "solicitação não encontrada"}), 404
        if req["decision_status"] != "pending":
            cur.close(); cn.close()
            return jsonify({"error": "solicitação já decidida", "emails": []}), 409

        members = json.loads(req["members"]) if isinstance(req["members"], str) else req["members"]
        if not isinstance(members, list) or not members:
            cur.close(); cn.close()
            return jsonify({"error": "grupo sem membros"}), 500

        ttl_h = _get_param("token_ttl_hours", 72)
        expires = datetime.now() + timedelta(hours=ttl_h)
        emails: List[Dict[str, str]] = []

        for member in members:
            if not isinstance(member, str) or "@" not in member:
                logger.warning("Membro inválido ignorado: %r", member)
                continue
            token = secrets.token_urlsafe(32)
            cur.execute(
                "INSERT INTO approval_tokens "
                "(pending_request_id, responder_email, token_hash, expires_at) "
                "VALUES (%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE token_hash=IF(used_at IS NULL, VALUES(token_hash), token_hash), "
                "expires_at=IF(used_at IS NULL, VALUES(expires_at), expires_at)",
                (request_id, member, hash_token(token), expires))
            vote_url = f"{BASE_URL}/approval?token={token}"
            emails.append({
                "to": member,
                "subject": f"[AÇÃO REQUERIDA] Novo domínio: {req['domain_name']}",
                "html": build_notification_email(
                    req["domain_name"], req["first_sender_email"] or "-",
                    (req["first_subject"] or "-")[:200], vote_url, member),
            })

        cur.execute(
            "UPDATE pending_domain_requests SET notification_sent=TRUE, "
            "notification_sent_date=NOW(), reminder_count=reminder_count+"
            "IF(notification_sent, 1, 0) WHERE id=%s", (request_id,))
        cn.commit()
        cur.close(); cn.close()
        logger.info("Notificações geradas: request=%s membros=%d", _log_safe(request_id), len(emails))
        return jsonify({"emails": emails, "count": len(emails)}), 200
    except (MySQLError, json.JSONDecodeError, ValueError) as exc:
        logger.error("Erro em notifications: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


@app.route("/approval", methods=["GET"])
def vote_page():
    """
    GET do link do e-mail: apenas RENDERIZA a página (GAP-04 — scanner que
    abrir o link não causa efeito algum).
    """
    token = request.args.get("token", "")
    if not token or len(token) > 128:
        return "<h1>Link inválido</h1>", 400
    try:
        cn = _conn()
        cur = cn.cursor(dictionary=True)
        cur.execute(
            "SELECT t.*, p.domain_name, p.first_sender_email, p.first_subject, "
            "p.decision_status FROM approval_tokens t "
            "JOIN pending_domain_requests p ON p.id=t.pending_request_id "
            "WHERE t.token_hash=%s", (hash_token(token),))
        row = cur.fetchone()
        cur.close(); cn.close()
        if row is None:
            return "<h1>Link inválido ou revogado</h1>", 404
        if row["used_at"] is not None:
            return "<h1>Você já votou nesta solicitação. Obrigado!</h1>", 200
        if row["expires_at"] < datetime.now():
            return "<h1>Link expirado. Aguarde o próximo lembrete.</h1>", 410
        if row["decision_status"] != "pending":
            return f"<h1>Solicitação já decidida: {html.escape(str(row['decision_status']))}</h1>", 200
        return build_vote_page(
            row["domain_name"], row["first_sender_email"] or "-",
            (row["first_subject"] or "-")[:200], token,
            row["responder_email"], row["expires_at"].strftime("%d/%m/%Y %H:%M")), 200
    except (MySQLError, ValueError) as exc:
        logger.error("Erro em vote_page: %s", exc, exc_info=True)
        return "<h1>Erro interno</h1>", 500


@app.route("/approval/vote", methods=["POST"])
def register_vote():
    """
    POST da página: registra o voto, avalia quórum (Q9) e, se consolidar,
    trava a decisão e dispara o WF-3 (GAP-08).
    """
    token = request.form.get("token", "")
    action = request.form.get("action", "")
    folder_name = (request.form.get("folder_name") or "").strip()[:100]
    if not token or action not in VALID_ACTIONS:
        return "<h1>Requisição inválida</h1>", 400
    try:
        cn = _conn()
        cur = cn.cursor(dictionary=True)
        cur.execute(
            "SELECT t.*, p.domain_name, p.decision_status, p.approval_group_id "
            "FROM approval_tokens t JOIN pending_domain_requests p "
            "ON p.id=t.pending_request_id WHERE t.token_hash=%s FOR UPDATE",
            (hash_token(token),))
        row = cur.fetchone()
        if row is None or row["used_at"] is not None or row["expires_at"] < datetime.now():
            cn.rollback(); cur.close(); cn.close()
            return "<h1>Link inválido, usado ou expirado</h1>", 410
        if row["decision_status"] != "pending":
            cn.rollback(); cur.close(); cn.close()
            return f"<h1>Solicitação já decidida: {html.escape(str(row['decision_status']))}</h1>", 200

        req_id, member = row["pending_request_id"], row["responder_email"]
        cur.execute(
            "INSERT INTO approval_responses "
            "(pending_request_id, responder_email, action, folder_name, source_ip, user_agent) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (req_id, member, action, folder_name or None,
             request.headers.get("X-Forwarded-For", request.remote_addr)[:45],
             (request.headers.get("User-Agent") or "")[:512]))
        cur.execute("UPDATE approval_tokens SET used_at=NOW() WHERE id=%s", (row["id"],))

        # Avaliar quórum
        cur.execute("SELECT action, folder_name FROM approval_responses "
                    "WHERE pending_request_id=%s", (req_id,))
        votes = cur.fetchall()
        cur.execute("SELECT quorum_required FROM approval_groups WHERE id="
                    "COALESCE(%s,(SELECT id FROM approval_groups WHERE is_active=TRUE "
                    "ORDER BY id LIMIT 1))", (row["approval_group_id"],))
        qrow = cur.fetchone()
        quorum = int(qrow["quorum_required"]) if qrow else _get_param("quorum_default", 2)

        decision = evaluate_quorum([v["action"] for v in votes], quorum)
        consolidated = False
        if decision is not None:
            final_folder = next(
                (v["folder_name"] for v in votes
                 if v["action"] == "approved" and v["folder_name"]),
                row["domain_name"].split(".")[0].capitalize())
            cur.execute(
                "UPDATE pending_domain_requests SET decision_status=%s, "
                "decision_folder_name=%s, decided_date=NOW() "
                "WHERE id=%s AND decision_status='pending'",
                (decision, final_folder if decision == "approved" else None, req_id))
            consolidated = cur.rowcount == 1  # trava de corrida (GAP-15)
        cn.commit()
        cur.close(); cn.close()

        if consolidated:
            _trigger_wf3(req_id, row["domain_name"], decision)
            msg = (f"Quórum atingido: domínio <strong>{html.escape(row['domain_name'])}</strong>"
                   f" → {html.escape(decision)}.")
        elif decision is not None:
            msg = "Decisão já consolidada por outro voto simultâneo."
        else:
            msg = f"Voto registrado ({html.escape(action)}). Aguardando quórum de {quorum}."
        logger.info("Voto: req=%s membro=%s ação=%s consolidado=%s",
                    _log_safe(req_id), _log_safe(member), _log_safe(action), consolidated)
        return (f"<html><body style='font-family:Arial;padding:40px;text-align:center'>"
                f"<h1>✅ Voto registrado</h1><p>{msg}</p></body></html>"), 200
    except MySQLError as exc:
        if getattr(exc, "errno", 0) == 1062:  # voto duplicado
            return "<h1>Você já votou nesta solicitação.</h1>", 409
        logger.error("Erro em register_vote: %s", exc, exc_info=True)
        return "<h1>Erro interno</h1>", 500
    except Exception as exc:
        logger.error("Erro inesperado em register_vote: %s", exc, exc_info=True)
        return "<h1>Erro interno</h1>", 500


def _trigger_wf3(request_id: int, domain: str, decision: str) -> None:
    """
    Dispara o webhook do WF-3 no n8n (GAP-08: fechar o ciclo). Falha aqui
    não perde a decisão — o WF-3 também tem polling de segurança
    (``decision_status != 'pending' AND applied = FALSE``).
    """
    if not N8N_WF3_WEBHOOK:
        logger.warning("N8N_WF3_WEBHOOK não configurado; WF-3 dependerá do polling")
        return
    try:
        r = http_requests.post(
            N8N_WF3_WEBHOOK, timeout=10,
            json={"request_id": request_id, "domain": domain, "decision": decision},
            headers={"X-Api-Key": API_KEY})
        logger.info("WF-3 disparado: %s -> HTTP %s", domain, r.status_code)
    except http_requests.RequestException as exc:
        logger.error("Falha ao disparar WF-3 (polling cobrirá): %s", exc)


@app.route("/api/pending", methods=["GET"])
@require_api_key
def api_pending():
    """Lista pendências com contagem de votos (dashboard/Grafana)."""
    try:
        cn = _conn()
        cur = cn.cursor(dictionary=True)
        cur.execute(
            "SELECT p.id, p.domain_name, p.request_count, p.created_date, "
            "p.reminder_count, COUNT(r.id) AS votes "
            "FROM pending_domain_requests p "
            "LEFT JOIN approval_responses r ON r.pending_request_id=p.id "
            "WHERE p.decision_status='pending' GROUP BY p.id ORDER BY p.created_date")
        rows = cur.fetchall()
        cur.close(); cn.close()
        return jsonify({"count": len(rows), "pending": rows}), 200
    except MySQLError as exc:
        logger.error("Erro em api_pending: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


@app.errorhandler(404)
def not_found(_e):
    return jsonify({"error": "rota não encontrada"}), 404


if __name__ == "__main__":
    import doctest
    failures, _ = doctest.testmod(verbose=False)
    if failures:
        sys.exit(1)
    app.run(host="0.0.0.0", port=5200, debug=False)
