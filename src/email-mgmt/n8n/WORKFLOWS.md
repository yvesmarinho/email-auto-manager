# Workflows n8n — Especificação Executável (v2)

> Por que não JSON de importação? Na revisão /grillme o GAP-13 foi exatamente
> um JSON com nodes inexistentes. Esta especificação usa **apenas nodes core
> do n8n 1.x** (Schedule Trigger, HTTP Request, MySQL, IF, Code, Send Email,
> Webhook, Loop Over Items) com as queries e códigos **exatos** — montagem no
> editor leva minutos e o resultado é importável/exportável de verdade.

Convenções:
- **Todas** as queries MySQL usam *Query Parameters* (GAP-09: zero interpolação).
- Todos os HTTP Request para `imap-agent`/`approval-service` enviam header
  `X-Api-Key: {{$env.IMAP_AGENT_API_KEY}}` (ou `APPROVAL_API_KEY`).
- Settings de cada workflow: **Execution Order v1**, *Timeout* 300 s,
  *Save execution progress* ON.

---

## WF-1 — Sync de Pastas (cron 1h)

| # | Node | Configuração |
|---|------|--------------|
| 1 | **Schedule Trigger** | a cada 1 hora |
| 2 | **HTTP Request** `GET http://imap-agent:5100/folders` | header X-Api-Key |
| 3 | **Code** "Explodir pastas" | ver código abaixo |
| 4 | **MySQL** "Upsert pasta" (roda por item) | query A |
| 5 | **MySQL** "Desativar órfãs" (Execute Once) | query B |

**Code (3):**
```javascript
// Um item por pasta; marca pastas de sistema
const SYSTEM = ['INBOX','_Triagem','_Quarentena','Sent','Drafts','Trash','Junk',
                'Spam','Enviados','Rascunhos','Lixeira','[Gmail]'];
const folders = $input.first().json.folders || [];
if (!Array.isArray(folders)) throw new Error('Resposta inválida do imap-agent');
return folders.map(f => ({ json: {
  folder_path: String(f.path),
  folder_name: String(f.name),
  is_system: SYSTEM.some(s => String(f.path).startsWith(s)) ? 1 : 0
}}));
```

**Query A** (parâmetros: `folder_path, folder_name, is_system`):
```sql
INSERT INTO mail_folders (folder_path, folder_name, is_system)
VALUES (?, ?, ?)
ON DUPLICATE KEY UPDATE last_seen_at = NOW(), is_active = TRUE,
                        folder_name = VALUES(folder_name);
```

**Query B** (sem parâmetros — desativa o que sumiu do IMAP há >2h):
```sql
UPDATE mail_folders SET is_active = FALSE
WHERE last_seen_at < DATE_SUB(NOW(), INTERVAL 2 HOUR) AND is_active = TRUE;
```

---

## WF-2 — Processamento (cron 5 min, concorrência 1)

Pipeline por e-mail: **Stage 0 idempotência → Stage 1 higiene →
Stage 2 roteamento → Stage 3 conteúdo → Stage 4 ação → log**.
Ao final, o branch de **lembrete Q7**.

| # | Node | Configuração |
|---|------|--------------|
| 1 | Schedule Trigger | 5 min |
| 2 | **MySQL** "Ler parâmetros" | `SELECT param_key, param_value FROM system_parameters;` (Execute Once) |
| 3 | **Code** "params" | transforma em objeto: `const p={}; for (const i of $input.all()) p[i.json.param_key]=i.json.param_value; return [{json:p}];` |
| 4 | **HTTP Request** `POST imap-agent /messages/fetch` | body JSON: `{"folder":"INBOX","limit_int": {{ parseInt($json.imap_batch_size) }}, "unseen_only": false}` |
| 5 | **Code** "Explodir mensagens" | `const m=$input.first().json.messages||[]; return m.map(x=>({json:x}));` |
| 6 | **Loop Over Items** (batch 1) | itens do node 5 |

**Dentro do loop:**

| # | Node | Configuração |
|---|------|--------------|
| 7 | **MySQL** "Stage 0: já processado?" | `SELECT id FROM email_logs WHERE message_id = ? LIMIT 1;` param: `{{$json.message_id}}`; opção *Always Output Data* ON |
| 8 | **IF** | `{{ $json.id !== undefined }}` → TRUE: volta ao Loop (skip). FALSE: segue |
| 9 | **MySQL** "Log processing (GAP-22)" | query C — grava ANTES de mover |
| 10 | **MySQL** "Regras Stage 1" | `SELECT id, pattern_type, pattern_value, action, action_param, stop_processing FROM email_rules WHERE stage=1 AND is_active=TRUE ORDER BY priority DESC;` |
| 11 | **Code** "Classificar Stage 1" | código D (reaproveitado no Stage 3) |
| 12 | **IF** "É spam?" | `{{ $json.matched === true }}` |
| 12T | **HTTP Request** `POST /messages/move` | body: `{"folder":"INBOX","uid_int":{{$('Explodir mensagens').item.json.uid}},"target_folder":"{{$('params').first().json.folder_quarantine}}"}` |
| 12T2 | **MySQL** "Log quarantined" | query E com `status='quarantined'` e `rule_applied_id` (**GAP-12 resolvido**) → volta ao Loop |
| 13 (12F) | **MySQL** "Stage 2: lookup domínio" | query F (registrável já vem normalizado do imap-agent — Q11) |
| 14 | **IF** "Domínio configurado?" | `{{ $json.folder_path !== undefined }}` |

