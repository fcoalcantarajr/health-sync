# AGENTS.md — health-sync

Instruções para qualquer agente de código (Codex, Claude Code, Copilot, Gemini, Cursor e outros). Este arquivo é a fonte única: `CLAUDE.md` e `GEMINI.md` só o importam. Visão geral para humanos no [README](README.md).

## O que é

Um Atalho do iOS lê o Apple Health e envia por `POST /ingest` (Bearer `INGEST_TOKEN`). O serviço grava num bucket S3 do Railway um JSON por tipo por dia local e expõe os dados, somente leitura, por MCP em `/mcp` (Bearer `MCP_TOKEN`) ou em `/mcp/<segredo>`, um endereço que é a própria senha, para o ChatGPT, que não manda cabeçalho. O segredo sai do `MCP_TOKEN` (`secret_path`), nunca aparece no log de acesso, e `uv run health-sync secret-url` o copia sem mostrá-lo.

| Arquivo | Papel |
|---|---|
| `src/health_sync/app.py` | HTTP, autenticação, limite de corpo, ferramentas MCP |
| `src/health_sync/metrics.py` | tipos do Saúde: chave, nome no app Atalhos, unidade e regra do dia |
| `src/health_sync/models.py` | payload, números em formato pt-BR, ingest em colunas |
| `src/health_sync/service.py` | gravação (upsert) e agregações de leitura |
| `src/health_sync/store.py` | `MemoryStore` (testes) e `S3Store` (produção) |
| `src/health_sync/shortcut.py` | monta e assina o Atalho com os 33 tipos que o app Atalhos lê, os treinos pelo app Actions e o CSV de janelas circadianas (opcionais) e o que guarda o token |
| `src/health_sync/apple_export.py` | lê a exportação do app Saúde no Mac e envia ao serviço |
| `src/health_sync/embalo.py` | avisa o Embalo dos dias com treino, depois de responder ao `/ingest` (opcional) |
| `src/health_sync/doctor.py` | confere a sincronização, só leitura (`uv run health-sync doctor`) |
| `docs/atalho.md` | como gerar, importar e automatizar o Atalho |
| `docs/historico.md` | como trazer o passado, os treinos, as metas e o batimento a batimento pela exportação do app Saúde |
| `docs/doctor.md` | o que o `doctor` prova, o que não prova e o formato das provas |
| `docs/paridade-healthapi.md` | o que já substitui o HealthAPI e o que falta |

## Comandos

Sempre pelo `uv`, nunca `python` ou `pip` direto:

