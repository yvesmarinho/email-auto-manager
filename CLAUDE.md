# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Visão Geral do Projeto

**Projeto**: `email-auto-manager`
**Descrição**: Workflow N8N de gerenciamento automatizado de caixa postal de e-mail.
**Domínio**: programming | **Linguagem**: python
**Criado em**: 2026-07-12T15:01:49Z

## Comandos Frequentes

```bash
# Instalar dependências
make install-deps

# Rodar testes
make test

# Lint e formatação
make lint && make format

# Encerrar sessão (valida integridade do projeto)
make session-end

# Carregar MCP servers
make mcp

# Limpar arquivos gerados
make clean
```

## Ambiente

- Python 3.12+ gerenciado por `uv`
- Ambiente virtual em `.venv/`
- Dependências em `pyproject.toml`

## Estrutura do Projeto

```
email-auto-manager/
├── .claude/            # Claude Code: commands e skills
├── .editor/            # Configurações de IDE/editor e integrações de agentes de IA
                          (geradas automaticamente, agnóstico de ferramenta/editor específico)
├── .git-hooks/         # Hooks personalizados para Git (gerados automaticamente)"
├── .github/            # Workflows e ações para CI/CD (gerados automaticamente)
├── .memory/            # Memória e contexto de agentes"
├── .secrets/           # Credenciais locais (não versionado, chmod 700)
├── .specify/           # Configurações específicas do projeto (geradas automaticamente)
├── .vscode/            # VS Code: settings, MCP, extensions
├── docs/               # Documentação geral do projeto
├── docs/architecture/  # Documentos de arquitetura e design
├── docs/bugs/          # Repositório de bug reports (obrigatório para cada erro encontrado)
├── docs/debates/       # Documentação de debates técnicos
├── docs/guides/        # Guias de como fazer tarefas comuns e boas práticas
├── docs/reference/     # Documentação de referência (fluxos de sessão, integrações)
├── docs/SESSIONS/      # Logs de atividades por sessão (subdiretórios YYYY-MM-DD/)
├── schemas/            # Contratos JSON de saída versionados por SemVer (schemas/<dominio>-schema-v<major>.json),
                          com campo schema_version obrigatório
├── scripts/            # Scripts de automação
├── src/                # Código-fonte
├── tests/              # Testes automatizados (pytest)"
├── tmp/                # Arquivos temporários e logs (não versionados)"
├── pyproject.toml      # Metadados do projeto Python, dependências, configurações (black, ruff, mypy)"
├── Makefile            # Targets convenientes (make setup, make test, make dev, make format)"
└── .gitignore          # Excluir .secrets/, tmp/, *.pyc, .venv/, __pycache__/"


```

## Sessões de Trabalho

Documentar atividades em `docs/SESSIONS/YYYY-MM-DD/`:
- `SESSION_RECOVERY_YYYY-MM-DD.md` — contexto inicial
- `DAILY_ACTIVITIES_YYYY-MM-DD.md` — log incremental
- `FINAL_STATUS_YYYY-MM-DD.md` — estado ao encerrar

## Regras de Desenvolvimento

- Nunca commitar arquivos em `.secrets/`
- Seguir Conventional Commits: `feat`, `fix`, `docs`, `chore`, etc.
- Rodar `make lint` antes de cada commit

<!-- SPECKIT START -->
For additional context about technologies to be used, project structure,
shell commands, and other important information, read the current plan
<!-- SPECKIT END -->
