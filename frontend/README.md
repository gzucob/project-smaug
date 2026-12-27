# Frontend do Smaug

Interface web da aplicação: Next.js 16, React 19, Tailwind CSS v4 e TypeScript.
Consulta as análises persistidas pela API; não calcula indicadores financeiros.

Para instalar o Smaug, use o [guia de instalação](../docs/installation.md).
Para preparar os bancos e iniciar a API pelo código, consulte o
[guia de desenvolvimento](../docs/development.md#trabalhar-no-código).

## Executar pelo código

Na raiz do repositório, com a API em execução:

```bash
docker compose -p project-smaug-local up -d --build frontend
```

Acesse <http://localhost:3000>. O Compose conecta o frontend à API pelo nome
`backend` na rede Docker.

## Verificar alterações

```bash
uv run --frozen python scripts/quality/pre_push.py
```

O gate executa as verificações JavaScript em um container descartável.
As regras de componentes, dados e identidade visual estão em [AGENTS.md](AGENTS.md).
O site de downloads fica em `website/`, separado desta aplicação.
