<!-- Criado em: 07/12/2026 10:52 -->
<!-- Modificado em: 07/12/2026 10:52 -->
# Bug: segredo logado em texto claro (`scripts/mem_save.py`)

- **Origem**: alerta CodeQL `py/clear-text-logging-sensitive-data` (severidade alta).
- **Causa**: `get_security_report()` (`scripts/lib/sanitize.py`) montava o relatório com
  os primeiros 20 caracteres de cada segredo detectado (o valor inteiro, se menor), e
  `mem_save.py` logava esse relatório.
- **Correção**: o relatório passa a mostrar só o tipo e a quantidade de achados — nenhum
  trecho do valor detectado vai para o log.
- **Verificação**: relatório gerado para texto com token GitHub e e-mail não contém
  nenhum dos dois valores.

## Alertas CodeQL de `src/email-mgmt/services/` (mesmo PR)

| Regra | Correção |
|---|---|
| `py/reflective-xss` (approval_service) | `esc()` caseiro trocado por `html.escape(quote=True)`; `decision_status`, `domain_name`, `decision` e `action` escapados nas respostas HTML. |
| `py/log-injection` (ambos) | helper `_log_safe()` remove `\r`/`\n` de todo dado vindo da requisição antes de logar. |
| `py/stack-trace-exposure` (ambos) | respostas 500 retornam `"erro interno"`; detalhe da exceção fica só no log. Nome de pasta inválido retorna 400 com mensagem fixa. |

Verificação: doctests dos dois serviços (10 + 13) passando; página de voto com
payload `<script>` sai escapada; rotas com falha retornam erro genérico.
