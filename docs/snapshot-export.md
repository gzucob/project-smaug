# Exportar uma revisão homologada

Para reutilizar um par já aprovado, execute somente o comando `verify` abaixo.
O formato 1 conserva as evidências de validação originais. O formato 2 vincula
a exportação à aprovação anterior. Ambos exigem a mesma revisão Alembic, versões
principais dos bancos e contratos de cálculo e leitura de fontes. O commit e o
hash do produtor registram a origem. A imagem da aplicação continua vinculada
ao código do release.

Para uma nova exportação, use contêineres Docker dedicados à homologação,
com bancos `smaug`, o esquema oficial e somente metadados públicos. Reserve
espaço para os dumps e uma tabela em JSON por vez. Confira o disco do host
e do Docker. Suspenda ingestão, atualizações e migrações nesse ambiente.
Nunca use uma instalação pessoal. Na revisão usada para homologar a base,
gere o inventário para análise pela equipe responsável.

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
do MongoDB afeta todo o servidor. A operação confere a revisão lógica, exclui
as linhas das tabelas pessoais e operacionais e recusa coleções desconhecidas
ou metadados privados. Em caso de encerramento abrupto, confira o estado de
`fsyncLock` no servidor dedicado antes de retomar as escritas. O destino deve
ser novo. Os comandos históricos `build` e `validate` são exclusivos da
qualificação completa e podem executar restaurações e cálculos financeiros.

Para preparar o ZIP, siga o [guia de desenvolvimento](development.md).
