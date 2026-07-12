#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
learning_scan — Bootstrap da base vazia (GAP-01) e aprendizado (Q1 + Q3).

Executa DUAS varreduras sobre a caixa REAL (fonte de verdade da spec):

1. **Mapeamento reverso (Q1)** — como as pastas são *apelidos*, o script lê
   os e-mails dentro de cada pasta existente, extrai os domínios registráveis
   dos remetentes e grava propostas em ``domain_mapping_suggestions``.
   Propostas com ``email_count >= mapping_auto_confirm_min_emails`` (parâmetro
   Q12) são auto-confirmadas em ``domains_configuration``; as demais aguardam
   revisão humana (``status='suggested'``).

2. **Padrões de cobrança (Q3)** — para os fornecedores-chave (Cloudflare,
   Contabo, Dasoft, Github, HostingNow, Idrive, Microsoft, OpenAI, Supabase,
   Whatsapp) coleta os assuntos que contêm termos de cobrança e grava
   sugestões de regra em ``email_rule_suggestions`` (você promove as boas
   para ``email_rules`` com um UPDATE/INSERT).

Uso::

    python3 learning_scan.py --mode all        # ambos
    python3 learning_scan.py --mode mapping    # só Q1
    python3 learning_scan.py --mode billing    # só Q3
    python3 learning_scan.py --dry-run         # não grava no banco

Idempotente: usa ``ON DUPLICATE KEY UPDATE``; reexecutar apenas atualiza
contagens. Pode ser agendado no Airflow.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import mysql.connector
from mysql.connector import Error as MySQLError

# Reaproveita as funções puras (mesma imagem/venv dos serviços)
from imap_service import ImapSession, decode_mime_header, extract_sender, normalize_domain

logger = logging.getLogger("learning_scan")
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
_fmt = logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - [%(funcName)s:%(lineno)d] - %(message)s")
for _h in (logging.StreamHandler(), ):
    _h.setFormatter(_fmt)
    logger.addHandler(_h)
try:
    _fh = logging.FileHandler(os.environ.get("LEARNING_LOG", "learning_scan.log"))
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)
except OSError as exc:
    logger.warning("FileHandler indisponível: %s", exc)

# Q3: fornecedores e termos de cobrança
SUPPLIERS: Dict[str, List[str]] = {
    "cloudflare": ["cloudflare.com"],
    "contabo":    ["contabo.com", "contabo.de"],
    "dasoft":     ["dasoft.com.br"],
    "github":     ["github.com"],
    "hostingnow": ["hostingnow.com.br", "hostingnow.com"],
    "idrive":     ["idrive.com"],
    "microsoft":  ["microsoft.com"],
    "openai":     ["openai.com"],
    "supabase":   ["supabase.io", "supabase.com"],
    "whatsapp":   ["whatsapp.com", "facebookmail.com"],
}
BILLING_TERMS = [
    "invoice", "receipt", "payment", "billing", "fatura", "boleto",
    "cobrança", "nota fiscal", "renewal", "subscription", "charge", "due",
]
SYSTEM_FOLDER_PREFIXES = ("INBOX", "_", "[Gmail]", "Sent", "Drafts", "Trash",
                          "Junk", "Spam", "Enviados", "Rascunhos", "Lixeira")


