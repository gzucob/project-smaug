# Exportar uma revisão homologada

Para reutilizar um par já aprovado, execute somente o comando `verify` abaixo.
O formato 1 conserva as evidências de validação originais. O formato 2 vincula
a exportação à aprovação anterior. Ambos exigem a mesma revisão Alembic, versões
principais dos bancos e contratos de cálculo e leitura de fontes. O commit e o
hash do produtor registram a origem. A imagem da aplicação continua vinculada
ao código do release.

Para uma nova exportação, use contêineres Docker com bancos `smaug` e o
esquema oficial. Uma instalação pessoal pode fornecer os dados públicos
com autorização do responsável para a homologação e a janela de bloqueio.
Confira o espaço no host e no Docker para os dumps e uma tabela em JSON por
vez. Suspenda ingestão, atualizações e migrações durante a operação.

O inventário e a exportação consideram apenas `raw_ingestions`,
`ingestion_validations`, `source_input_archives` e `source_input_rows` no
MongoDB. As quatro coleções são obrigatórias. O exportador recusa metadados
privados detectados nelas e exclui as demais coleções do arquivo sem alterar
a origem. O comando `inventory` usa `dbHash`, que pode bloquear escritas
durante a leitura. Execute-o na revisão usada para homologar a base.

```sh
uv run --frozen python scripts/distribution_snapshot.py inventory \
  --mongo approved-mongo --postgres approved-pg > pending.json
```

O inventário lê a origem sem conceder aprovação. Após validar a revisão no
processo de homologação, o responsável registra `status` como `approved` e
`approved_at` em ISO 8601 com fuso, preservando os demais campos. Entrega o
JSON em UTF-8 e seu SHA-256 por um canal confiável. O hash fornecido ao comando
cobre os bytes do arquivo recebido. O manifesto inclui a aprovação e o hash da
representação compacta gerada pelo modelo. Guarde a evidência original fora do
Git. Um checksum isolado não comprova quem aprovou os dados.

```sh
uv run --frozen python scripts/distribution_snapshot.py export \
  --mongo approved-mongo --postgres approved-pg \
  --approval approved.json --approval-sha256 "$APPROVAL_SHA256" \
  --output /data/snapshots/new-pair
uv run --frozen python scripts/distribution_snapshot.py verify /data/snapshots/new-pair
```

A exportação bloqueia temporariamente as escritas nos dois bancos. O bloqueio
do MongoDB afeta todo o servidor. Sob bloqueio, a operação confere a revisão
lógica, atualiza a lista de exclusões do MongoDB e omite as linhas das tabelas
pessoais e operacionais do PostgreSQL. Em caso de encerramento abrupto, confira
o estado de `fsyncLock` no servidor antes de retomar as escritas. O destino deve
ser novo. Os comandos históricos `build` e `validate` são exclusivos da
qualificação completa e podem executar restaurações e cálculos financeiros.

Para preparar o ZIP, siga o [guia de desenvolvimento](development.md).
