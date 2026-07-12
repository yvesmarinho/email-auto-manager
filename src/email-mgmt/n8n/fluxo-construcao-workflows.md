<!-- Criado em: 12/07/2026 12:52 -->
<!-- Modificado em: 12/07/2026 13:03 -->

# Fluxo de Construção dos Workflows N8N — Guia Visual

> Companion de [WORKFLOWS.md](WORKFLOWS.md). Aqui está **o desenho e a ordem de montagem**;
> lá estão as queries e códigos exatos. Monte com este guia aberto ao lado da especificação.

## Visão Geral — Como os 4 workflows se relacionam

```mermaid
flowchart LR
    subgraph Infra
        IMAP[imap-agent :5100]
        APR[approval-service]
        DB[(MySQL)]
    end
    WF1["WF-1 Sync de Pastas\n(cron 1h)"] --> DB
    WF1 --> IMAP
    WF2["WF-2 Processamento\n(cron 5min)"] --> IMAP
    WF2 --> DB
    WF2 --> APR
    APR -- webhook --> WF3["WF-3 Pós-decisão\n(webhook + polling 15min)"]
    WF3 --> IMAP
    WF3 --> DB
    WF4["WF-4 Purge Quarentena\n(diário 03:00)"] --> IMAP
    WF4 --> DB
```

**Ordem de montagem recomendada**: WF-1 → WF-4 → WF-3 → WF-2 (do mais simples ao mais complexo; WF-2 depende de pastas sincronizadas pelo WF-1).

## Antes de começar (pré-requisitos, uma única vez)

1. **Credencial MySQL** cadastrada no N8N — id `0uW5A5QjFIkuygC1`, database `email_management_system`.
2. **Credencial IMAP** cadastrada no N8N — id `fu5106UOZB5Ma955`. É a **caixa postal a ser organizada** (leitura/movimentação de mensagens pelos workflows).
3. **Credencial SMTP** cadastrada (Send Email) — id `ImLi0PB5ivpNO8KK`, remetente `no-reply@vya.digital`. **Somente para envio** de notificações; esta caixa **não** é organizada pelos workflows.
4. **Variáveis de ambiente** no container do N8N: `IMAP_AGENT_API_KEY`, `APPROVAL_API_KEY`.
5. Em **todo workflow**, ajustar Settings: Execution Order **v1**, Timeout **300 s**, Save execution progress **ON**.
6. Em **todo HTTP Request** para imap-agent/approval-service: header `X-Api-Key: {{$env.IMAP_AGENT_API_KEY}}` (ou `APPROVAL_API_KEY`).
7. Em **todo node MySQL**: usar *Query Parameters* — nunca interpolar valores na query.

---

## WF-1 — Sync de Pastas (o mais simples: 5 nodes em linha)

```mermaid
flowchart LR
    A[Schedule Trigger\n1h] --> B[HTTP GET\n/folders]
    B --> C[Code\nExplodir pastas]
    C --> D[MySQL\nUpsert pasta\npor item — Query A]
    D --> E[MySQL\nDesativar órfãs\nExecute Once — Query B]
```

Montagem: arraste os 5 nodes em sequência. Atenção apenas a:
- Node 4 roda **uma vez por item** (padrão);
- Node 5 com **Execute Once** ligado.

---

## WF-4 — Purge da Quarentena (4 nodes em linha)

```mermaid
flowchart LR
    A[Schedule\ndiário 03:00] --> B[MySQL\nlê days + folder]
    B --> C[HTTP POST\n/quarantine/purge]
    C --> D[MySQL\nlog execução]
```

Sem ramificações. Prazo de purge muda só via `system_parameters` — nada no workflow.

---

## WF-3 — Pós-decisão (1 IF, 2 braços)

Dois triggers ligados ao **mesmo** fluxo (redundância):

```mermaid
flowchart TD
    W[Webhook POST\n/webhook/wf3-pos-decisao] --> IF{decision =\napproved?}
    S[Schedule 15min\nSELECT pendências\naplicáveis] --> IF
    IF -- sim --> A1[HTTP POST\n/folders/create]
    A1 --> A2[MySQL upsert\nmail_folders +\ndomains_configuration]
    A2 --> A3[HTTP POST\n/messages/move-by-domain\n→ pasta aprovada]
    IF -- não --> R1[MySQL insere domínio\nrejected → _Quarentena]
    R1 --> R2[HTTP move-by-domain\n→ _Quarentena]
    A3 --> FIM[MySQL\nUPDATE applied=TRUE]
    R2 --> FIM
    FIM --> MAIL[Send Email\nDecisão aplicada]
```

Montagem: crie o braço **approved** primeiro (3 nodes), depois o **rejected** (2 nodes), e junte os dois em `UPDATE applied=TRUE` → e-mail final.

---

## WF-2 — Processamento (o grande; monte por etapas)

### Etapa 1 — Espinha dorsal (nodes 1–6)

