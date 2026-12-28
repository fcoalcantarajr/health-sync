# Conferir a sincronização (`health-sync doctor`)

O `doctor` responde se a sincronização está em dia e diz o que **não** dá para provar. Ele roda no
Mac, sem IA, e só lê: não envia, não apaga e não conserta nada.

```bash
uv run health-sync doctor --url https://<serviço>
```

O `MCP_TOKEN` vem do ambiente. Não o escreva no comando: ele ficaria no histórico do terminal.

Cada linha traz um estado, a evidência mínima e o próximo passo:

| Estado | O que quer dizer |
|---|---|
| `ok` | há prova de que está certo |
| `atenção` | há prova de que algo falta ou está diferente |
| `inconclusivo` | falta prova. Não é acerto nem erro |

O comando termina com 0 se nada pede atenção, 1 se algo pede e 2 se não conseguiu ler o servidor.
O resultado não traz token, endereço nem valores, mas fala da sua saúde: **não o publique**.

## O que ele olha sempre

- **Versão:** a última que o atalho informou. Ela só chega quando um envio termina, então não prova
  qual está instalada no iPhone.
- **Último recebimento e última conclusão:** são coisas diferentes. Um envio que parou no meio muda o
  primeiro e não a segunda.
- **Última previsão circadiana**, para quem manda esse arquivo: pede atenção com mais de 24 horas.
- **Tipos sem dado e unidades desconhecidas.** Quem não tem algum tipo usa a lista
  `local/skip-types.txt`, a mesma do gerador do atalho, ou `--skip-file`.

## Grupo por grupo (`--requests`)

O servidor guarda a hora em que recebeu cada tipo, mas não de qual execução ela veio. Quem mostra
isso é o registro de requisições da hospedagem. Exporte-o para um JSON, com a hora em que cada
requisição **terminou**, a duração em milissegundos e o tamanho da resposta:

```json
{
  "since": "2026-12-17T09:00:00Z",
  "until": "2026-12-17T11:00:00Z",
  "requests": [
    {"timestamp": "2026-12-17T10:00:05Z", "method": "GET", "path": "/ingest/recent",
     "http_status": 200, "total_duration": 40, "tx_bytes": 3, "client_ua": "BackgroundShortcutRunner"}
  ]
}
```

No Railway, são as colunas de mesmo nome do registro HTTP, filtradas por `path=/ingest*`. `since` e
`until` são o período pedido, não a hora da primeira e da última linha. Peça só essas colunas: as
outras trazem o IP de quem chamou.

Com o registro, cada grupo da última execução é `ok` se os tipos dele chegaram juntos, dentro de um
único envio, ou se foi reaproveitado e o servidor disse isso ao atalho. Se falta, o `doctor` separa
**não foi enviado** (nada chegou) de **foi enviado e não registrado** (chegou, e o servidor não
guardou). Quando há mais de uma explicação, fica `inconclusivo`.

## Os números (`--export` ou `--reference`)

O servidor sozinho não prova que um número é o do app Saúde. Há duas provas de fora:

- `--export exportar.zip`: o arquivo que o app Saúde exporta (veja [historico.md](historico.md)). Os
  totais dele são calculados pela **mesma regra** do servidor. Isso prova que os dados chegaram
  inteiros, não que a regra é a do app.
- `--reference referencia.json`: dias copiados da tela do app Saúde. Prova as duas coisas.

```json
{
  "source": "app Saúde, tela de cada tipo",
  "collected_at": "2026-12-17T09:00:00-03:00",
  "timezone": "America/Fortaleza",
  "types": {
    "steps": {"first": "2026-12-14", "last": "2026-12-15", "days": {"2026-12-14": 1000}}
  }
}
```

`first` e `last` são os dias que você olhou. Um dia desse intervalo fora de `days` quer dizer que o app
não mostra nada nele. O dia da coleta não entra, porque ainda não tinha acabado. Sem origem, hora da
coleta, fuso ou intervalo, a referência não vale.

Só entram os dias que a referência cobre, até `--days` (30 por padrão). Dia a mais, dia a menos e
valor fora da tolerância são desvios. A tolerância é de 2% ou um mínimo por tipo, o que for maior;
lances de escada aceitam 1 de diferença, sono 5 minutos, e contagens de eventos, nenhuma. Se não há
dado dos dois lados, fica `inconclusivo`. Treinos e batimentos não são comparados.

## Sem acesso ao token (`--answers`)

Quem só lê o servidor por outro cliente MCP pode salvar as respostas e passar o arquivo no lugar de
`--url`:

```json
[
  {"tool": "get_health_overview", "arguments": {}, "answer": {}},
  {"tool": "get_trend", "arguments": {"metric": "steps", "days": 30, "end_date": "2026-12-15"},
   "answer": {"series": []}}
]
```

Elas valem para a hora em que foram lidas, e é isso que a primeira linha do resultado diz.