def _validate_str(value: Any, name: str) -> str:
    """
    Valida que ``value`` é str não-vazia.

    :raises ValueError: caso contrário.

    >>> _validate_str('x', 'p')
    'x'
    >>> _validate_str('', 'p')
    Traceback (most recent call last):
        ...
    ValueError: p deve ser str não-vazia
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} deve ser str não-vazia")
    return value


def is_billing_subject(subject: str) -> bool:
    """
    Verifica se um assunto contém termo de cobrança (Q3).

    >>> is_billing_subject('Your invoice from Cloudflare')
    True
    >>> is_billing_subject('Boleto disponível')
    True
    >>> is_billing_subject('Weekly digest')
    False
    >>> is_billing_subject('')
    False
    """
    if not isinstance(subject, str) or not subject:
        return False
    low = subject.lower()
    return any(t in low for t in BILLING_TERMS)


class LearningScanner:
    """
    Orquestra as varreduras de bootstrap.

    :param db_config: dict com host/user/password/database (todos obrigatórios).
    :param imap_config: dict com host/port/user/password.
    :param dry_run: se True, não grava no banco (apenas loga).
    :raises ValueError: configuração incompleta.
    """

    def __init__(self, db_config: Dict[str, Any], imap_config: Dict[str, Any],
                 dry_run: bool = False) -> None:
        if not isinstance(db_config, dict) or not isinstance(imap_config, dict):
            raise ValueError("db_config e imap_config devem ser dict")
        for k in ("host", "user", "password", "database"):
            _validate_str(str(db_config.get(k, "")), f"db_config.{k}")
        for k in ("host", "user", "password"):
            _validate_str(str(imap_config.get(k, "")), f"imap_config.{k}")
        self.db_config = db_config
        self.imap = imap_config
        self.dry_run = bool(dry_run)
        self._cn: Optional[mysql.connector.MySQLConnection] = None

    # ------------------------------------------------------------------ DB
    def _db(self) -> mysql.connector.MySQLConnection:
        try:
            if self._cn is None or not self._cn.is_connected():
                self._cn = mysql.connector.connect(charset="utf8mb4", **self.db_config)
            return self._cn
        except MySQLError as exc:
            logger.critical("Sem conexão MySQL: %s", exc)
            raise

    def _param_int(self, key: str, default: int) -> int:
        """Lê parâmetro Q12."""
        try:
            cur = self._db().cursor()
            cur.execute("SELECT param_value FROM system_parameters WHERE param_key=%s", (key,))
            row = cur.fetchone()
            cur.close()
            return int(row[0]) if row else default
        except (MySQLError, ValueError, TypeError) as exc:
            logger.warning("Parâmetro %s indisponível (%s); default=%s", key, exc, default)
            return default

    # ------------------------------------------------------ Q1: MAPEAMENTO
    def scan_folder_mappings(self, sample_per_folder: int = 200) -> Dict[str, int]:
        """
        Varre cada pasta-apelido, conta domínios registráveis dos remetentes
        e grava ``domain_mapping_suggestions``; auto-confirma acima do limiar.

        :param sample_per_folder: máximo de e-mails amostrados por pasta.
        :returns: estatísticas ``{"folders": n, "suggestions": n, "auto": n}``.
        :raises ValueError: sample inválido.
        """
        if not isinstance(sample_per_folder, int) or sample_per_folder < 1:
            raise ValueError("sample_per_folder deve ser int >= 1")
        stats = {"folders": 0, "suggestions": 0, "auto_confirmed": 0, "errors": 0}
        auto_min = self._param_int("mapping_auto_confirm_min_emails", 10)

        with ImapSession(self.imap["host"], int(self.imap.get("port", 993)),
                         self.imap["user"], self.imap["password"]) as c:
            for _flags, delim, path in c.list_folders():
                folder = path.decode() if isinstance(path, bytes) else str(path)
                if any(folder.startswith(p) for p in SYSTEM_FOLDER_PREFIXES):
                    continue
                stats["folders"] += 1
                try:
                    c.select_folder(folder, readonly=True)
                    uids = c.search(["ALL"])[-sample_per_folder:]
                    if not uids:
                        continue
                    domains: Counter = Counter()
                    samples: Dict[str, str] = {}
                    fetched = c.fetch(uids, ["ENVELOPE"])
                    for uid in uids:
                        try:
                            env = fetched[uid][b"ENVELOPE"]
                            if not env.from_:
                                continue
                            a = env.from_[0]
                            mailbox = (a.mailbox or b"").decode(errors="replace")
                            host = (a.host or b"").decode(errors="replace").lower()
                            if not host:
                                continue
                            reg = normalize_domain(host)
                            domains[reg] += 1
                            samples.setdefault(reg, f"{mailbox}@{host}")
                        except Exception as exc:
                            stats["errors"] += 1
                            logger.debug("Envelope %s/%s: %s", folder, uid, exc)
                    self._persist_mappings(folder, domains, samples, auto_min, stats)
                except Exception as exc:
                    stats["errors"] += 1
                    logger.error("Pasta %s falhou: %s", folder, exc)
        logger.info("Mapeamento Q1: %s", json.dumps(stats))
        return stats

    def _persist_mappings(self, folder: str, domains: Counter,
                          samples: Dict[str, str], auto_min: int,
                          stats: Dict[str, int]) -> None:
        """Grava sugestões e auto-confirma dominantes."""
        if self.dry_run:
            for dom, n in domains.most_common(10):
                logger.info("[dry-run] %s -> %s (%d e-mails)", dom, folder, n)
            return
        try:
            cn = self._db()
            cur = cn.cursor()
            cur.execute(
                "INSERT INTO mail_folders (folder_path, folder_name) VALUES (%s,%s) "
                "ON DUPLICATE KEY UPDATE last_seen_at=NOW(), is_active=TRUE, "
                "id=LAST_INSERT_ID(id)", (folder, folder.split("/")[-1]))
            folder_id = cur.lastrowid
            for dom, n in domains.items():
                cur.execute(
                    "INSERT INTO domain_mapping_suggestions "
                    "(folder_id, domain_name, email_count, sample_sender) "
                    "VALUES (%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE email_count=VALUES(email_count), "
                    "sample_sender=VALUES(sample_sender)",
                    (folder_id, dom, n, samples.get(dom, "")[:255]))
                stats["suggestions"] += 1
                if n >= auto_min:
                    cur.execute(
                        "INSERT INTO domains_configuration "
                        "(domain_name, folder_id, created_by, notes) "
                        "VALUES (%s,%s,'learning_scan', %s) "
                        "ON DUPLICATE KEY UPDATE folder_id=VALUES(folder_id)",
                        (dom, folder_id, f"auto: {n} e-mails na pasta {folder}"))
                    cur.execute(
                        "UPDATE domain_mapping_suggestions SET status='confirmed', "
                        "decided_at=NOW(), decided_by='auto' "
                        "WHERE folder_id=%s AND domain_name=%s", (folder_id, dom))
                    stats["auto_confirmed"] += 1
            cn.commit()
            cur.close()
        except MySQLError as exc:
            logger.error("Persistência de mapeamentos falhou (%s): %s", folder, exc)
            stats["errors"] += 1

    # ------------------------------------------------------- Q3: COBRANÇA
    def scan_billing_patterns(self, sample_per_supplier: int = 300) -> Dict[str, int]:
        """
        Aprende como cada fornecedor envia cobrança: coleta assuntos com
        termos de cobrança e grava ``email_rule_suggestions``.

        :param sample_per_supplier: máximo de mensagens analisadas por busca.
        :returns: estatísticas por fornecedor.
        """
        if not isinstance(sample_per_supplier, int) or sample_per_supplier < 1:
            raise ValueError("sample_per_supplier deve ser int >= 1")
        stats: Dict[str, int] = {}
        with ImapSession(self.imap["host"], int(self.imap.get("port", 993)),
                         self.imap["user"], self.imap["password"]) as c:
            all_folders = [
                (p.decode() if isinstance(p, bytes) else str(p))
                for _f, _d, p in c.list_folders()]
            for supplier, sup_domains in SUPPLIERS.items():
                found = 0
                subj_counter: Counter = Counter()
                sample_subject = ""
                for folder in all_folders:
                    if folder.startswith(("_", "Trash", "Junk", "Drafts")):
                        continue
                    try:
                        c.select_folder(folder, readonly=True)
                        uids: List[int] = []
                        for d in sup_domains:
                            uids += c.search(["FROM", d])
                        uids = list(dict.fromkeys(uids))[-sample_per_supplier:]
                        if not uids:
                            continue
                        fetched = c.fetch(uids, ["ENVELOPE"])
                        for uid in uids:
                            try:
                                env = fetched[uid][b"ENVELOPE"]
                                subj = decode_mime_header(
                                    (env.subject or b"").decode(errors="replace"))
                                if is_billing_subject(subj):
                                    found += 1
                                    sample_subject = sample_subject or subj
                                    for term in BILLING_TERMS:
                                        if term in subj.lower():
                                            subj_counter[term] += 1
                            except Exception:
                                continue
                    except Exception as exc:
                        logger.debug("%s em %s: %s", supplier, folder, exc)
                stats[supplier] = found
                if found and not self.dry_run:
                    self._persist_rule_suggestion(supplier, subj_counter, sample_subject, found)
                logger.info("Q3 %s: %d e-mails de cobrança; termos=%s",
                            supplier, found, dict(subj_counter))
        return stats

    def _persist_rule_suggestion(self, supplier: str, terms: Counter,
                                 sample: str, occurrences: int) -> None:
        """Grava a regra sugerida: sender do fornecedor + termos observados."""
        try:
            top_terms = "|".join(t for t, _ in terms.most_common(6)) or "invoice|billing"
            pattern = f"(?=.*({'|'.join(SUPPLIERS[supplier])}))(?=.*({top_terms}))"
            cn = self._db()
            cur = cn.cursor()
            cur.execute(
                "INSERT INTO email_rule_suggestions "
                "(supplier, suggested_pattern_type, suggested_pattern, occurrences, sample_subject) "
                "VALUES (%s,'regex',%s,%s,%s)",
                (supplier, pattern[:1024], occurrences, sample[:1000]))
            cn.commit()
            cur.close()
        except MySQLError as exc:
            logger.error("Sugestão de regra (%s) falhou: %s", supplier, exc)

    def close(self) -> None:
        """Fecha conexão MySQL sem propagar erro."""
        try:
            if self._cn is not None and self._cn.is_connected():
                self._cn.close()
        except MySQLError:
            pass


def main() -> int:
    """CLI. Retorna exit code (0 = ok)."""
    parser = argparse.ArgumentParser(description="Bootstrap Q1/Q3 da caixa central")
    parser.add_argument("--mode", choices=["all", "mapping", "billing"], default="all")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--sample", type=int, default=200)
    args = parser.parse_args()

    db_config = {
        "host": os.environ.get("MYSQL_HOST", "localhost"),
        "user": os.environ.get("MYSQL_USER", "email_user"),
        "password": os.environ.get("MYSQL_PASSWORD", ""),
        "database": os.environ.get("MYSQL_DATABASE", "email_management_system"),
    }
    imap_config = {
        "host": os.environ.get("IMAP_HOST", ""),
        "port": int(os.environ.get("IMAP_PORT", "993")),
        "user": os.environ.get("IMAP_USER", ""),
        "password": os.environ.get("IMAP_PASSWORD", ""),
    }
    try:
        scanner = LearningScanner(db_config, imap_config, dry_run=args.dry_run)
    except ValueError as exc:
        logger.critical("Configuração inválida: %s", exc)
        return 2
    try:
        if args.mode in ("all", "mapping"):
            scanner.scan_folder_mappings(sample_per_folder=args.sample)
        if args.mode in ("all", "billing"):
            scanner.scan_billing_patterns(sample_per_supplier=args.sample)
        return 0
    except Exception as exc:
        logger.critical("Falha na varredura: %s", exc, exc_info=True)
        return 1
    finally:
        scanner.close()


if __name__ == "__main__":
    import doctest
    failures, _ = doctest.testmod(verbose=False)
    if failures:
        sys.exit(1)
    sys.exit(main())