**Branch domínio EXISTE (14T):**

| # | Node | Configuração |
|---|------|--------------|
| 15 | **IF** "Rejeitado? (Q6/Q8)" | `{{ $json.routing_status === 'rejected' }}` → TRUE: move p/ quarentena (igual 12T) + log `quarantined` |
| 16 | **HTTP Request** move | target = `{{$json.folder_path}}` |
| 17 | **MySQL** "Regras Stage 3" | igual node 10 com `stage=3` |
| 18 | **Code** "Classificar Stage 3" | código D |
| 19 | **IF** "notify?" | `{{ $json.matched && $json.rule.action === 'notify' }}` |
| 19T | **Send Email** (SMTP) | Para: `{{$json.rule.action_param}}` — cobre **Q4**: regra Idrive envia a support@vya.digital com assunto `[CHAMADO][BACKUP] Erro Idrive - {{$('Explodir mensagens').item.json.subject}}` e corpo com remetente/data/trecho |
| 20 | **MySQL** "Log success" | query E com `status='success'`, `action_taken`, `rule_applied_id`, `folder_destination` |

**Branch domínio NÃO existe (14F):**

| # | Node | Configuração |
|---|------|--------------|
| 21 | **HTTP Request** move | target = `{{$('params').first().json.folder_pending}}` (Q5 — sai da INBOX: mata o GAP-07) |
| 22 | **MySQL** "Upsert pendência" | query G (UNIQUE agora existe — GAP-06) |
| 23 | **MySQL** "Precisa notificar?" | `SELECT id FROM pending_domain_requests WHERE domain_name = ? AND notification_sent = FALSE AND decision_status='pending';` |
| 24 | **IF** tem resultado → | **HTTP Request** `POST approval-service /requests/{{$json.id}}/notifications` |
| 25 | **Loop** sobre `{{$json.emails}}` → **Send Email** | Para `{{$json.to}}`, HTML `{{$json.html}}` (links individuais com token — Q9) |
| 26 | **MySQL** "Log pending_review" | query E com `status='pending_review'` |

**Após o loop (Q7 — lembrete 24 h):**

| # | Node | Configuração |
|---|------|--------------|
| 27 | **MySQL** "Pendências vencidas" | query H |
| 28 | Loop → HTTP `POST /requests/{id}/notifications` → Send Email | reaproveita 24-25 (o serviço renova token e incrementa `reminder_count`) |
| 29 | **Code** resumo + **MySQL** insert em `workflow_execution_logs` | totais por status |

**Query C** (params: message_id, sender_email, sender_domain, sender_domain_full, subject, received_date):
```sql
INSERT INTO email_logs
(message_id, sender_email, sender_domain, sender_domain_full, subject,
 received_date, status)
VALUES (?, ?, ?, ?, ?, ?, 'processing')
ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id);
```

**Código D — classificador (Stage 1 e 3, único p/ Q10):**
```javascript
// Entrada: itens do node MySQL de regras + contexto da mensagem no loop
const msg = $('Explodir mensagens').item.json;
if (!msg || typeof msg !== 'object') throw new Error('mensagem ausente no contexto');
const hay = `${msg.subject || ''}\n${msg.body_text || ''}`.toLowerCase();
const sender = (msg.sender_email || '').toLowerCase();
let matched = null;
for (const it of $input.all()) {
  const r = it.json;
  if (!r || !r.pattern_type || !r.pattern_value) continue;
  let hit = false;
  try {
    switch (r.pattern_type) {
      case 'keyword':
        hit = r.pattern_value.split('|').some(k => k && hay.includes(k.trim().toLowerCase()));
        break;
      case 'regex':
        hit = new RegExp(r.pattern_value, 'is').test(hay);
        break;
      case 'subject':
        hit = new RegExp(r.pattern_value, 'i').test(msg.subject || '');
        break;
      case 'sender':
        hit = sender.includes(r.pattern_value.toLowerCase());
        break;
    }
  } catch (e) {
    // Regex inválida cadastrada não pode derrubar o pipeline
    console.log(`Regra ${r.id} com pattern inválido: ${e.message}`);
    continue;
  }
  if (hit) { matched = r; break; } // ordem já veio por priority DESC
}
return [{ json: { matched: matched !== null, rule: matched } }];
```

**Query E — atualização final do log** (params: status, classification,
action_taken, folder_destination, rule_applied_id, message_id):
```sql
UPDATE email_logs
SET status = ?, classification = ?, action_taken = ?,
    folder_destination = ?, rule_applied_id = ?, processed_date = NOW()
WHERE message_id = ?;
```

