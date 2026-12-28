# Gerar um snapshot certificado

Um snapshot certificado é uma pasta com `mongo.archive.xz`, `postgres.dump` e
`manifest.json`. O comando `certify` calcula todos os resultados a partir do
espelho CVM/B3 do MongoDB. O PostgreSQL da instalação de origem não é lido, e a
carteira pessoal e os estados operacionais ficam fora do snapshot.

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
| `-SourceSnapshot` | Recalcular a partir do MongoDB de um snapshot certificado |
| `-AsOf` | Data de referência do cálculo, em ISO 8601 com fuso. Padrão: agora |
| `-OutputRoot` | Outra pasta de saída |

## Linux

É necessário acesso direto à rede bridge do Docker.

```sh
uv run --frozen python scripts/distribution_snapshot.py certify \
  --source-container project-smaug-local-mongo-1 --output /data/snapshots/new
```

## Etapas

1. Copia do espelho as quatro coleções públicas para um MongoDB descartável. De
   cada fonte e ano, leva somente a última revisão admitida, a mesma que a
   análise lê. Revisões substituídas continuam intactas na origem.
2. Remove da cópia notas de aprovação e metadados de caminhos e máquina.
3. Migra um PostgreSQL vazio, calcula o universo completo e as séries diárias
   sem acesso a arquivos financeiros ou à rede externa, e executa o `doctor`.
4. Exporta os dois bancos e restaura o par em bancos vazios.
5. Compara a cobertura e os hashes de todas as linhas públicas e executa o
   `doctor` novamente.

O destino só é criado depois da última etapa. Em caso de falha, a pasta
`<destino>-work` conserva os logs e os dumps rejeitados são removidos. Os
bancos descartáveis são removidos nos dois casos.

As escritas no MongoDB de origem ficam bloqueadas durante a cópia de
`raw_ingestions`, `ingestion_validations` e `source_input_archives`. Se o
processo for encerrado à força nesse intervalo, confira o estado de `fsyncLock`
antes de retomar as escritas.

## Verificar e reutilizar

```sh
uv run --frozen python scripts/distribution_snapshot.py verify /data/snapshots/new
```

O snapshot pode ser reutilizado enquanto a revisão Alembic, o contrato de
cálculo, o parser de fontes e as versões principais dos bancos forem os mesmos.
O commit e o hash do produtor registram apenas a origem.

O manifesto atual usa o formato 3. Snapshots dos formatos 1 (com um segundo
recálculo) e 2 (com aprovação manual) continuam válidos.

Para preparar o ZIP, siga o [guia de desenvolvimento](development.md).
