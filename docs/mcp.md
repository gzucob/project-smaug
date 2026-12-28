# MCP

[README](../README.md) · [Instalação](installation.md) · [MCP](mcp.md) · [Desenvolvimento](development.md)

<!-- BEGIN SMAUG SETUP GUIDE -->

O MCP consulta a API local diretamente. Você pode usar o MCP sem abrir o painel no navegador.
Inicie os serviços do Smaug e o container MCP com
`docker compose -p smaug-compose -f app/.smaug/active.yaml up -d mcp` na pasta da instalação.
Para desligá-lo, use `docker compose -p smaug-compose -f app/.smaug/active.yaml stop mcp`.
Configure um servidor de transporte stdio no seu cliente. Use `docker`
como executável e substitua o caminho abaixo pelo caminho absoluto do arquivo
`app/.smaug/active.yaml` da instalação. No Windows use barras normais no JSON,
por exemplo `C:/Smaug/app/.smaug/active.yaml`.

```json
{
  "mcpServers": {
    "smaug": {
      "command": "docker",
      "args": ["compose", "-p", "smaug-compose", "-f", "/caminho/Smaug/app/.smaug/active.yaml", "exec", "-T", "mcp", "smaug-mcp"]
    }
  }
}
```

Para testar na pasta da instalação, execute
`docker compose -p smaug-compose -f app/.smaug/active.yaml exec -T mcp smaug-mcp`.
O processo aguarda mensagens do cliente pela entrada padrão; cada conexão executa
seu próprio processo no container ativo.

### Ferramentas disponíveis

| Ferramenta | Função |
|---|---|
| `get_setup_guide` | Consultar o guia de instalação, inclusive sem a API disponível |
| `get_service_status` | Verificar a disponibilidade da API e dos dados |
| `list_portfolio` | Listar os tickers favoritados |
| `list_analysis_summaries` | Listar os resumos das análises persistidas |
| `get_ticker_analysis` | Consultar a análise de um ticker |
| `get_price_history` | Consultar o histórico de preços |
| `get_dividend_history` | Consultar o histórico de proventos |
| `get_shareholding_position` | Consultar a composição acionária |

O MCP é de consulta: não instala, atualiza, ingere dados ou altera os bancos.
Para iniciar os serviços, repita o comando de instalação na mesma pasta.

Exemplos de pedidos no cliente: “Consulte a análise de PETR4” e
“Mostre o histórico de proventos de BBAS3”.

<!-- END SMAUG SETUP GUIDE -->
