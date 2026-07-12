-- ============================================================================
-- Database: email_management_system  (SCHEMA v2 - pós /grillme)
-- Correções: GAP-06 (UNIQUE), GAP-12 (rule_applied_id), GAP-15 (quorum),
--            GAP-16 (domínio registrável), GAP-27 (dimensionamento),
--            Q1 (pastas apelido), Q6/Q8 (rejeitado->quarentena),
--            Q9 (quorum), Q12 (parâmetros)
-- ============================================================================

CREATE DATABASE IF NOT EXISTS email_management_system
    CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE email_management_system;

-- ============================================================================
-- system_parameters : Q12 - parâmetros operacionais sem alterar código
-- ============================================================================
CREATE TABLE system_parameters (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    param_key   VARCHAR(100) NOT NULL UNIQUE,
    param_value VARCHAR(512) NOT NULL,
    value_type  ENUM('int','str','bool','json') NOT NULL DEFAULT 'str',
    description VARCHAR(512),
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB;

INSERT INTO system_parameters (param_key, param_value, value_type, description) VALUES
('quarantine_purge_days', '30',  'int', 'Q12: dias até purge definitivo da _Quarentena'),
('reminder_hours',        '24',  'int', 'Q7: horas até reenviar lembrete de pendência'),
('quorum_default',        '2',   'int', 'Q9: votos idênticos necessários para consolidar'),
('token_ttl_hours',       '72',  'int', 'Validade do link de aprovação'),
('imap_batch_size',       '100', 'int', 'Máx. de e-mails por execução do WF-2'),
('folder_pending',        '_Triagem/Pendente', 'str', 'Q5: pasta de retenção'),
('folder_quarantine',     '_Quarentena',       'str', 'Q6/Q8/Q12: pasta de quarentena'),
('mapping_auto_confirm_min_emails', '10', 'int', 'Q1: nº mínimo de e-mails p/ auto-confirmar mapeamento no bootstrap');

-- ============================================================================
-- mail_folders : Q1 - inventário das pastas reais do IMAP (WF-1 sync)
-- ============================================================================
CREATE TABLE mail_folders (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    folder_path  VARCHAR(255) NOT NULL UNIQUE,   -- caminho IMAP completo
    folder_name  VARCHAR(255) NOT NULL,          -- apelido (último segmento)
    is_active    BOOLEAN DEFAULT TRUE,           -- FALSE = sumiu do IMAP
    is_system    BOOLEAN DEFAULT FALSE,          -- INBOX, _Triagem, _Quarentena...
    discovered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_seen_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_active (is_active)
) ENGINE=InnoDB;

-- ============================================================================
-- domains_configuration : roteamento domínio->pasta
--   domain_name = domínio REGISTRÁVEL (eTLD+1, ex.: 'google.com','fazenda.sp.gov.br')
--   Q11: suffix-match nativo pois subdomínios normalizam p/ mesmo registrável
--   Q6/Q8: routing_status='rejected' roteia para _Quarentena
-- ============================================================================
CREATE TABLE domains_configuration (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    domain_name    VARCHAR(255) NOT NULL UNIQUE,
    folder_id      INT UNSIGNED NULL,
    routing_status ENUM('active','rejected') NOT NULL DEFAULT 'active',
    priority       INT DEFAULT 0,
    is_active      BOOLEAN DEFAULT TRUE,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    created_by     VARCHAR(255),
    notes          TEXT,
    FOREIGN KEY (folder_id) REFERENCES mail_folders(id),
    INDEX idx_status (routing_status, is_active)
) ENGINE=InnoDB;

-- ============================================================================
-- domain_mapping_suggestions : Q1 - bootstrap reverso (learning_scan.py)
-- Escaneia e-mails DENTRO das pastas-apelido e propõe domínio->pasta
-- ============================================================================
CREATE TABLE domain_mapping_suggestions (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    folder_id    INT UNSIGNED NOT NULL,
    domain_name  VARCHAR(255) NOT NULL,
    email_count  INT UNSIGNED NOT NULL DEFAULT 0,
    sample_sender VARCHAR(255),
    status ENUM('suggested','confirmed','discarded') DEFAULT 'suggested',
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    decided_at   DATETIME NULL,
    decided_by   VARCHAR(255),
    UNIQUE KEY uq_folder_domain (folder_id, domain_name),
    FOREIGN KEY (folder_id) REFERENCES mail_folders(id),
    INDEX idx_status (status)
) ENGINE=InnoDB;

-- ============================================================================
-- email_rules : classificação (fonte ÚNICA de regras - Q10)
--   stop_processing: TRUE encerra pipeline (spam no Stage 1)
-- ============================================================================
CREATE TABLE email_rules (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    rule_name    VARCHAR(255) NOT NULL,
    rule_type    ENUM('spam','billing','backup','alert','custom') NOT NULL,
    stage        TINYINT NOT NULL DEFAULT 3,      -- 1=higiene(pré-move) 3=conteúdo(pós-move)
    pattern_type ENUM('regex','keyword','sender','subject') NOT NULL,
    pattern_value VARCHAR(1024) NOT NULL,
    action       ENUM('quarantine','notify','flag','archive','move') NOT NULL,
    action_param VARCHAR(512),
    stop_processing BOOLEAN DEFAULT FALSE,
    priority     INT DEFAULT 0,
    is_active    BOOLEAN DEFAULT TRUE,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    description  TEXT,
    INDEX idx_stage (stage, is_active, priority)
) ENGINE=InnoDB;

INSERT INTO email_rules
(rule_name, rule_type, stage, pattern_type, pattern_value, action, action_param, stop_processing, priority, description) VALUES
-- Stage 1 (higiene: ANTES de mover - correção GAP-02)
('Spam - keywords',      'spam', 1, 'keyword', 'viagra|casino|lottery|click here to claim|you won', 'quarantine', NULL, TRUE, 100, 'Quarentena imediata'),
('Spam - URL encurtada suspeita', 'spam', 1, 'regex', '(bit\\.ly|tinyurl\\.com|short\\.link)/[a-zA-Z0-9]+', 'quarantine', NULL, TRUE, 90, 'Links encurtados em massa'),
-- Stage 3 (conteúdo: DEPOIS de mover)
('Cobrança - keywords PT/EN', 'billing', 3, 'keyword', 'boleto|cobrança|fatura|invoice|payment due|pagamento vencido|nota fiscal|billing statement', 'flag', 'billing', FALSE, 80, 'Q3: marca cobrança p/ tratamento'),
('Backup Idrive - ERRO',  'backup', 3, 'regex', '(?=.*idrive)(?=.*(error|failed|failure|incomplete|aborted))', 'notify', 'support@vya.digital', FALSE, 95, 'Q4: abre chamado em support@vya.digital'),
('Alerta crítico genérico','alert', 3, 'keyword', 'critical|emergency|outage|downtime', 'flag', 'important', FALSE, 60, 'Marca como importante');

-- ============================================================================
-- email_logs : GAP-27 corrigido (message_id 255, subject TEXT)
--   status 'processing' gravado ANTES do move (GAP-22, saga)
-- ============================================================================
CREATE TABLE email_logs (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    message_id    VARCHAR(255) NOT NULL UNIQUE,
    sender_email  VARCHAR(255) NOT NULL,
    sender_domain      VARCHAR(255),   -- registrável (eTLD+1)
    sender_domain_full VARCHAR(255),   -- como veio (mail.google.com)
    recipient_email VARCHAR(255),
    subject       TEXT,
    received_date DATETIME,
    processed_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    classification VARCHAR(100),
    action_taken   VARCHAR(100),
    folder_destination VARCHAR(255),
    status ENUM('processing','success','error','quarantined','pending_review') DEFAULT 'processing',
    error_message TEXT,
    rule_applied_id INT UNSIGNED NULL,           -- GAP-12: agora preenchido
    metadata JSON,
    INDEX idx_domain (sender_domain),
    INDEX idx_status (status),
    INDEX idx_received (received_date),
    FOREIGN KEY (rule_applied_id) REFERENCES email_rules(id)
) ENGINE=InnoDB;

-- ============================================================================
-- pending_domain_requests : GAP-06 corrigido (UNIQUE), GAP-07 (notification),
--   Q7 (reminder), GAP-08 (applied)
-- ============================================================================
CREATE TABLE pending_domain_requests (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    domain_name  VARCHAR(255) NOT NULL,
    first_email_id     VARCHAR(255),
    first_sender_email VARCHAR(255),
    first_subject      TEXT,
    request_count INT UNSIGNED DEFAULT 1,
    created_date  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_date  TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    notification_sent BOOLEAN DEFAULT FALSE,
    notification_sent_date DATETIME NULL,
    reminder_count INT UNSIGNED DEFAULT 0,
    decision_status ENUM('pending','approved','rejected','hold') DEFAULT 'pending',
    decision_folder_name VARCHAR(255),
    decided_date DATETIME NULL,
    approval_group_id INT UNSIGNED,
    applied BOOLEAN DEFAULT FALSE,               -- GAP-08: WF-3 fecha o ciclo
    applied_date DATETIME NULL,
    CONSTRAINT uq_pending_domain UNIQUE (domain_name),
    INDEX idx_status (decision_status, applied)
) ENGINE=InnoDB;

-- ============================================================================
-- approval_groups : Q9 - quorum_required
-- ============================================================================
CREATE TABLE approval_groups (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    group_name  VARCHAR(255) NOT NULL UNIQUE,
    description TEXT,
    members JSON NOT NULL,                        -- ["a@x.com","b@x.com",...]
    quorum_required INT UNSIGNED NOT NULL DEFAULT 2,
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

INSERT INTO approval_groups (group_name, description, members, quorum_required) VALUES
('Gerenciamento de Domínios', 'Q9: quorum de 2 votos idênticos',
 JSON_ARRAY('gerente1@empresa.com','gerente2@empresa.com','admin@empresa.com'), 2);

-- ============================================================================
-- approval_tokens : GAP-03/04 - token HMAC individual por membro
-- token_hash = SHA256(token) - token em claro só existe no link enviado
-- ============================================================================
CREATE TABLE approval_tokens (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    pending_request_id INT UNSIGNED NOT NULL,
    responder_email VARCHAR(255) NOT NULL,
    token_hash CHAR(64) NOT NULL UNIQUE,
    expires_at DATETIME NOT NULL,
    used_at DATETIME NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_req_member (pending_request_id, responder_email),
    FOREIGN KEY (pending_request_id) REFERENCES pending_domain_requests(id)
) ENGINE=InnoDB;

-- ============================================================================
-- approval_responses : Q9 - voto individual auditável (GAP-15)
-- ============================================================================
CREATE TABLE approval_responses (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    pending_request_id INT UNSIGNED NOT NULL,
    responder_email VARCHAR(255) NOT NULL,
    action ENUM('approved','rejected','hold') NOT NULL,
    folder_name VARCHAR(255) NULL,                -- sugerido no voto de aprovação
    responded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    source_ip VARCHAR(45),
    user_agent VARCHAR(512),
    UNIQUE KEY uq_one_vote (pending_request_id, responder_email),
    FOREIGN KEY (pending_request_id) REFERENCES pending_domain_requests(id)
) ENGINE=InnoDB;

-- ============================================================================
-- email_rule_suggestions : Q3 - aprendizado a partir das pastas de fornecedores
-- ============================================================================
CREATE TABLE email_rule_suggestions (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    supplier VARCHAR(100) NOT NULL,
    suggested_pattern_type ENUM('regex','keyword','sender','subject') NOT NULL,
    suggested_pattern VARCHAR(1024) NOT NULL,
    occurrences INT UNSIGNED DEFAULT 0,
    sample_subject TEXT,
    status ENUM('suggested','accepted','discarded') DEFAULT 'suggested',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_supplier (supplier, status)
) ENGINE=InnoDB;

-- ============================================================================
-- workflow_execution_logs
-- ============================================================================
CREATE TABLE workflow_execution_logs (
    id INT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    workflow_execution_id VARCHAR(255),
    workflow_name VARCHAR(255),
    start_time DATETIME,
    end_time DATETIME,
    status ENUM('success','error','partial') DEFAULT 'success',
    total_emails_processed INT DEFAULT 0,
    emails_quarantined INT DEFAULT 0,
    emails_moved INT DEFAULT 0,
    emails_pending_review INT DEFAULT 0,
    errors_count INT DEFAULT 0,
    execution_log JSON,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_created (created_at)
) ENGINE=InnoDB;

-- ============================================================================
-- Purge de LOGS antigos (Q12 via parâmetro). O purge da pasta _Quarentena
-- é feito pelo imap-agent (endpoint /quarantine/purge) chamado pelo WF-4,
-- pois exige ação IMAP - SQL EVENT não alcança o servidor de e-mail.
-- ============================================================================
SET GLOBAL event_scheduler = ON;
DELIMITER $$
CREATE EVENT IF NOT EXISTS ev_purge_email_logs
ON SCHEDULE EVERY 1 DAY
DO BEGIN
    DECLARE v_days INT DEFAULT 365;
    SELECT CAST(param_value AS SIGNED) INTO v_days
      FROM system_parameters WHERE param_key = 'log_retention_days' LIMIT 1;
    IF v_days IS NULL THEN SET v_days = 365; END IF;
    DELETE FROM email_logs
     WHERE processed_date < DATE_SUB(NOW(), INTERVAL v_days DAY)
     LIMIT 10000;
END$$
DELIMITER ;

INSERT INTO system_parameters (param_key, param_value, value_type, description)
VALUES ('log_retention_days','365','int','Retenção de email_logs em dias');