**Query F — lookup (Q11: o domínio já chega registrável do imap-agent):**
```sql
SELECT dc.routing_status, dc.folder_id, mf.folder_path
FROM domains_configuration dc
LEFT JOIN mail_folders mf ON mf.id = dc.folder_id
WHERE dc.domain_name = ? AND dc.is_active = TRUE
LIMIT 1;
```

**Query G — pendência** (params: domain, message_id, sender, subject):
```sql
INSERT INTO pending_domain_requests
(domain_name, first_email_id, first_sender_email, first_subject)
VALUES (?, ?, ?, ?)
ON DUPLICATE KEY UPDATE request_count = request_count + 1,
                        updated_date = NOW();
```

**Query H — lembrete (Q7, horas vindas do parâmetro):**
```sql
SELECT p.id, p.domain_name
FROM pending_domain_requests p
JOIN system_parameters sp ON sp.param_key = 'reminder_hours'
WHERE p.decision_status = 'pending'
  AND p.notification_sent = TRUE
  AND p.notification_sent_date < DATE_SUB(NOW(),
        INTERVAL CAST(sp.param_value AS SIGNED) HOUR);
```

---

## WF-3 — Pós-decisão (Webhook + polling de segurança)

Dois triggers para o mesmo fluxo (GAP-08 fechado com redundância):
1. **Webhook** `POST /webhook/wf3-pos-decisao` (chamado pelo approval-service);
2. **Schedule** 15 min → `SELECT id, domain_name, decision_status,
   decision_folder_name FROM pending_domain_requests WHERE decision_status
   IN ('approved','rejected') AND applied = FALSE;` (cobre falha do webhook).

| # | Node | Configuração |
|---|------|--------------|
| 1 | (trigger) | dados: request_id, domain, decision |
| 2 | **IF** decision = approved | |
| 3T | **HTTP** `POST /folders/create` | `{"folder_path":"{{$json.decision_folder_name}}"}` — cria a pasta que faltava (GAP-08.1) |
| 4T | **MySQL** upsert `mail_folders` + `domains_configuration` | queries abaixo |
| 5T | **HTTP** `POST /messages/move-by-domain` | `{"source_folder":"_Triagem/Pendente","domain":"{{$json.domain}}","target_folder":"{{$json.decision_folder_name}}"}` — realocação retroativa (GAP-08.2) |
| 3F | (rejected) **MySQL** insere domínio com `routing_status='rejected'` e `folder_id` da `_Quarentena` (Q6) | |
| 4F | **HTTP** move-by-domain | target `_Quarentena` (Q8: retidos viram spam) |
| 6 | **MySQL** `UPDATE pending_domain_requests SET applied=TRUE, applied_date=NOW() WHERE id=? AND applied=FALSE;` | idempotência do polling |
| 7 | **Send Email** ao grupo | "Decisão aplicada: {{domain}} → {{decision}}" (GAP-08.3) |

Aprovação (params: folder, folder / domain, decided_folder):
```sql
INSERT INTO mail_folders (folder_path, folder_name)
VALUES (?, ?) ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id), is_active = TRUE;

INSERT INTO domains_configuration (domain_name, folder_id, created_by, notes)
VALUES (?, LAST_INSERT_ID(), 'quorum', 'aprovado por quorum')
ON DUPLICATE KEY UPDATE folder_id = VALUES(folder_id),
                        routing_status = 'active', is_active = TRUE;
```

Rejeição (params: domain):
```sql
INSERT INTO domains_configuration (domain_name, folder_id, routing_status, created_by)
SELECT ?, mf.id, 'rejected', 'quorum'
FROM mail_folders mf JOIN system_parameters sp
  ON sp.param_key='folder_quarantine' AND mf.folder_path = sp.param_value
ON DUPLICATE KEY UPDATE routing_status='rejected', is_active=TRUE;
```

---

## WF-4 — Purge da Quarentena (diário 03:00, Q12)

| # | Node | Configuração |
|---|------|--------------|
| 1 | Schedule Trigger | diário 03:00 |
| 2 | **MySQL** | `SELECT (SELECT param_value FROM system_parameters WHERE param_key='quarantine_purge_days') AS days, (SELECT param_value FROM system_parameters WHERE param_key='folder_quarantine') AS folder;` |
| 3 | **HTTP** `POST /quarantine/purge` | `{"folder":"{{$json.folder}}","days_int":{{parseInt($json.days)}}}` |
| 4 | **MySQL** log em `workflow_execution_logs` | resultado do purge |

Alterar o prazo de purge = `UPDATE system_parameters SET param_value='45'
WHERE param_key='quarantine_purge_days';` — zero código tocado (Q12).

---

## GAPs residuais cobertos por configuração

- **GAP-17 (auto-alimentação):** adicione regra Stage 1
  `('Bypass sistema','custom',1,'sender','mailer-daemon|postmaster|noreply@empresa.com','archive',NULL,TRUE,999)`
  ajustada aos seus remetentes de sistema.
- **GAP-26 (shadow mode):** nos primeiros 60 dias, troque o target do node
  12T de quarentena para uma pasta `_Shadow` e compare com o log antes de
  ativar o fluxo destrutivo.
