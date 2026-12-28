# health-sync

Substituto caseiro do HealthAPI: um **Atalho do iOS** lê o Apple Health e envia para este serviço, que guarda num bucket do Railway e expõe os dados ao Claude por **MCP** (somente leitura).

```
iPhone (Atalho) ──POST /ingest──▶ health-sync (Railway) ──▶ bucket S3
Claude ──────────── /mcp ────────▶ health-sync ◀────────────┘
```

## O que ele guarda

O servidor entende 40 tipos do Saúde, listados em [`metrics.py`](src/health_sync/metrics.py): atividade, coração, sono, respiração, corpo, audição e mobilidade. O atalho envia os 33 que o app Atalhos lê. Os outros sete, as metas, o batimento a batimento e o passado entram pela [exportação do app Saúde](docs/historico.md). Os treinos também, e os novos podem vir pelo atalho com o app gratuito Actions ([docs/atalho.md](docs/atalho.md#treinos-pelo-app-actions)). O que falta para substituir o HealthAPI está em [docs/paridade-healthapi.md](docs/paridade-healthapi.md).

| Tipo de dado | Regra do dia |
|---|---|
| Totais (energia, minutos de exercício) | soma |
| Passos, distância e lances de escada | soma, contando um só aparelho em cada 15 minutos: o Watch ou, sem ele, o iPhone |
| FC | média em que cada leitura pesa o tempo que representa; menor e maior valor |
| Outras leituras (VFC, peso, velocidade ao caminhar) | média, menor e maior valor |
| FC em repouso e FC ao caminhar | a leitura mais nova do dia em cada relógio |
| Som ambiente e dos fones | média da energia do som, em que cada leitura pesa o tempo que durou; menor e maior valor |
| Sono, temperatura do pulso e distúrbios respiratórios | contam na noite em que terminam |
| Alertas e horas em pé | contagem |
| Treinos | lista do dia |

Reenviar os mesmos dados é seguro: cada amostra tem a chave `início|fim|origem` e é sobrescrita, não duplicada. Quando o atalho diz que o envio não tem falhas, o servidor também apaga, entre a primeira e a última amostra, o que o Saúde juntou ou apagou.

## Endpoints

- `GET /health` — público.
- `POST /ingest` — `Authorization: Bearer $INGEST_TOKEN`. Corpo até 5 MB. Formato em [docs/atalho.md](docs/atalho.md).
- `GET /ingest/recent?minutes=60` — mesmo token; responde `recent` se todos os tipos foram enviados há menos de 60 minutos, senão `due`. Serve para um atalho não reenviar tudo a cada vez que a automação dispara. Com um `group=steps,distance` por envio que o atalho faz, o `due` traz também o número dos que já chegaram inteiros nesse prazo (`due [1] [3]`), e o atalho envia só os outros.
- `/mcp` — `Authorization: Bearer $MCP_TOKEN` (no claude.ai: conector personalizado, autenticação "API key" enviada como Bearer). O token na URL não é aceito.
- `/mcp/<segredo>` — para cliente que não manda cabeçalho, como o ChatGPT, que só aceita OAuth ou nenhuma autenticação. O endereço é a própria senha: quem o tiver lê os dados. O segredo sai do `MCP_TOKEN` por HMAC, então não revela o token, e trocar o token troca o endereço. O log de acesso o mostra como `/mcp/<hidden>`. Para copiá-lo sem que apareça na tela: `uv run health-sync secret-url --url https://<host>` (pede o `MCP_TOKEN` sem eco, confere que o endereço responde e o põe na área de transferência). No ChatGPT: Configurações › Apps › Criar, autenticação "Nenhuma".

Ferramentas MCP: `get_health_overview`, `get_daily_summary`, `get_weekly_summary`, `get_trend`, `get_samples`, `get_latest`, `get_sleep`, `get_workouts`, `get_workout_heart_rate`, `get_heartbeats` e `get_circadian_windows` (previsões de um app de ritmo circadiano, não dados do Saúde).

## Variáveis de ambiente

| Variável | Origem |
|---|---|
| `INGEST_TOKEN`, `MCP_TOKEN` | gerar aleatórios e distintos |
| `TZ_NAME` | opcional, padrão `America/Fortaleza` |
| `BUCKET`, `ENDPOINT`, `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY`, `REGION` | referências ao bucket do Railway |
| `EMBALO_URL`, `EMBALO_KEY` | opcionais, sempre as duas: o endereço do Embalo e a chave *Protection Bypass for Automation* do projeto dele na Vercel. Com elas, cada envio com treinos avisa o Embalo dos dias treinados, sem mais nenhum dado |
| `PORT` | injetada pelo Railway |

## Desenvolvimento

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

Para saber se a sincronização está em dia, sem mudar nada: `uv run health-sync doctor`, explicado em
[docs/doctor.md](docs/doctor.md).

Instruções para agentes de código (e o fluxo de branch, PR e deploy) em [AGENTS.md](AGENTS.md).

## Limitações conhecidas

- O que entra pela exportação do app Saúde não chega sozinho: só fica em dia quando alguém exporta e importa de novo.
- O iOS bloqueia o Health com o iPhone travado: automações em segundo plano podem falhar. Rode o atalho com o telefone desbloqueado ou aceite lacunas (o reenvio seguinte cobre).
- Plano Free do Railway: o serviço dorme sem tráfego e acorda na próxima requisição (primeira chamada mais lenta).
