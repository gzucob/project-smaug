# Desenvolvimento e operação

[README](../README.md) · [Instalação](installation.md) · [MCP](mcp.md)

Este documento cobre a execução pelo código, operação avançada e desenvolvimento.

## Operação

As duas versões usam o mesmo backend Python, MongoDB para o espelho CVM/B3 e
PostgreSQL para as análises. A versão `full` acrescenta o frontend Next.js.
O MCP consulta a API nas duas versões.

```text
smaug gui
smaug installer --backend
smaug installer --api-port 18000 --web-port 13000
smaug --dir DIRETORIO installer
smaug edition backend
smaug edition full
smaug logs api
smaug logs preparation
smaug backup
smaug restore --backup DIRETORIO_DO_BACKUP
```

Portas são escolhidas na primeira instalação. Use `--dir` antes do comando
para manter instalações independentes. Cada instalação tem seus próprios
volumes; os bancos do checkout não são reutilizados. `restore` substitui os
bancos da instalação selecionada pelo conteúdo do backup.

O gerenciador preserva a configuração durante upgrades. Antes de alterar o
schema PostgreSQL, ele para os escritores e cria um backup. Uma migração
interrompida deixa o estado de recuperação salvo; `smaug upgrade` retoma a
operação pendente. Uma preparação interrompida também pode ser retomada por
`smaug installer`. O processo não apaga dados existentes para recomeçar.

A preparação descobre os arquivos anuais nos índices públicos DFP, ITR e FRE
da CVM. Cada conjunto é ingerido com seus próprios períodos e módulos; os
endpoints B3 de eventos e listagem são consultados em uma etapa separada.
Os leitores também buscam os arquivos FCA e COTAHIST necessários.
O universo usa o contrato FCA configurado na versão do backend.

Os checkpoints e o diagnóstico ficam no volume de cache. Os arquivos das
fontes são preservados por identidade de conteúdo no volume de fontes.
Uma atualização do código refaz a preparação; a ingestão existente compara a
identidade dos arquivos e evita duplicar documentos já espelhados.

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
`smaug prepare` é o comando Python de preparação dos dados; o executável nativo
`smaug` distribuído nas releases é o gerenciador da instalação Docker. Ele
encaminha os comandos Python pelo subcomando `cli`.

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

As mesmas operações podem ser executadas em uma instalação Docker com
`smaug cli`, por exemplo `smaug cli doctor --all`. Elas não são etapas manuais
da instalação normal.

Depois de migrar uma instala��o que j� tem an�lises, execute
`smaug cli publish-sections` para preencher dividendos e composi��o acion�ria a
partir do espelho local. No checkout, use `uv run smaug publish-sections`.
O comando pode ser executado novamente. Snapshots novos j� incluem essas se��es.
O `sync-updates` publica altera��es de registros brutos e decis�es de valida��o
que afetam as se��es.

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

O gate de pre-push usa Docker, Go, Node.js 24 com npm e uv. Após executar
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

## Desenvolver os instaladores

O gerenciador nativo usa Go 1.27.2 e a biblioteca padrão. Go só é necessário
para compilar ou testar o gerenciador.

```bash
cd installer
go test ./...
go vet ./...
cd ..
GITHUB_SHA=$(git rev-parse HEAD) bash scripts/installer/ci-regression.sh
```

O teste Docker cria bancos descartáveis, oferece arquivos sintéticos no formato
CVM/B3 aos leitores reais e verifica ingestão, cálculo, API, frontend, MCP,
upgrade, troca de versão, backup e restauração. Ele não depende de um dump,
do banco do desenvolvedor ou da disponibilidade das fontes externas.

Use smoke apenas para validação local e pontual durante o desenvolvimento,
sem guardar relatórios ou outros artefatos da execução.

O workflow de release publica as versões `backend` e `full` para amd64/arm64:

- Windows: executáveis `.exe` com interface gráfica e sem janela de terminal.
- macOS: aplicativos `.app` distribuídos em `.dmg`.
- Ubuntu/Debian: pacotes `.deb` com entrada no menu de aplicativos.

Os executáveis Linux também ficam disponíveis para automação.
Para execução manual no Linux, marque o arquivo como executável e selecione
explicitamente o comando desejado:

```bash
chmod +x smaug-installer-linux-amd64
./smaug-installer-linux-amd64 installer
```

