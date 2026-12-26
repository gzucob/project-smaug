# Desenvolvimento e operação

[README](../README.md) · [Instalação](installation.md) · [MCP](mcp.md)

Este documento cobre a execução pelo código, operação avançada e desenvolvimento.

## Operação

As duas versões usam o mesmo backend Python, MongoDB para o espelho CVM/B3 e
PostgreSQL para as análises. A versão `full` acrescenta o frontend Next.js.
O MCP consulta a API nas duas versões.

```text
docker compose -p smaug-compose -f .smaug/active.yaml ps
docker compose -p smaug-compose -f .smaug/active.yaml logs api
docker compose -p smaug-compose -f .smaug/active.yaml --profile full stop
```

Use esses comandos na pasta extraída. Para portas personalizadas, defina
`API_PORT` e `WEB_PORT` antes da instalação inicial. Preserve os volumes e
o diretório `.smaug`. Consulte o [guia de instalação](installation.md)
para iniciar, retomar e atualizar o Smaug.

## Trabalhar no código

A branch padrão de desenvolvimento é `develop`. Crie branches de trabalho a
partir dela e abra as PRs com destino a `develop`; cada fase do plano de
implementação corresponde a um commit e uma PR, integrada com squash.

Para publicar, abra uma PR de `develop` para `main` e integre com **merge
commit**, preservando as duas branches. Após o sucesso do CI do push na
`main`, a release é publicada automaticamente. Antes do próximo ciclo,
sincronize `develop` com a `main` publicada, preservando o histórico compartilhado.
As duas branches executam CI; somente a `main` publica versões estáveis.

O [plano de instalação com bases preparadas](prepared-database-installation-plan.md)
registra as fases futuras. Sua documentação não significa que as fases de
ingestão, análise, empacotamento ou atualização já estejam implementadas.

Pré-requisitos: Git, Python 3.13, uv e Docker com Compose v2. Para o frontend
ou o site de downloads, use Node.js 24 e npm. Leia o [AGENTS.md](../AGENTS.md)
e as regras do diretório alterado.

```bash
git clone https://github.com/gzucob/project-smaug.git
cd project-smaug
uv sync --frozen
cp .env.example .env
docker compose up -d
uv run alembic upgrade head
uv run smaug prepare
uv run uvicorn smaug.entrypoints.api:app --host 127.0.0.1 --port 8000
```

Ajuste as conexões em `.env` conforme as portas do Compose de desenvolvimento.
`smaug prepare` é o comando Python de preparação dos dados.

Em outro terminal, para o frontend:

```bash
cd frontend
cp .env.example .env.local
npm ci
npm run dev
```

Acesse <http://localhost:3000>. A API deve continuar em execução em outro terminal.
`frontend/.env.local` define a URL da API; o valor padrão é
`NEXT_PUBLIC_API_BASE=http://localhost:8000`.

As ferramentas de manutenção permitem investigação pontual:

```bash
uv run smaug ingest --help
uv run smaug analyze --help
uv run smaug doctor --all
uv run smaug ingestion-runs --limit 10
uv run smaug ingestion-resume --run-id RUN_ID
uv run smaug formulas
uv run smaug formulas pe_basic --json
```

Na pasta da instalação, execute os comandos da CLI com o serviço `cli`.
Por exemplo, use `docker compose -p smaug-compose -f .smaug/active.yaml run --rm --no-deps cli doctor --all`.

Depois de migrar uma instalação que já tem análises, execute
`docker compose -p smaug-compose -f .smaug/active.yaml run --rm --no-deps cli publish-sections` para preencher dividendos e composição acionária a
partir do espelho local. No checkout, use `uv run smaug publish-sections`.
O comando pode ser executado novamente. Snapshots novos já incluem essas seções.
O `sync-updates` publica alterações de registros brutos e decisões de validação
que afetam as seções.

A API documenta seus contratos em `/docs`. `/health` identifica o processo e o
commit. `/ready` verifica a conexão com os dois bancos, confere a migração do
PostgreSQL e informa se há análises publicadas. A checagem do MongoDB usa um
`ping` e funciona com as coleções vazias.

As consultas de análises, preços, dividendos, composição acionária e revisão da
interface usam resultados publicados no PostgreSQL. A ingestão, a validação e a
preparação desses resultados usam o espelho bruto do MongoDB.

Para desenvolver o MCP a partir do checkout, mantenha a API em execução e rode
`uv run smaug-mcp`. `MCP_API_BASE_URL` seleciona a API. O transporte é stdio;
stdout fica reservado ao protocolo. O guia offline pode ser consultado pela
ferramenta `get_setup_guide` ou pelo recurso `smaug://setup`.

