# Sistema de Gerenciamento de E-mails — v2 (pós /grillme)

## Estrutura

```
email-mgmt/
├── docker-compose.yaml       # sem 'version'; usar: docker compose up -d
├── .env.example              # copiar para .env e preencher
├── sql/schema_v2.sql         # carregado automaticamente no 1º boot do MySQL
├── services/
│   ├── Dockerfile            # imagem única dos serviços Python
│   ├── requirements.txt
│   ├── imap_service.py       # imap-agent  :5100 (IMAP genérico — Q2)
│   ├── approval_service.py   # aprovação   :5200 (quórum — Q9)
│   └── learning_scan.py      # bootstrap Q1 + aprendizado Q3
└── n8n/WORKFLOWS.md          # especificação node-a-node dos WF-1..WF-4
```

## Rastreabilidade das decisões

| Questão | Implementação |
|---|---|
| Q1 apelido | `learning_scan.py --mode mapping` → `domain_mapping_suggestions` + auto-confirm |
| Q2 IMAP genérico | microserviço `imap-agent` (imapclient), n8n só HTTP Request |
| Q3 cobrança | regra keyword em `email_rules` + `learning_scan.py --mode billing` gera padrões por fornecedor em `email_rule_suggestions` |
| Q4 Idrive | regra regex `(?=.*idrive)(?=.*(error|failed...))` → notify `support@vya.digital` (WF-2 node 19T) |
| Q5 retenção | parâmetro `folder_pending=_Triagem/Pendente` |
| Q6 rejeitado que volta | `domains_configuration.routing_status='rejected'` → roteia p/ quarentena |
| Q7 lembrete | parâmetro `reminder_hours=24`, branch de lembrete no WF-2 (query H) |
| Q8 retidos de rejeitado | WF-3 branch rejected → `move-by-domain` p/ `_Quarentena` |
| Q9 quórum | tokens individuais + `approval_responses` + `evaluate_quorum()` + trava `WHERE decision_status='pending'` |
| Q10 | `email_analyzer.py` eliminado; classificador único = `email_rules` + Código D |
| Q11 suffix-match | `normalize_domain()` (tldextract, trata `.com.br`) no imap-agent |
| Q12 purge parametrizado | `system_parameters.quarantine_purge_days` lido pelo WF-4 a cada execução |

## Sequência de implantação

```bash
cp .env.example .env && $EDITOR .env      # gere segredos: openssl rand -hex 32
docker compose up -d --build
docker compose ps                          # aguardar healthy

# Bootstrap (GAP-01): popular a base a partir da caixa REAL
docker compose run --rm imap-agent \
  python3 learning_scan.py --mode all --dry-run     # conferir no log
docker compose run --rm imap-agent \
  python3 learning_scan.py --mode all               # gravar

# Revisar sugestões não auto-confirmadas:
#   SELECT * FROM domain_mapping_suggestions WHERE status='suggested';
#   UPDATE ... status='confirmed' + INSERT em domains_configuration
# Revisar padrões de cobrança:
#   SELECT * FROM email_rule_suggestions;  → promover para email_rules

# Montar WF-1..WF-4 no n8n conforme n8n/WORKFLOWS.md
# Ativar em SHADOW MODE (GAP-26) por 1-2 semanas antes de ligar quarentena real
```

## Operação (tudo por parâmetro — Q12)

```sql
UPDATE system_parameters SET param_value='45' WHERE param_key='quarantine_purge_days';
UPDATE system_parameters SET param_value='12' WHERE param_key='reminder_hours';
UPDATE approval_groups   SET quorum_required=3 WHERE group_name='Gerenciamento de Domínios';
```

## Monitoramento (Grafana → datasource MySQL)

```sql
-- Saúde do pipeline (últimas 24h)
SELECT status, COUNT(*) FROM email_logs
WHERE processed_date >= NOW() - INTERVAL 1 DAY GROUP BY status;

-- Pendências e votos
SELECT p.domain_name, p.request_count, COUNT(r.id) votos, p.reminder_count
FROM pending_domain_requests p
LEFT JOIN approval_responses r ON r.pending_request_id=p.id
WHERE p.decision_status='pending' GROUP BY p.id;

-- Regras efetivas (GAP-12: rule_applied_id agora populado)
SELECT er.rule_name, COUNT(*) usos
FROM email_logs el JOIN email_rules er ON er.id=el.rule_applied_id
GROUP BY er.id ORDER BY usos DESC;
```