```bash
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

A CI (`.github/workflows/ci.yml`) roda esses mesmos comandos em toda PR. Rode tudo antes de pedir revisão.

## Regras

- **O repositório é público.** Nunca faça commit de dados reais de saúde, tokens, nomes de aparelhos, IDs ou URLs internas do Railway, nem de dados pessoais. Os testes usam dados sintéticos. A lista de tipos que a pessoa não tem (`local/skip-types.txt`) e o `.shortcut` gerado também são pessoais: o git os ignora.
- **Segredos** (`INGEST_TOKEN`, `MCP_TOKEN`, credenciais do bucket): nunca imprima nem grave em arquivo. Quando precisar deles, leia dentro do processo (por exemplo, a saída de `railway variables --kv` consumida pelo próprio script).
- Toda mudança de comportamento vem com teste em `tests/`.
- Python 3.12, ruff com linha de 100 colunas, tipagem completa (mypy).
- Datas sempre com fuso. O fuso local vem de `TZ_NAME` (padrão `America/Fortaleza`).

## Semântica dos dados (o que não é óbvio)

- **Chave de upsert:** `início|fim|origem`. Reenviar a mesma amostra é idempotente; se o início ou o fim mudar, vira outro registro.
- **Amostras iguais no mesmo envio são amostras diferentes.** Às vezes o Watch ou o iPhone grava a mesma caminhada duas vezes, com início, fim, origem e valor iguais, e o app Saúde soma as duas. Isso foi conferido nos passos do app; nos outros totais, na calculadora do HealthKit. Uma busca nunca repete uma amostra, então a segunda com a mesma chave é guardada como `<chave>||2`, a terceira como `<chave>||3`. Não tire as repetidas antes de enviar. Se um envio com limite corta entre elas e traz menos do que o servidor já tem, ficam as do servidor.
- **Tipo novo é uma linha em `metrics.py`.** A chave vale no envio, no bucket e nas ferramentas. O `health_name` é o nome que o app Atalhos usa por dentro, em inglês, e nem sempre é o do app Saúde (`active_energy` é `Active Calories`). `None` quer dizer que o Atalhos não lê o tipo.
- **Envio sem falhas (`<tipo>_complete`):** diz que o envio traz todas as amostras do tipo entre a primeira e a última dele, como faz qualquer busca ordenada por data. O servidor apaga o que guardou nesse intervalo e não veio, porque o Saúde juntou ou apagou. As pontas nunca são apagadas, porque uma busca com limite pode cortar entre amostras de mesmo início. Uma carga agrupada por dia não manda esse campo: ela substituiria as amostras originais.
- **Valores chegam como texto, no idioma do iPhone:** `"8.432"`, `"72,5"`, e estágios de sono como `Essencial`, `Profundo`, `REM`, `Sem Dormir`, `Na Cama`. Quem trata isso são `parse_number` e `_SLEEP_ALIASES`. Se aparecer um estágio `unknown`, falta um alias. Os rótulos de "hora em pé" ficam em `_STOOD`, e qualquer outro conta como hora parada.
- **Unidades:** um tipo conhece a unidade que as ferramentas mostram e as da tabela dele em `metrics.py`, com a grafia do HealthKit (`mL/min·kg`, `degC`). Amostra sem unidade vale como a do tipo. Leitura em outra unidade fica fora da conta do dia, aparece como veio em `get_samples` e `get_latest`, e faz `get_health_overview` citar o tipo em `unknown_units` enquanto estiver no bucket. Para o serviço aprender uma unidade, basta uma entrada na tabela: a conversão é na leitura, então vale também para o que já está guardado.
- **Percentuais:** o iPhone manda 15,2% como `15,2`, embora o HealthKit guarde `0.152`. Não multiplique por 100 nem adivinhe pelo tamanho do número: `0,5` é meio por cento.
- Para uma carga agrupada por dia, envie `steps_daily_aggregate=true` ou `hrv_daily_aggregate=true` nas colunas, ou `daily_aggregate=true` em cada objeto. Não use `_complete` nessa carga. Uma leitura nova sem origem continua individual por padrão. Para os arquivos anteriores a essa marca, o servidor presume que um registro único sem origem de passos ou VFC veio da carga agrupada.
- **Dia que já tem agregado:** dias antigos podem ter uma só amostra sem origem, que vale pelo dia inteiro (soma nos passos, média na VFC). No primeiro dia de um envio com `<tipo>_complete` ela fica, e as amostras desse dia são ignoradas, porque o envio pode ter começado no meio dele. Nos dias seguintes, as amostras tomam o lugar dela.
- **Tipos noturnos** (temperatura do pulso e distúrbios respiratórios) contam na noite em que terminam, como o sono.
- **Totais (todo tipo `sum`: passos, distância, escadas, energia, exercício, minutos em pé e luz do dia):** o iPhone e o Watch registram a mesma caminhada, e um app de treino grava a energia que o Watch também mediu. O total do dia conta uma vez só, como no app Saúde (`merged_sum`). Ele não compara amostras: corta o dia em janelas fixas de 15 minutos do relógio e, em cada uma, conta só a fonte de maior prioridade que tem alguma amostra ali, mesmo que a outra tenha contado mais.
  - Os 15 minutos são o padrão do HealthKit (`mergeGranularity` de 900 s no calculador dele), não um ajuste aos dados. O total foi o do app em todos os dias conferidos: 20 de passos, 12 de distância e 26 de escadas, metade deles reservada só para confirmar. A energia ativa, a energia em repouso, o exercício e os minutos em pé também foram conferidos no app, em dias em que a regra muda o total. A luz do dia segue a regra do HealthKit, sem conferência no app: a prova é a calculadora do próprio HealthKit no macOS, que deu o mesmo total que este código em milhares de dias sintéticos.
  - O app corta os decimais em vez de arredondar (55,5 passos aparecem como 55), e esses totais também.
  - A ordem é Watch, iPhone e depois o resto, tirada do nome da origem, porque o atalho não manda a ordem do app (Passos › Fontes de Dados e Acesso). Um Watch com nome sem "Watch" vai para o fim da fila.
  - Uma amostra que passa de uma janela para outra, ou da meia-noite, é dividida pelo tempo. Por isso ler um dia também abre o arquivo da véspera.
  - Um dia com total diário (marcado ou das cargas antigas) conta inteiro, e ao lado dele a amostra que cruza a meia-noite fica toda no dia em que começou. Leitura sem origem é leitura: entra na fusão, em último lugar. Quem decide isso, para os dois lados da meia-noite, é só `_readings`.
  - `get_samples` mostra as amostras dos dois aparelhos: somá-las não dá o total do dia.
  - Limite conhecido: uma amostra **sem duração**, exatamente na virada de um quarto de hora, faz o HealthKit descartar também as janelas inteiras seguintes de uma amostra longa de outra fonte. Aqui só a janela dela é trocada. É raro a ponto de só ter aparecido em dias sintéticos, e parece defeito do HealthKit.
  - Um tipo novo de soma segue esta regra só depois de conferido com a calculadora do HealthKit ou com o app.
- **FC do dia (`heart_rate`):** o mínimo e o máximo são os do HealthKit, e é essa faixa que o app Saúde mostra no dia. A média também é a do HealthKit (`_time_weighted`): cada leitura pesa a duração dela mais metade do intervalo até cada vizinha, contando no máximo 45 s de cada intervalo. A simples sairia mais alta num dia com treino, porque ali o Watch mede a cada poucos segundos. A mesma conta vale para a FC de um treino que veio sem a média do Saúde. Só a FC segue essa regra; os outros tipos de média usam a simples.
- **FC de repouso:** o Watch reescreve a amostra do dia com o mesmo início e um fim novo, e o bucket guarda todas as versões (a chave inclui o fim). Na leitura vale só a versão que termina por último (`latest_versions`), como no app Saúde.
- **Treino enviado de novo:** a chave é `início|atividade|origem`, sem o fim. O novo envio troca o guardado, menos os números que ele deixou vazios (duração, energia, distância e FC), que ficam (`_kept_figures`). Duração que não veio fica vazia no bucket e é calculada na leitura (`Workout.stored`), para não passar por duração do Saúde.
- **Aviso ao Embalo:** leva só os dias dos treinos de pelo menos um minuto, até 30 dias antes do mais novo do envio. Não há fila: o envio seguinte repete os 30 treinos mais novos, e o Embalo ignora o dia que já recebeu. Uma falha só aparece no log, sem o endereço nem a chave, e nunca derruba o `/ingest`.
- **FC de um treino:** a média, a mínima e a máxima que o Saúde guarda com o treino (`hr_average_bpm`, `hr_min_bpm` e `hr_max_bpm`, só a exportação as traz) vencem a conta pelas leituras. Em alguns treinos a exportação tem uma leitura só para vários minutos, com a média deles, e o pico se perde: por isso a máxima pode ficar acima de toda a série. Vêm as três ou nenhuma, para o resumo não misturar as duas fontes. Quem decide, para todas as ferramentas, é só `workout_heart`.
- **Som ambiente, dos fones e redução de som:** decibel é uma escala logarítmica, então a média do dia é a da energia do som, e cada leitura pesa o tempo que durou (`equivalent_level`): uma hora a 60 dB e uma a 80 dB dão 77 dB, não 70. Leitura sem duração conta como 1 segundo. Uma que passa da meia-noite conta nos dois dias, com o nível inteiro em cada um e o tempo que durou ali, e por isso ler um dia também abre o arquivo da véspera. O HealthKit dá aos três a mesma agregação, a de nível contínuo equivalente. Na redução de som isso é regra do HealthKit; o app não mostra média, só a faixa do mínimo ao máximo.
- **Batimento a batimento (`heartbeats`):** não é um tipo de `metrics.py`. Cada série tem o início, o fim e a origem da leitura de VFC a que pertence, e cada batimento é `[segundos após o início, bpm]`. O `bpm` mostra onde a gravação perdeu batimentos (`beat_runs`): sem essa separação, a variação calculada sai errada. `hrv_complete` não apaga séries; quem apaga as que o Saúde não tem mais é `heartbeats_complete`, que o importador manda.
- **Eletrocardiograma (`ecg`):** conta como um alerta, um por exame, e o valor da amostra é o resultado, com as palavras do iPhone. Não vem no XML da exportação: cada um é um CSV que começa com o nome e a data de nascimento da pessoa. Só a data e o resultado saem dali (`read_ecgs`), e nenhum erro pode citar uma linha do arquivo.
- **Janelas do ritmo circadiano (`windows`):** não são do Saúde nem um tipo de `metrics.py`. São as previsões de um app de ritmo circadiano, num CSV (`collected_at,activity,optimal_start`) que o atalho manda inteiro em `windows_csv`. A chave é `atividade|hora sugerida`, o dia é o da hora sugerida, e a primeira vez que o app deu aquela hora é a que fica. O arquivo é da pessoa: nenhum erro pode citar uma linha dele.
- **Sono:** cada amostra é gravada na noite do seu fim (corte às 18:00). Na leitura, as amostras são reagrupadas em sessões (um intervalo de mais de 1 h separa duas sessões), e cada sessão conta inteira na noite em que terminou, como no app Saúde. "Na cama" soma só as amostras de cama. O HealthAPI usa outra regra (corta cada amostra às 18:00), então discorda daqui quando um sono começa antes das 18:00 e termina depois: o total das duas noites é o mesmo, a divisão entre elas não. Vale o app Saúde.
- **Problemas conhecidos, ainda abertos:**
  - Passos do histórico: a carga antiga veio em totais diários sem origem, e cada um é a soma dos dois aparelhos. Ali não dá para separar, e o total fica acima do app (mediana de +38% em 14 dias conferidos). Comparar um mês antigo com um recente mostra uma queda que não existiu. Só as amostras da exportação do app Saúde corrigem, e nunca o primeiro dia importado (#20).
- **Referência de verdade é o app Saúde no iPhone.** Outros conectores de saúde podem estar desatualizados.

## Atalho do iOS (vive no iPhone, fora do repo)

- Uma busca que não acha nada mostra "Nenhuma Amostra Encontrada" e **aborta o atalho inteiro**. Por isso cada tipo tem a maior janela de dias que ainda é rápida (`GROUPS`, em `shortcut.py`), e os tipos que a pessoa não tem ficam de fora em `local/skip-types.txt`.
- **O que demora é a janela, não o limite:** o iPhone lê todos os dias da busca antes de cortar. Não passe de 2.500 amostras por envio.
- O comando `uv run python -m health_sync.shortcut --url … --out …` gera dois atalhos. `Health Sync chave` guarda o token e só é importado uma vez. `Health Sync` envia os dados e pega o token com ele. Não os edite no iPhone: mude o gerador, aumente `VERSION` e peça ao dono para importar de novo só o `Health Sync`. `get_health_overview` mostra a versão que enviou por último.
- Uma execução automática que ficou pela metade é retomada, não repetida: o atalho lista os grupos em `GET /ingest/recent` e pula os que chegaram inteiros há menos de 60 minutos (`by_type`, em `get_health_overview`). A execução manual envia sempre tudo. Para saber que grupos uma execução aproveitou, compare os `POST /ingest` dos logs com o `at` de cada tipo.
- **Treinos pelo atalho** só com `--workouts`: a ação Find Workout é do app gratuito Actions, e sem ele o atalho para ali. Vêm os 30 mais novos em `workout_rows`, sem a FC nem a duração sem pausas, que continuam vindo da exportação. Nunca mande `workout_complete` daí: ele apagaria os treinos fora da lista.
- **Janelas pelo atalho** só com `--windows-file <nome>`: o arquivo fica no iCloud Drive › Atalhos, e sem ele o envio é pulado sem erro.
- **Sete tipos, as metas e o batimento a batimento não passam pelo atalho,** porque o app Atalhos não os lê. Entram pela exportação do app Saúde ([docs/historico.md](docs/historico.md)), como o histórico, e só ficam em dia quando alguém exporta e importa de novo.
- O app Atalhos precisa de permissão para ler cada tipo (app Saúde › foto › Apps › Atalhos). Sem ela, a busca também vem vazia.
- Na ação "Buscar Amostras de Saúde", escolha o tipo na lista do próprio iPhone. Um nome de tipo que o iPhone não reconhece (por exemplo, `"Sleep Analysis"` gerado por script) é importado sem erro, mas a busca volta vazia: "Nenhuma Amostra Encontrada". No iOS atual em português, o tipo de sono se chama **Sono** na lista; dentro do plist o valor é `Sleep` (como `Steps`, `Resting Heart Rate` e `Heart Rate Variability`).
- Para gerar `.shortcut` por script: edite o plist com `plistlib` e assine com `shortcuts sign --mode anyone`. Veja as armadilhas em [docs/atalho.md](docs/atalho.md).
  - O filtro "nos últimos N dias" usa `Unit` 16 (dias).
  - Não use "Agrupar por": os horários de fim ficam instáveis e quebram a chave de upsert.
- **Na primeira execução o iPhone faz perguntas:** se pode executar outro atalho, se pode ler cada tipo (escolha todos os dados) e, uma vez por envio, se pode mandar dados de saúde ao serviço. Uma automação fica parada na pergunta até alguém escolher "Permitir Sempre". Por isso, depois de importar, rode o atalho e a automação uma vez à mão.
- Com o iPhone bloqueado o Atalho não lê o Saúde, então uma automação de "Hora do Dia" não envia nada. Use "App › É Aberto", com a palavra `auto` como entrada: com uma sincronização completa há menos de 60 minutos, ela só consulta `/ingest/recent` e para. Detalhes em [docs/atalho.md](docs/atalho.md).
- Para importar, abra o arquivo no app Arquivos do iPhone. Atalhos sincroniza entre Mac e iPhone com atraso, e uma cópia velha no Mac pode desfazer uma edição feita no iPhone. Depois de editar no iPhone, feche a janela do Atalhos no Mac e confira de novo no iPhone.

## Deploy (Railway)

- O build usa o `Dockerfile` e o healthcheck é `GET /health`. O serviço dorme sem tráfego, então a primeira requisição leva uns 7 s.
- **O deploy é automático:** o serviço segue a `main` no GitHub, e todo merge vira deploy em produção. Depois de mergear, espere o deploy terminar (MCP do Railway, `list-deployments`) e confira pelo `/mcp`. Por isso, só mergeie o que pode ir para produção.
- Não use `railway up`. O upload não tem commit, e aí ninguém sabe qual código está no ar.
- Não altere variáveis nem tokens no Railway sem o dono pedir.

## Git e PRs

- Trabalhe numa branch; nunca faça commit direto na `main`.
- Toda PR recebe revisão automática do Codex. Só faça merge quando essa revisão terminar sem achados, a CI passar e o dono tiver autorizado.
- Se a revisão do Codex no GitHub falhar ("We couldn't complete this review"), comente `@codex review` na PR para pedir de novo. Se falhar outra vez ou não começar, revise pelo Codex headless, a partir de uma cópia local da branch da PR:

  ```bash
  git fetch origin
  codex review -c model='"gpt-6.3-astra"' -c model_reasoning_effort='"medium"' --base origin/main
  ```

  O `codex review` não aceita `--base` junto com instruções próprias. Uma revisão headless sem achados vale como revisão limpa; diga no corpo do merge que ela foi headless e com qual modelo e esforço.
- O merge é com merge commit normal (`gh pr merge --merge`), nunca squash nem rebase. Apague a branch depois.
- Mensagens de commit em inglês, no padrão convencional (`fix:`, `feat:`, `docs:`, `ci:`), explicando o porquê.