Sem argumentos, ou com `gui`, o executável abre a interface do gerenciador no
navegador. O servidor temporário usa uma porta aleatória em `127.0.0.1`, uma
sessão secreta, validação de origem e uma lista fechada de ações. A preparação
continua se a aba for fechada; abra o mesmo gerenciador para acompanhar novamente.
Os detalhes são gravados em `installer-ui.log` na pasta da instalação.

| Sistema | Pasta padrão da instalação |
|---|---|
| Windows | `%APPDATA%\smaug` |
| macOS | `~/Library/Application Support/smaug` |
| Linux | `~/.config/smaug` (ou `$XDG_CONFIG_HOME/smaug`) |

Os atalhos acompanham a versão instalada. Comandos explícitos como `installer`,
`upgrade` e `mcp run` continuam operando sem abrir o navegador.

As imagens Docker são fixadas por digest e precisam permitir pull anônimo.
Os executáveis verificam o checksum do pacote interno antes de executá-lo.
O CI verifica o gerenciador nos três sistemas e os containers em Linux
amd64/arm64. Nas PRs, também gera e monta os `.dmg`, confere licença, arquitetura
e checksums, e executa os launchers nativos macOS e Windows com `--help`.
No Windows, verifica ainda abertura, arquivos da interface, sessão única e
encerramento do gerenciador nas duas versões, com um navegador de teste.
Os `.dmg` ficam disponíveis nos artefatos do CI para inspeção.

Para preparar um release, gere e certifique o snapshot com
`scripts/distribution_snapshot.py`. Compacte `manifest.json`,
`mongo.archive.xz` e `postgres.dump` na raiz de um ZIP e disponibilize o arquivo
por HTTPS. Execute **Stage a certified installer snapshot** em `develop` ou
`main` com a URL e o SHA-256 do ZIP. Defina a variável do repositório
`SMAUG_PREPARED_SNAPSHOT_RUN_ID` com o ID da execução bem-sucedida. O artefato
de transferência fica disponível por 30 dias. A montagem dos pacotes valida
o conteúdo e a compatibilidade do snapshot com o código do release.
O empacotamento `.dmg` usa `hdiutil` no runner macOS; os pacotes
`.deb` usam `dpkg-deb`, necessário no host de empacotamento. A preparação
roda na conta do usuário, depois da instalação do pacote.

### Gerar instaladores para teste

Em **Actions → Build installers for testing → Run workflow**, selecione
`develop`, informe o ID da execução de **Stage a certified installer snapshot**
e escolha um alvo. O padrão é Windows amd64. Cada alvo inclui as edições
Completo e Backend, com os checksums, na seção **Artifacts** por sete dias.
O resumo registra o commit de `develop`, a revisão da base e as imagens Docker
por digest. A mesma execução de preparação pode ser reutilizada enquanto seu
artefato estiver disponível e compatível com o código.

Confira o SHA-256 antes de rodar o instalador com Docker em um ambiente
descartável. No Windows, use uma conta separada ou uma VM para isolar o atalho
e o `PATH` da sua conta. A execução manual gera pacotes para teste no Actions.
A publicação oficial continua pelo fluxo de promoção.

Os guias de instalação e MCP, também distribuídos nos pacotes, têm uma única fonte:
`src/smaug/shared/setup_guide.md`. Após editá-la, execute
`uv run python scripts/render_setup_guide.py`.

O pacote nativo inclui o dump certificado do PostgreSQL. Assim que a API
serve os dados consolidados, o atualizador baixa `smaug-mongo.archive.xz`
da release original do instalador, verifica tamanho e SHA-256 e restaura o
MongoDB. Só depois sincroniza alterações CVM/B3 e publica novos resultados.
Uma falha preserva a base SQL; na próxima tentativa, um download completo é
reutilizado após a conferência do checksum.

Para tentar novamente agora, use `smaug cli sync-updates --force`. Se o
snapshot estiver indisponível, `smaug cli sync-updates --rebuild-mirror`
seleciona a reconstrução pela CVM/B3 e retoma a partir dos arquivos já
validados. Para reconstruir um espelho existente, use `smaug cli prepare`.

Para medir a instalação Completa no Windows amd64, use o executável e seu
checksum em uma conta descartável com Docker. `--update-timeout` requer acesso
à release publicada e às fontes públicas e espera a primeira publicação que
inclua insumos novos.

```powershell
uv run python scripts/installer/verify_prepared.py --package smaug-installer.exe --edition full --update-timeout 5400
```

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
atualiza `website/public/release.json`; ele exige todos os instaladores e checksums.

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
   validação dos instaladores com o snapshot certificado indicado por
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
