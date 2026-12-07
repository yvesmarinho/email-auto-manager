#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
imap-agent — Microserviço HTTP de operações IMAP para o pipeline n8n.

Resolve o GAP-13 (n8n core não move mensagens em IMAP genérico) expondo
as operações necessárias via HTTP para os nós *HTTP Request* nativos:

===========================  ======  ==========================================
Endpoint                     Método  Função
===========================  ======  ==========================================
/health                      GET     Health check
/folders                     GET     LIST de pastas (WF-1 sync)
/folders/create              POST    Cria pasta (WF-3 pós-decisão)
/messages/fetch              POST    Busca e parseia mensagens de uma pasta
/messages/move               POST    Move mensagem (UID) entre pastas
/messages/move-by-domain     POST    Move retroativo por domínio (WF-3)
/quarantine/purge            POST    Purge da quarentena > N dias (Q12/WF-4)
===========================  ======  ==========================================

A normalização de domínio (Q11, suffix-match via eTLD+1) é feita AQUI,
com ``tldextract`` (trata ``.com.br``, ``.gov.br`` etc. corretamente).

:Autenticação: header ``X-Api-Key`` comparado em tempo constante.
:Execução:     ``gunicorn -w 2 -b 0.0.0.0:5100 imap_service:app``

.. doctest desativado para funções de rede; ativo nas funções puras.
"""

from __future__ import annotations

import email
import email.header
import email.utils
import hashlib
import hmac
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, jsonify, request

try:
    from imapclient import IMAPClient
except ImportError:  # pragma: no cover
    print("Dependência ausente: pip install imapclient", file=sys.stderr)
    raise

try:
    import tldextract
    _TLD = tldextract.TLDExtract(suffix_list_urls=())  # offline: snapshot embutido
except ImportError:  # pragma: no cover
    _TLD = None

# ============================================================================
# CONFIGURAÇÃO E LOGGING
# ============================================================================

LOG_FILE = os.environ.get("IMAP_AGENT_LOG", "/var/log/imap_agent.log")

logger = logging.getLogger("imap_agent")
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
_fmt = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - [%(funcName)s:%(lineno)d] - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
for _h in (logging.StreamHandler(),):
    _h.setFormatter(_fmt)
    logger.addHandler(_h)
try:
    _fh = logging.FileHandler(LOG_FILE)
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)
except OSError as exc:  # container sem /var/log gravável não pode derrubar o serviço
    logger.warning("FileHandler indisponível (%s); logando apenas em stdout", exc)

IMAP_HOST = os.environ.get("IMAP_HOST", "")
IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
IMAP_USER = os.environ.get("IMAP_USER", "")
IMAP_PASSWORD = os.environ.get("IMAP_PASSWORD", "")
API_KEY = os.environ.get("IMAP_AGENT_API_KEY", "")

app = Flask(__name__)

# Fallback mínimo de sufixos compostos caso tldextract não esteja instalado.
_FALLBACK_2LD = {
    "com.br", "net.br", "org.br", "gov.br", "edu.br", "mil.br",
    "co.uk", "org.uk", "com.au", "com.mx", "com.ar", "com.pt",
}


# ============================================================================
# FUNÇÕES PURAS (com doctest)
# ============================================================================

def normalize_domain(full_domain: str) -> str:
    """
    Normaliza um domínio para sua forma registrável (eTLD+1) — Q11.

    :param full_domain: domínio completo, ex.: ``mail.google.com``.
    :type full_domain: str
    :returns: domínio registrável em minúsculas.
    :rtype: str
    :raises ValueError: se ``full_domain`` for vazio ou não for ``str``.

    >>> normalize_domain('mail.google.com')
    'google.com'
    >>> normalize_domain('nfe.fazenda.sp.gov.br') in ('sp.gov.br', 'fazenda.sp.gov.br')
    True
    >>> normalize_domain('empresa.com.br')
    'empresa.com.br'
    >>> normalize_domain('localhost')
    'localhost'
    >>> normalize_domain('')
    Traceback (most recent call last):
        ...
    ValueError: full_domain deve ser str não-vazia
    """
    if not isinstance(full_domain, str) or not full_domain.strip():
        raise ValueError("full_domain deve ser str não-vazia")
    dom = full_domain.strip().lower().rstrip(".")
    if _TLD is not None:
        ext = _TLD(dom)
        if ext.domain and ext.suffix:
            return f"{ext.domain}.{ext.suffix}"
        return dom
    # Fallback sem tldextract
    parts = dom.split(".")
    if len(parts) <= 2:
        return dom
    last2, last3 = ".".join(parts[-2:]), ".".join(parts[-3:])
    if ".".join(parts[-2:]) in _FALLBACK_2LD or ".".join(parts[-3:-1]) in _FALLBACK_2LD:
        return last3
    return last2


def extract_sender(from_header: str) -> Tuple[str, str, str]:
    """
    Extrai (email, domínio_completo, domínio_registrável) do header ``From``.

    :param from_header: valor bruto do header From.
    :type from_header: str
    :returns: tupla ``(sender_email, domain_full, domain_registrable)``;
              strings vazias quando não parseável.
    :rtype: Tuple[str, str, str]
    :raises ValueError: se ``from_header`` não for ``str``.

    >>> extract_sender('Fulano <fulano@mail.exemplo.com.br>')
    ('fulano@mail.exemplo.com.br', 'mail.exemplo.com.br', 'exemplo.com.br')
    >>> extract_sender('sem-email-aqui')
    ('', '', '')
    """
    if not isinstance(from_header, str):
        raise ValueError("from_header deve ser str")
    _, addr = email.utils.parseaddr(from_header)
    addr = addr.strip().lower()
    m = re.match(r"^[^@\s]+@([^@\s]+)$", addr)
    if not m:
        return "", "", ""
    full = m.group(1)
    try:
        reg = normalize_domain(full)
    except ValueError:
        reg = full
    return addr, full, reg


def decode_mime_header(raw: Optional[str]) -> str:
    """
    Decodifica header MIME (RFC 2047) para texto UTF-8 plano.

    :param raw: header cru (pode ser ``None``).
    :type raw: Optional[str]
    :returns: texto decodificado ('' se ``None``).
    :rtype: str

    >>> decode_mime_header('=?utf-8?B?Q29icmFuw6dh?=')
    'Cobrança'
    >>> decode_mime_header(None)
    ''
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raw = str(raw)
    out: List[str] = []
    try:
        for part, enc in email.header.decode_header(raw):
            if isinstance(part, bytes):
                out.append(part.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(part)
    except Exception as exc:  # header malformado não pode derrubar o pipeline
        logger.warning("Falha ao decodificar header %r: %s", raw[:80], exc)
        return raw
    return "".join(out)


def validate_folder_name(name: str) -> str:
    """
    Sanitiza nome de pasta vindo de decisão humana (GAP-25).

    Remove caracteres de controle e separadores IMAP perigosos, limita a 100.

    :param name: nome proposto.
    :type name: str
    :returns: nome sanitizado.
    :rtype: str
    :raises ValueError: se após sanitizar restar string vazia.

    >>> validate_folder_name('  Google / Alerts  ')
    'Google - Alerts'
    >>> validate_folder_name('///')
    Traceback (most recent call last):
        ...
    ValueError: nome de pasta inválido após sanitização
    """
    if not isinstance(name, str):
        raise ValueError("name deve ser str")
    clean = re.sub(r"[\x00-\x1f\x7f]", "", name)
    clean = clean.replace("/", " - ").replace("\\", " - ").replace('"', "'")
    clean = re.sub(r"\s+", " ", clean).strip()[:100]
    clean = clean.strip(" -")
    if not clean:
        raise ValueError("nome de pasta inválido após sanitização")
    return clean


# ============================================================================
# CLIENTE IMAP
# ============================================================================

class ImapSession:
    """
    Context manager de sessão IMAP com validação e logging.

    :param host: servidor IMAP.
    :param port: porta (SSL implícito).
    :param user: usuário.
    :param password: senha.
    :raises ValueError: se qualquer parâmetro obrigatório estiver vazio.
    """

    def __init__(self, host: str, port: int, user: str, password: str) -> None:
        for label, val in (("host", host), ("user", user), ("password", password)):
            if not isinstance(val, str) or not val:
                raise ValueError(f"Parâmetro IMAP obrigatório vazio: {label}")
        if not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError("port inválida")
        self.host, self.port, self.user, self.password = host, port, user, password
        self.client: Optional[IMAPClient] = None

    def __enter__(self) -> IMAPClient:
        logger.debug("Conectando IMAP %s:%s", self.host, self.port)
        self.client = IMAPClient(self.host, port=self.port, ssl=True, timeout=30)
        self.client.login(self.user, self.password)
        return self.client

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.client is not None:
            try:
                self.client.logout()
            except Exception as e:  # logout falho não mascara a exceção original
                logger.warning("Logout IMAP falhou: %s", e)


def _session() -> ImapSession:
    """Fábrica de sessão a partir das variáveis de ambiente."""
    return ImapSession(IMAP_HOST, IMAP_PORT, IMAP_USER, IMAP_PASSWORD)


# ============================================================================
# AUTENTICAÇÃO E HELPERS HTTP
# ============================================================================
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


def require_api_key(f):
    """Decorator: valida ``X-Api-Key`` em tempo constante."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        provided = request.headers.get("X-Api-Key", "")
        if not API_KEY or not hmac.compare_digest(provided, API_KEY):
            logger.warning("API key inválida de %s em %s",
                           _log_safe(request.remote_addr), _log_safe(request.path))
            return jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


def _json_body(required: List[str]) -> Tuple[Optional[Dict], Optional[Tuple]]:
    """
    Valida corpo JSON e presença/tipo dos campos obrigatórios.

    :param required: lista de chaves obrigatórias (todas ``str`` não-vazias,
                     exceto quando o nome termina em ``_int``).
    :returns: ``(data, None)`` em sucesso ou ``(None, (response, code))``.
    """
    if not request.is_json:
        return None, (jsonify({"error": "Content-Type deve ser application/json"}), 400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({"error": "corpo JSON inválido"}), 400)
    for key in required:
        if key not in data:
            return None, (jsonify({"error": f"campo obrigatório ausente: {key}"}), 400)
        val = data[key]
        if key.endswith("_int"):
            if not isinstance(val, int) or val < 0:
                return None, (jsonify({"error": f"{key} deve ser int >= 0"}), 400)
        elif not isinstance(val, str) or not val.strip():
            return None, (jsonify({"error": f"{key} deve ser str não-vazia"}), 400)
    return data, None


# ============================================================================
# ROTAS
# ============================================================================

@app.route("/health", methods=["GET"])
def health():
    """Health check (sem tocar no IMAP para não gerar carga)."""
    return jsonify({"status": "healthy", "ts": datetime.now(timezone.utc).isoformat()}), 200


@app.route("/folders", methods=["GET"])
@require_api_key
def list_folders():
    """
    Lista pastas IMAP para o WF-1 sync.

    :returns: ``{"folders": [{"path": str, "name": str}], "count": int}``
    """
    try:
        with _session() as c:
            raw = c.list_folders()
        folders = []
        for _flags, delim, path in raw:
            path_s = path.decode() if isinstance(path, bytes) else str(path)
            delim_s = (delim.decode() if isinstance(delim, bytes) else delim) or "/"
            folders.append({"path": path_s, "name": path_s.split(delim_s)[-1]})
        logger.info("LIST retornou %d pastas", len(folders))
        return jsonify({"folders": folders, "count": len(folders)}), 200
    except Exception as exc:
        logger.error("Erro em /folders: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


@app.route("/folders/create", methods=["POST"])
@require_api_key
def create_folder():
    """
    Cria pasta (WF-3). Idempotente: pasta existente não é erro.

    Body: ``{"folder_path": "NomeDaPasta"}``
    """
    data, err = _json_body(["folder_path"])
    if err:
        return err
    try:
        folder = validate_folder_name(data["folder_path"])
        with _session() as c:
            if c.folder_exists(folder):
                logger.info("Pasta já existe: %s", _log_safe(folder))
                return jsonify({"created": False, "exists": True, "folder": folder}), 200
            c.create_folder(folder)
            try:
                c.subscribe_folder(folder)
            except Exception as e:
                logger.warning("subscribe_folder falhou (não fatal): %s", e)
        logger.info("Pasta criada: %s", _log_safe(folder))
        return jsonify({"created": True, "exists": False, "folder": folder}), 201
    except ValueError as exc:
        logger.warning("Nome de pasta rejeitado: %s", _log_safe(exc))
        return jsonify({"error": "nome de pasta inválido"}), 400
    except Exception as exc:
        logger.error("Erro em /folders/create: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


@app.route("/messages/fetch", methods=["POST"])
@require_api_key
def fetch_messages():
    """
    Busca e parseia mensagens de uma pasta (WF-2 Stage 0 usa o resultado).

    Body: ``{"folder": "INBOX", "limit_int": 100, "unseen_only": bool}``

    :returns: lista de mensagens com ``uid, message_id, sender_email,
              sender_domain_full, sender_domain (registrável), subject,
              received_date, body_text`` (truncado a 20 kB p/ classificação).
    """
    data, err = _json_body(["folder", "limit_int"])
    if err:
        return err
    unseen_only = bool(data.get("unseen_only", False))
    limit = min(int(data["limit_int"]) or 100, 500)
    try:
        messages: List[Dict[str, Any]] = []
        with _session() as c:
            c.select_folder(data["folder"], readonly=False)
            criteria = ["UNSEEN"] if unseen_only else ["ALL"]
            uids = c.search(criteria)
            uids = uids[-limit:]  # mais recentes
            if uids:
                fetched = c.fetch(uids, ["RFC822", "INTERNALDATE"])
                for uid in uids:
                    try:
                        raw = fetched[uid][b"RFC822"]
                        msg = email.message_from_bytes(raw)
                        sender, dom_full, dom_reg = extract_sender(msg.get("From", ""))
                        body = _extract_text_body(msg)[:20000]
                        internal = fetched[uid].get(b"INTERNALDATE")
                        messages.append({
                            "uid": int(uid),
                            "message_id": (msg.get("Message-ID") or f"<gen-{uid}-{hashlib.sha1(raw[:512]).hexdigest()[:16]}>").strip()[:255],
                            "sender_email": sender,
                            "sender_domain_full": dom_full,
                            "sender_domain": dom_reg,
                            "subject": decode_mime_header(msg.get("Subject", ""))[:2000],
                            "received_date": internal.isoformat() if isinstance(internal, datetime) else None,
                            "body_text": body,
                        })
                    except Exception as exc:  # 1 e-mail podre não derruba o lote
                        logger.error("Falha ao parsear UID %s: %s", uid, exc)
        logger.info("fetch %s: %d mensagens", _log_safe(data["folder"]), len(messages))
        return jsonify({"messages": messages, "count": len(messages)}), 200
    except Exception as exc:
        logger.error("Erro em /messages/fetch: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


def _extract_text_body(msg: email.message.Message) -> str:
    """
    Extrai corpo texto de uma mensagem (text/plain, fallback text/html sem tags).

    :param msg: mensagem parseada.
    :returns: corpo em texto plano.
    """
    if not isinstance(msg, email.message.Message):
        raise ValueError("msg deve ser email.message.Message")
    parts: List[str] = []
    html_fallback: List[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart":
            continue
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
        except Exception:
            continue
        if ctype == "text/plain":
            parts.append(text)
        elif ctype == "text/html":
            html_fallback.append(re.sub(r"<[^>]+>", " ", text))
    return "\n".join(parts) if parts else "\n".join(html_fallback)


@app.route("/messages/move", methods=["POST"])
@require_api_key
def move_message():
    """
    Move mensagem por UID (WF-2). Body:
    ``{"folder": "INBOX", "uid_int": 123, "target_folder": "_Quarentena"}``
    """
    data, err = _json_body(["folder", "target_folder", "uid_int"])
    if err:
        return err
    try:
        with _session() as c:
            target = data["target_folder"]
            if not c.folder_exists(target):
                c.create_folder(target)
                logger.info("Pasta destino criada on-the-fly: %s", _log_safe(target))
            c.select_folder(data["folder"], readonly=False)
            uid = [int(data["uid_int"])]
            if c.has_capability("MOVE"):
                c.move(uid, target)
            else:  # fallback COPY+DELETE+EXPUNGE
                c.copy(uid, target)
                c.delete_messages(uid)
                c.expunge()
        logger.info("UID %s: %s -> %s",
                    _log_safe(data["uid_int"]), _log_safe(data["folder"]), _log_safe(target))
        return jsonify({"moved": True, "uid": data["uid_int"], "target": target}), 200
    except Exception as exc:
        logger.error("Erro em /messages/move: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno", "moved": False}), 500


@app.route("/messages/move-by-domain", methods=["POST"])
@require_api_key
def move_by_domain():
    """
    Move retroativo (WF-3, GAP-08): todas as mensagens de ``source_folder``
    cujo remetente normaliza para ``domain`` vão para ``target_folder``.

    Body: ``{"source_folder": "_Triagem/Pendente", "domain": "acme.com",
             "target_folder": "Acme"}``
    """
    data, err = _json_body(["source_folder", "domain", "target_folder"])
    if err:
        return err
    domain = data["domain"].strip().lower()
    moved, errors = 0, 0
    try:
        with _session() as c:
            if not c.folder_exists(data["target_folder"]):
                c.create_folder(data["target_folder"])
            c.select_folder(data["source_folder"], readonly=False)
            uids = c.search(["ALL"])
            if uids:
                fetched = c.fetch(uids, ["ENVELOPE"])
                to_move: List[int] = []
                for uid in uids:
                    try:
                        env = fetched[uid][b"ENVELOPE"]
                        if not env.from_:
                            continue
                        addr = env.from_[0]
                        host = (addr.host or b"").decode(errors="replace").lower()
                        if host and normalize_domain(host) == domain:
                            to_move.append(uid)
                    except Exception as exc:
                        errors += 1
                        logger.error("Envelope UID %s falhou: %s", uid, exc)
                if to_move:
                    if c.has_capability("MOVE"):
                        c.move(to_move, data["target_folder"])
                    else:
                        c.copy(to_move, data["target_folder"])
                        c.delete_messages(to_move)
                        c.expunge()
                    moved = len(to_move)
        logger.info("move-by-domain %s: %d movidos, %d erros", _log_safe(domain), moved, errors)
        return jsonify({"moved": moved, "errors": errors}), 200
    except Exception as exc:
        logger.error("Erro em /messages/move-by-domain: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


@app.route("/quarantine/purge", methods=["POST"])
@require_api_key
def purge_quarantine():
    """
    Q12/WF-4: expunge definitivo de mensagens da quarentena com mais de
    ``days_int`` dias. O valor vem do parâmetro no MySQL (o n8n lê e envia).

    Body: ``{"folder": "_Quarentena", "days_int": 30}``
    """
    data, err = _json_body(["folder", "days_int"])
    if err:
        return err
    days = int(data["days_int"])
    if days < 1:
        return jsonify({"error": "days_int deve ser >= 1 (proteção contra purge total)"}), 400
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date()
    try:
        with _session() as c:
            if not c.folder_exists(data["folder"]):
                return jsonify({"purged": 0, "note": "pasta inexistente"}), 200
            c.select_folder(data["folder"], readonly=False)
            uids = c.search(["BEFORE", cutoff])
            if uids:
                c.delete_messages(uids)
                c.expunge()
        logger.info("Purge quarentena: %d mensagens (> %s dias)", len(uids), _log_safe(days))
        return jsonify({"purged": len(uids), "cutoff": cutoff.isoformat()}), 200
    except Exception as exc:
        logger.error("Erro em /quarantine/purge: %s", exc, exc_info=True)
        return jsonify({"error": "erro interno"}), 500


@app.errorhandler(404)
def not_found(_e):
    return jsonify({"error": "rota não encontrada"}), 404


@app.errorhandler(500)
def internal(_e):
    return jsonify({"error": "erro interno"}), 500


if __name__ == "__main__":
    import doctest
    failures, _ = doctest.testmod(verbose=False)
    if failures:
        sys.exit(1)
    logger.info("imap-agent em modo dev (produção: gunicorn)")
    app.run(host="0.0.0.0", port=5100, debug=False)
