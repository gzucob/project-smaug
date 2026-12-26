# Smaug

Análise fundamentalista de ações da B3, com dados públicos da CVM e da B3.
Consulte indicadores, demonstrações financeiras, preços, proventos e composição
acionária em uma base local.

[Instalação](docs/installation.md) · [MCP](docs/mcp.md) · [Desenvolvimento](docs/development.md)

## Instalar

O Smaug usa Docker Compose. Quando o pacote estiver publicado no
[site de downloads](https://gzucob.github.io/project-smaug/), extraia o ZIP,
inicie o Docker e siga o [guia de instalação](docs/installation.md).
O mesmo arquivo atende Windows, macOS e Linux.

| Versão | Inclui |
|---|---|
| **Completo** (`full`) | Interface web, API, MCP e bancos de dados |
| **Backend** (`backend`) | API, MCP e bancos de dados, sem interface web |

A aplicação lê os dados do PostgreSQL assim que a instalação termina.
O MongoDB e a sincronização com CVM e B3 são preparados em segundo plano.

## Usar e atualizar

Guarde a pasta extraída. Repita o comando de instalação para iniciar os
serviços e use o script de atualização do seu sistema para confirmar novas versões.

## MCP

O [guia do MCP](docs/mcp.md) explica como conectar o cliente ao serviço
Compose nas duas edições.

## Desenvolvimento

Para executar pelo código ou trabalhar no site de downloads, consulte o
[guia de desenvolvimento](docs/development.md).

## Licença

Licenciado sob a [Apache License 2.0](LICENSE).
