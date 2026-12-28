# Gerar um snapshot certificado

Um snapshot certificado é uma pasta com `mongo.archive.xz`, `postgres.dump` e
`manifest.json`. O comando `certify` calcula todos os resultados em um PostgreSQL
vazio, lendo o espelho CVM/B3 do MongoDB. O PostgreSQL da instalação de origem
não é lido, e a carteira pessoal e os estados operacionais ficam de fora.

Evite ingestões durante o processo. Uma atualização que altere o espelho faz a
certificação falhar no fim. Para impedir a atualização automática, pare a API:
`docker compose -p project-smaug-local stop backend`.

## Windows

Com o Docker Desktop e o MongoDB do `project-smaug-local` em execução:

```powershell
pwsh scripts/snapshot/certify.ps1
```

O script executa a certificação em um contêiner Linux e grava o resultado em
`.artifacts/snapshots/`. Ele certifica o commit atual; alterações sem commit em
código geram um aviso e ficam de fora.

| Opção | Uso |
|---|---|
| `-SourceContainer` | Outro contêiner MongoDB com o espelho no banco `smaug` |
| `-AsOf` | Data de referência do cálculo, em ISO 8601 com fuso. Padrão: agora |
| `-OutputRoot` | Outra pasta de saída |

## Linux

É necessário acesso direto à rede bridge do Docker.

```sh
uv run --frozen python scripts/distribution_snapshot.py certify \
  --source-container project-smaug-local-mongo-1 --output /data/snapshots/new
```

## Etapas

1. Confere se o espelho está completo, contém somente fontes públicas, não tem
   documentos pendentes de ingestão nem metadados privados. De cada fonte e ano,
   seleciona a última revisão admitida, a mesma que a análise lê.
2. Migra um PostgreSQL vazio, calcula o universo completo e as séries diárias
   sem acesso a arquivos financeiros ou à rede externa, e executa o `doctor`.
3. Exporta o PostgreSQL, restaura em outro banco vazio e compara a cobertura e
   os hashes de todas as linhas.
4. Exporta as coleções públicas do MongoDB sem as revisões substituídas, confere
   as contagens e verifica se o espelho mudou desde o início.

O destino só é criado depois da última etapa. Em caso de falha, a pasta
`<destino>-work` conserva os logs, e os dumps rejeitados são removidos. Os bancos
descartáveis são removidos nos dois casos.

A certificação não altera documentos do MongoDB de origem nem restaura o dump do
MongoDB. O instalador confere o SHA-256 e as contagens ao restaurá-lo. O arquivo
reúne um dump comprimido por coleção, lidos em sequência pelo instalador.

## Verificar e reutilizar

```sh
uv run --frozen python scripts/distribution_snapshot.py verify /data/snapshots/new
```

O snapshot pode ser reutilizado enquanto a revisão Alembic, o contrato de
cálculo, o parser de fontes e as versões principais dos bancos forem os mesmos.
O commit e o hash do produtor registram apenas a origem.

O manifesto atual usa o formato 3. Nele, a identidade das linhas das fontes vem do
SHA-256 de cada arquivo original e das contagens de linhas. Snapshots dos formatos 1 (com um segundo
recálculo) e 2 (com aprovação manual) continuam válidos.

## Publicar

Com o [GitHub CLI](https://cli.github.com/) autenticado:

```sh
uv run python scripts/snapshot/release.py publish .artifacts/snapshots/NOME
```

O comando verifica a pasta, cria uma pré-release com a tag
`AAAA.MM.DD-REVISAO`, compara os tamanhos e os SHA-256 calculados pelo GitHub e
grava a tag na variável `SMAUG_SNAPSHOT_TAG` do repositório. A partir daí, o
workflow de teste e a próxima release usam esse snapshot. Para voltar a um
snapshot anterior, publique novamente a pasta dele: os arquivos não são reenviados.

Os arquivos ficam públicos. Não apague a pré-release de um snapshot usado por uma
versão publicada: as novas instalações baixam o MongoDB dela.

Para montar o pacote, siga o [guia de desenvolvimento](development.md).