```mermaid
flowchart LR
    A[Schedule\n5min] --> B[MySQL\nparâmetros\nExecute Once]
    B --> C[Code\nparams → objeto]
    C --> D[HTTP POST\n/messages/fetch]
    D --> E[Code\nExplodir mensagens]
    E --> F[Loop Over Items\nbatch 1]
```

Teste esta espinha manualmente antes de continuar (execute e veja itens saindo no Loop).

### Etapa 2 — Dentro do loop: os 4 stages por e-mail

```mermaid
flowchart TD
    L[Loop Over Items] --> S0[MySQL Stage 0\njá processado?\nAlways Output Data ON]
    S0 --> IF0{id existe?}
    IF0 -- sim, skip --> L
    IF0 -- não --> LOG0[MySQL\nlog 'processing'\nQuery C — antes de mover]
    LOG0 --> S1[MySQL regras stage=1] --> C1[Code\nClassificador D]
    C1 --> IFSPAM{É spam?}
    IFSPAM -- sim --> MQ[HTTP move\n→ quarentena] --> LQ[MySQL log\n'quarantined'\nQuery E] --> L
    IFSPAM -- não --> S2[MySQL Stage 2\nlookup domínio\nQuery F]
    S2 --> IFDOM{Domínio\nconfigurado?}
    IFDOM -- sim --> BR1[Branch A]
    IFDOM -- não --> BR2[Branch B]
```

### Etapa 3 — Branch A: domínio existe

```mermaid
flowchart TD
    A0{routing_status\n= rejected?} -- sim --> Q[move → quarentena\n+ log 'quarantined']
    A0 -- não --> MV[HTTP move\n→ folder_path do domínio]
    MV --> S3[MySQL regras stage=3] --> C3[Code\nClassificador D\nmesmo código do Stage 1]
    C3 --> IFN{action =\nnotify?}
    IFN -- sim --> EM[Send Email\nex.: chamado Idrive]
    IFN -- não --> LS
    EM --> LS[MySQL log 'success'\nQuery E]
```

### Etapa 4 — Branch B: domínio novo (pendência)

```mermaid
flowchart TD
    B1[HTTP move\n→ folder_pending] --> B2[MySQL\nUpsert pendência\nQuery G]
    B2 --> B3[MySQL\nprecisa notificar?]
    B3 --> IFB{tem resultado?}
    IFB -- sim --> B4[HTTP POST\n/requests/id/notifications]
    B4 --> B5[Loop e-mails\n→ Send Email\ncom token individual]
    IFB -- não --> B6
    B5 --> B6[MySQL log\n'pending_review'\nQuery E]
```

### Etapa 5 — Após o loop: lembrete 24 h + resumo

```mermaid
flowchart LR
    FIM[saída do Loop] --> H[MySQL\npendências vencidas\nQuery H]
    H --> N[Loop → HTTP\nnotifications → Send Email]
    N --> R[Code resumo +\nMySQL insert em\nworkflow_execution_logs]
```

### Checklist de detalhes fáceis de esquecer no WF-2

- [ ] Concorrência do workflow = **1** (evita processar o mesmo lote em paralelo).
- [ ] Node Stage 0 com **Always Output Data ON** (senão o IF nunca recebe o caso "não processado").
- [ ] Log `processing` (Query C) gravado **antes** de qualquer move.
- [ ] Classificador (código D) é **o mesmo** nos Stages 1 e 3 — copie/cole idêntico.
- [ ] Referências cruzadas usam `$('Explodir mensagens').item.json` e `$('params').first().json`.
- [ ] Todo caminho termina num log (Query E) com o `status` correto: `quarantined`, `success` ou `pending_review`.

---

## Ordem geral de montagem e validação

| Passo | O quê | Como validar |
|-------|-------|--------------|
| 1 | Pré-requisitos (credenciais, env vars) | HTTP de teste ao imap-agent retorna 200 |
| 2 | WF-1 completo | `mail_folders` populada após execução manual |
| 3 | WF-4 completo | log em `workflow_execution_logs` |
| 4 | WF-3 completo | simular webhook manual e conferir `applied=TRUE` |
| 5 | WF-2 espinha (1–6) | itens saindo no Loop |
| 6 | WF-2 stages 0–1 (spam) | e-mail de teste vai para quarentena + log |
| 7 | WF-2 branches A e B | domínio conhecido roteia; desconhecido gera pendência |
| 8 | WF-2 lembrete + resumo | Query H retorna e dispara e-mail |
| 9 | Regras de configuração (GAP-17, GAP-26) | regra bypass ativa; shadow mode nos 60 primeiros dias |

> **Shadow mode (GAP-26)**: nos primeiros 60 dias, o move de spam (Etapa 2, nó de quarentena) aponta para `_Shadow` em vez de `_Quarentena` — compare com os logs antes de ativar o fluxo destrutivo.
