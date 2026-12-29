<!-- section:common -->
## Instalar o Smaug

O pacote `smaug-compose-VERSÃO.zip` atende Windows, macOS e Linux em AMD64 e ARM64.
O Smaug inclui o painel web, o cálculo de indicadores, a API, o MCP e as atualizações.

### Instalar o Docker Desktop

Instale o [Docker Desktop](https://docs.docker.com/desktop/setup/install/) e
aguarde a inicialização. No Linux também é possível usar Docker Engine com o
plugin Docker Compose. Confira com `docker compose version`.

Baixe o ZIP no [site do Smaug](https://gzucob.github.io/project-smaug/).
Confira o SHA-256, extraia todo o conteúdo e abra um terminal na pasta
`smaug-compose-VERSÃO`, onde estão os instaladores. Guarde a pasta inteira para as
próximas execuções. A subpasta `app` contém os arquivos internos do Smaug.

<!-- section:linux -->
### Linux e WSL

Execute `sh install-linux.sh`. Para atualizar o software, execute
`sh update-linux.sh`. No WSL, habilite a integração com a distribuição Linux
no Docker Desktop.

<!-- section:macos -->
### macOS

Execute `sh install-macos.command`. Para atualizar o software,
execute `sh update-macos.command`.

<!-- section:windows -->
### Windows

Depois de conferir o SHA-256, clique com o botão direito no ZIP, abra
**Propriedades**, marque **Desbloquear** e confirme. Sem isso, o Controle
Inteligente de Aplicativos (Smart App Control) pode bloquear o instalador. Não é
preciso desativar essa proteção.

Clique com o botão direito no ZIP e escolha **Extrair Tudo**. Abrir o instalador
dentro da janela do ZIP não funciona, porque o Windows extrai só aquele arquivo.
Na pasta extraída, execute `install-windows.bat`. Para atualizar o software,
execute `update-windows.bat`.

<!-- section:operations -->
### Retomar instalação

Repita o comando de instalação na mesma pasta para retomar uma instalação
interrompida ou iniciar os serviços novamente. Preserve os volumes Docker.
O projeto usa o nome `smaug-compose`. A interface fica em
<http://localhost:3000> e a API em <http://localhost:8000> por padrão.

<!-- section:data -->
### Atualização dos dados

O Smaug fica disponível após restaurar e validar o PostgreSQL. Em segundo plano,
o Smaug baixa o arquivo do MongoDB na primeira sincronização, restaura os dados
brutos e consulta CVM e B3, inclusive COTAHIST. As análises anteriores continuam
disponíveis até a publicação dos novos resultados. Acompanhe pelo terminal com
`docker compose -p smaug-compose -f app/.smaug/active.yaml run --rm --no-deps cli refresh-status --watch`.

<!-- section:maintenance -->
### Atualização do software

Na primeira instalação, o Smaug procura a versão estável compatível mais recente.
Se a consulta estiver indisponível, usa a versão local validada. Depois, execute
o script de atualização do seu sistema e confirme a versão no terminal.
Quando há mudanças na base, o Smaug cria uma cópia temporária e aplica as migrações
em sequência. Se houver interrupção, repita o comando de atualização e mantenha os
volumes para permitir a recuperação.

Algumas versões mudam a forma de cálculo. Nesse caso, o Smaug abre normalmente com
os resultados anteriores e recalcula tudo em segundo plano, com os dados locais. O
progresso aparece na página inicial. Se o recálculo for interrompido, ele recomeça
na próxima sincronização.

<!-- section:mcp -->
## MCP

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