## Verificar alterações

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run lint-imports --no-cache
uv run pytest
uv run python scripts/render_setup_guide.py --check
```

O teste de retenção PostgreSQL requer `SMAUG_TEST_POSTGRES_URI` apontando para
um PostgreSQL de teste e cria um schema isolado. A verificação dos índices de
ingestão usa `SMAUG_TEST_MONGO_URI` e cria um banco MongoDB isolado.
Para alterações no frontend,
execute também `npm test`, `npm run typecheck` e `npm run build` dentro de
`frontend`.

O gate de pre-push usa Docker, Node.js 24 com npm e uv. Após executar
`npm ci` em `frontend`, `website` e `scripts/quality`, use o Chromium do
Playwright para os testes de interação. Instale o navegador com
`npx playwright install chromium` em `frontend`. No Windows, o gate também
pode usar o Microsoft Edge já instalado. O gate roda uma vez por push com
atualizações de referências e valida a árvore de trabalho atual, inclusive
alterações ainda não commitadas. Para executá-lo manualmente:

```bash
uv run --frozen python scripts/quality/pre_push.py
```

Todos os testes precisam passar. Cada arquivo com comportamento executável
precisa de testes unitários para os resultados principais. Use o relatório de
cobertura por arquivo para localizar lacunas. O gate sobe e limpa bancos
descartáveis. Com o gate verde, instale o hook versionado com
`git config --local core.hooksPath .githooks`.

## Distribuição com Docker Compose

O workflow manual **Build Compose ZIP for testing** usa um snapshot certificado
e gera o artefato `installer-compose` em `develop`. Ele usa tags de teste
para as imagens e preserva as releases e o Pages. A validação restaura
o PostgreSQL no Linux AMD64 e ARM64 com a sincronização automática desativada.
O [guia do pacote](compose-release.md) descreve o build e os testes.

A promoção completa usa o mesmo ZIP, o arquivo do MongoDB em separado,
o manifesto de execução e os respectivos checksums. Para publicar somente
software, use `Release scope: software` na promoção. Essa opção gera
`smaug-runtime.json` sem snapshot e mantém o site e o instalador existentes.

## Site de downloads

`website/` usa React, TypeScript, Vite e Tailwind. O site é estático e não depende
dos bancos ou da API local do Smaug. A marca carrega a mesma fonte Geist do navbar
da aplicação; o arquivo fica em `website/src/assets/` e sua licença em
`website/public/fonts/OFL.txt`.

### Executar localmente

Com Node.js 24 instalado, a partir da raiz do repositório:

```bash
cd website
npm ci
npm run dev
```

Abra <http://localhost:5173/project-smaug/>. Para verificar e visualizar o build:

```bash
npm test
npm run build
npm run preview
```

A prévia fica em <http://localhost:4173/project-smaug/>. Por padrão, os downloads
ficam desabilitados. Para preenchê-los com os arquivos da última release publicada,
execute `npm run prepare:release` antes do build. Esse comando consulta o GitHub e
atualiza `website/public/release.json`; ele exige o ZIP Compose, o arquivo do MongoDB, o manifesto e os checksums.

### Publicar no GitHub Pages

1. No repositório, selecione **Settings → Pages → Source → GitHub Actions**.
2. Exija `Regressions` em `develop` e `Main promotion` em `main`. Configure
   `main` para exigir que o PR esteja atualizado com a base. No ambiente
   `main-no-release`, exija `gzucob` como único revisor, permita que ele aprove
   suas próprias execuções e desabilite o bypass administrativo.
3. Abra o PR de `develop` para `main`. Em uma promoção sem publicação, aplique
   a label `no-release` e inclua exatamente uma linha `No-release reason: ...`
   no corpo. Aguarde as regressões selecionadas e a aprovação de `gzucob` na
   execução atual. Use esse caminho na primeira promoção do fluxo novo.
4. Aguarde `Main promotion` no PR e faça merge com um merge commit. No fluxo
   com publicação, `Main promotion` também exige as regressões completas e a
   validação do ZIP Compose com o snapshot certificado indicado por
   `SMAUG_PREPARED_SNAPSHOT_RUN_ID`.
5. Acompanhe **Publish validated release** no commit de merge. Em `no-release`,
   confira que a identificação do candidato passou e que os jobs de ativação e
   Pages ficaram como `skipped`. Em uma publicação, confira a verificação da
   release e do Pages ou, caso ela falhe, o resultado do rollback.

Antes e depois de uma promoção sem publicação, compare a release apontada
como `latest`, o deploy bem-sucedido do ambiente `github-pages` e a versão
do manifesto público. Os três valores devem permanecer iguais. Em uma
publicação, a tag da release e a versão do manifesto devem corresponder ao
candidato registrado pelo PR.

```bash
gh api repos/gzucob/project-smaug/releases/latest --jq .tag_name
gh api 'repos/gzucob/project-smaug/deployments?environment=github-pages&per_page=30' \
  --jq '.[] | [.id, .sha] | @tsv' |
  while read -r id sha; do
    status=$(gh api "repos/gzucob/project-smaug/deployments/$id/statuses" --jq '.[0].state')
    if [ "$status" = success ]; then
      printf '%s %s\n' "$id" "$sha"
      break
    fi
  done
curl -fsSL https://gzucob.github.io/project-smaug/release.json | jq -r .version
```
