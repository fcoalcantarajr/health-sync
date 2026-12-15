# health-sync

Substituto caseiro do HealthAPI: um **Atalho do iOS** lê o Apple Health e envia para este serviço, que guarda num bucket do Railway e expõe os dados ao Claude por **MCP** (somente leitura).

```
iPhone (Atalho) ──POST /ingest──▶ health-sync (Railway) ──▶ bucket S3
Claude ──────────── /mcp ────────▶ health-sync ◀────────────┘
```

## Pacote básico

| Métrica | Tipo no payload | Agregação diária |
|---|---|---|
| Passos | `steps` | soma |
| FC em repouso | `resting_hr` | média (bpm) |
| VFC (SDNN) | `hrv` | média (ms) |
| Sono | `sleep` | minutos dormindo/na cama/acordado e por estágio; a noite pertence à manhã em que terminou |
| Treinos | `workouts` | lista do dia |

Reenviar os mesmos dados é seguro: cada amostra tem chave `início|fim|origem` e é sobrescrita, não duplicada.

## Endpoints

- `GET /health` — público.
- `POST /ingest` — `Authorization: Bearer $INGEST_TOKEN`. Corpo até 5 MB. Formato em [docs/atalho.md](docs/atalho.md).
- `/mcp` — só `Authorization: Bearer $MCP_TOKEN` (no claude.ai: conector personalizado, autenticação "API key" enviada como Bearer). Token na URL não é aceito.

Ferramentas MCP: `get_health_overview`, `get_daily_summary`, `get_sleep`, `get_workouts`, `get_trend`.

## Variáveis de ambiente

| Variável | Origem |
|---|---|
| `INGEST_TOKEN`, `MCP_TOKEN` | gerar aleatórios e distintos |
| `TZ_NAME` | opcional, padrão `America/Fortaleza` |
| `BUCKET`, `ENDPOINT`, `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY`, `REGION` | referências ao bucket do Railway |
| `PORT` | injetada pelo Railway |

## Desenvolvimento

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

Instruções para agentes de código (e o fluxo de branch, PR e deploy) em [AGENTS.md](AGENTS.md).

## Limitações conhecidas

- O iOS bloqueia o Health com o iPhone travado: automações em segundo plano podem falhar. Rode o atalho com o telefone desbloqueado ou aceite lacunas (o reenvio seguinte cobre).
- Plano Free do Railway: o serviço dorme sem tráfego e acorda na próxima requisição (primeira chamada mais lenta).
