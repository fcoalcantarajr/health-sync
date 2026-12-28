# O Atalho "Health Sync"

O atalho lê no iPhone as amostras mais novas do app Saúde e manda para o serviço. Um comando deste repositório monta os arquivos. No iPhone, você importa, responde às permissões uma vez e liga a automação.

- O passado, as metas, o batimento a batimento e sete tipos que o app Atalhos não lê entram por outro caminho: a [exportação do app Saúde](historico.md).
- Os treinos novos podem vir pelo atalho, com o app gratuito Actions no iPhone ([opção `--workouts`](#treinos-pelo-app-actions)). Sem ele, também vêm pela exportação.
- Sem um Mac, dá para [montar à mão](#alternativa-montar-à-mão) um atalho menor.

## 1. Gerar no Mac

Na raiz do repositório:

```bash
uv run python -m health_sync.shortcut --url https://<serviço> --out ~/Downloads
```

Saem dois arquivos assinados:

- **`Health Sync chave.shortcut`** guarda o `INGEST_TOKEN`. Só é importado uma vez. Não mude o nome dele: é por ele que o outro o encontra.
- **`Health Sync.shortcut`** lê o Saúde e envia. Não tem segredo: pega o token com o primeiro. Numa versão nova, só este precisa ser importado de novo.

**Deixe de fora os tipos que você não tem.** Uma busca vazia para o atalho inteiro. Escreva as chaves de [`metrics.py`](../src/health_sync/metrics.py), uma por linha, em `local/skip-types.txt`, ou aponte outro arquivo com `--skip-file`:

```
# exemplo inventado
bmi
vo2max
```

O git ignora a pasta `local/` e os arquivos `.shortcut`, porque os dois mostram que dados a pessoa tem. Se uma busca vier vazia mesmo assim, o aviso do iPhone traz o nome do tipo em inglês: ponha a chave dele na lista, gere e importe de novo. Os tipos que o Atalhos não lê já ficam de fora sozinhos; a [tabela](#tipos-e-formatos-esperados) diz quais são.

## 2. Importar no iPhone

1. Copie os dois arquivos para a pasta **Shortcuts** do iCloud Drive.
2. No iPhone, abra essa pasta no app **Arquivos** e toque no arquivo. O primeiro toque baixa, o segundo abre.
3. No `Health Sync chave`, o iPhone mostra **Configurar Atalho**, com o campo do token: cole e adicione. O `Health Sync` não pergunta nada.

Importar no Mac e esperar o app Atalhos sincronizar também funciona, mas às vezes demora minutos.

## 3. Primeira execução

Rode o `Health Sync` uma vez, com o iPhone desbloqueado, e responda às perguntas:

| O iPhone pergunta | Quantas vezes | O que escolher |
|---|---|---|
| se pode executar outro atalho | uma | **Permitir Sempre** |
| se o Atalhos pode ler um tipo do Saúde | uma por tipo | permitir, com **todos os dados** no período do histórico |
| se pode enviar dados de saúde para o endereço do serviço | uma por envio; com todos os tipos, são seis | **Permitir Sempre** |

A leitura também pode ser liberada antes, no editor do atalho: cada busca tem o botão **Permitir Acesso**.

Pare e rode de novo se a busca ficar parada depois de uma permissão, ou se o iOS mostrar um erro interno dele ("ToolKit client implementation did not implement a ToolDialogHandler…"). Nos dois casos, isso resolveu.

Depois das perguntas, uma execução completa leva de um a três minutos e termina em silêncio. Para conferir, `get_health_overview` mostra a hora da última sincronização completa e a versão do atalho.

Ao importar uma versão nova, repita esta seção: rode-a uma vez à mão e veja se a automação aponta para ela.

## 4. Automação

1. No app Atalhos, toque em **+** › categoria **Automação** › **App** › **É Aberto** e escolha um app que você abre todo dia. Se o iPhone der a opção, marque **Executar Imediatamente**. Desligue **Notificar**.
2. Adicione a ação **Texto** com a palavra `auto`.
3. Adicione a ação **Executar Atalho**, escolha o `Health Sync` e aponte a entrada para esse Texto.
4. Rode a automação uma vez pelo editor. Ela também pergunta se pode executar outro atalho, e sem essa resposta ficaria parada quando o app abrisse.

A palavra `auto` avisa que a execução é automática. Se houve uma sincronização completa há menos de 60 minutos, o atalho só consulta `GET /ingest/recent` e para, sem ler o Saúde. Uma execução que parou no meio não conta como completa: a próxima abertura envia só os grupos que faltaram. Rodado à mão, ele sempre envia tudo. Reenviar não duplica nada.

### Treinos pelo app Actions

O app Atalhos não tem ação para ler treinos. O app gratuito Actions, de Sindre Sorhus, tem: **Find Workout**. Com ele instalado no iPhone, gere com `--workouts`:

```bash
uv run python -m health_sync.shortcut --url https://<serviço> --out ~/Downloads --workouts
```

- O atalho envia os 30 treinos mais novos, depois dos tipos e antes da confirmação final: início, fim, atividade, origem, energia ativa e distância.
- A FC do treino e a duração sem as pausas não vêm por aqui. Elas chegam pela exportação, e um treino que o atalho envia de novo não apaga o que a exportação guardou.
- Um treino apagado no Saúde continua aqui até a próxima importação da exportação, que limpa os que sumiram.
- Sem o app Actions, essa ação para o atalho. Por isso a opção fica desligada por padrão.
- Na primeira execução, o iPhone pergunta se o Actions pode ler os treinos no Saúde.

### Janelas do ritmo circadiano

Um app de ritmo circadiano diz a melhor hora de começar cada atividade do dia. Se outro atalho guarda essas previsões num CSV no iCloud Drive › Atalhos, o `Health Sync` pode mandá-lo junto:

```bash
uv run python -m health_sync.shortcut --url https://<serviço> --out ~/Downloads --windows-file <arquivo>.csv
```

- O arquivo começa com a linha `collected_at,activity,optimal_start`, e cada linha seguinte é uma previsão: quando o app a deu, a atividade e a hora sugerida, as duas com fuso.
- O atalho manda o arquivo inteiro, por último. O servidor guarda cada atividade e hora uma vez só, no dia da hora sugerida, então reenviar não duplica nada.
- Sem o arquivo, o atalho pula esse envio sem aviso. Um arquivo com uma linha estragada é recusado inteiro, e o aviso no fim diz só o número da linha.
- `get_circadian_windows` mostra as previsões de um dia ou de um período. São recomendações do app, não medidas do Saúde. Se o app mudou a previsão durante o dia, as duas aparecem, e `latest` marca a mais nova.
- Se a previsão mais nova tem mais de 24 horas, a resposta vem com `stale` e um aviso, e o `doctor` pede atenção. Ou a coleta do outro atalho parou, ou a automação roda uma cópia do `Health Sync` que não manda o arquivo.
- **Depois de importar uma versão nova, confira a automação.** Ela continua ligada à cópia antiga, que pode ter virado `Health Sync 2`, e o resto dos dados segue chegando como se nada faltasse. Abra a automação, escolha o atalho novo e apague a cópia antiga. `shortcut_version`, em `get_health_overview`, diz qual rodou por último.

O gatilho precisa disparar com o iPhone desbloqueado, porque bloqueado o iOS não deixa ler o Saúde: uma automação de **Hora do Dia** não enviou nada. Para testar, abra o app no próprio iPhone: aberto pelo Espelhamento do iPhone, ele não disparou a automação.

## O que o atalho faz

- De cada tipo, busca as amostras mais novas. Cada um tem a sua janela de dias e o seu limite de amostras, em `GROUPS`, no gerador. Passos, distância, FC e energia, medidos o tempo todo, procuram só uma ou duas semanas, e o limite deles cobre uns três dias. Os medidos de vez em quando, como o peso, procuram até 10 anos para trás, e a última leitura vem mesmo que seja antiga. Os outros procuram de um mês a um ano.
- Faz seis envios, um por grupo de tipos, cada um com menos de 2.500 amostras. Vêm primeiro os grupos em que é mais difícil uma busca voltar vazia, porque ela impede tudo o que vem depois. Se o servidor recusar um grupo, os outros seguem.
- Se tudo deu certo, não mostra nada. Se algum envio foi recusado, mostra um aviso só, no fim, com os tipos dos grupos recusados. Nesse caso a sincronização não conta como completa, e a próxima execução tenta de novo. Sem token, avisa e para antes de ler qualquer dado.
- Uma execução automática (a que recebe `auto`) pergunta antes ao servidor o que já chegou:
  - Se houve uma sincronização completa há menos de 60 minutos, para ali e não envia nada.
  - Se a última ficou pela metade, porque a conexão caiu ou um envio foi recusado, envia só os grupos que não chegaram inteiros nos últimos 60 minutos.
  - Um grupo aproveitado pode ter até 60 minutos quando a sincronização se completa. O que o iPhone gravou nele nesse meio-tempo vem na próxima execução automática depois de uma hora, ou numa execução manual.
  - Vale quando o servidor recebeu cada tipo, não quem mandou: uma carga pelo importador do histórico também conta, e o grupo pode ser pulado por até uma hora.
- Uma execução manual envia sempre tudo.
- Com `--workouts`, um sétimo envio traz os treinos mais novos. Ele conta como os outros grupos na retomada, pelo nome `workouts`. Se não houver treino nenhum, o envio vai vazio, o servidor aceita, e a execução automática seguinte envia de novo.
- Com `--windows-file`, o último envio traz o arquivo de janelas, pelo nome `windows` na retomada. Sem o arquivo, a execução automática tenta de novo na próxima vez, o que só custa ler o arquivo.
- No fim, informa a própria versão (`VERSION`, no gerador), que aparece em `get_health_overview`. O atalho importado não se atualiza sozinho: toda mudança no gerador pede uma versão nova e outra importação.

## Formato que o servidor espera

Um objeto JSON com cinco campos por métrica: `<tipo>_start`, `<tipo>_end`, `<tipo>_value`, `<tipo>_unit` e `<tipo>_source`. Cada campo é um texto com os itens separados por quebra de linha, e a linha *i* de cada campo forma a amostra *i*.

```json
{
  "steps_start": "2026-12-14T08:00:00-03:00\n2026-12-14T08:10:00-03:00",
  "steps_end": "2026-12-14T08:05:00-03:00\n2026-12-14T08:15:00-03:00",
  "steps_value": "120\n1.204",
  "steps_unit": "count\ncount",
  "steps_source": "Watch\niPhone"
}
```

- Tipos: qualquer chave de [`metrics.py`](../src/health_sync/metrics.py). O atalho gerado envia os 33 que o app Atalhos lê.
- `start`, `end` e `value` precisam ter o mesmo número de linhas. `unit` e `source` podem vir vazios.
- Em `mindful_min`, `noise_events`, `high_hr_events` e `hypertension_events` só o horário conta, e o iPhone pode não mandar valor. Ali o servidor ignora a coluna `value` que faltar ou que não tiver uma linha por amostra.
- Datas **sempre com fuso** (formato `yyyy-MM-dd'T'HH:mm:ssXXXXX`). Sem fuso, o servidor responde 422.
- Números podem vir no formato brasileiro (`72,5`, `8.432`); o servidor converte.
- No sono, `value` é o nome do estágio como o iPhone mostra (`Na Cama`, `Essencial`, `Profundo`, `REM`, `Sem Dormir`…, em português ou inglês).
- O servidor também aceita uma lista `samples`, com um objeto por amostra. É o formato que a [exportação](historico.md) usa.

Campos opcionais, para um atalho que sincroniza todos os tipos:

- `<tipo>_complete`: `true` quando o envio traz todas as amostras do tipo entre a primeira e a última dele. Toda busca ordenada por data é assim, com ou sem limite. O servidor então apaga o que guardou nesse intervalo e o Saúde não tem mais. Não mande numa carga com "Agrupar por: Dia".
- Para uma carga agrupada por dia, envie `steps_daily_aggregate=true` ou `hrv_daily_aggregate=true` nas colunas, ou `daily_aggregate=true` em cada objeto. Não use `_complete` nessa carga. Uma leitura nova sem origem continua individual por padrão. Para os arquivos anteriores a essa marca, o servidor presume que um registro único sem origem de passos ou VFC veio da carga agrupada.
  - Se o primeiro dia do envio já está no servidor como um agregado (uma amostra sem origem que vale pelo dia inteiro), o agregado fica, e as amostras desse dia são ignoradas. O envio pode ter começado no meio do dia, e somar os dois daria um número errado. Nos dias seguintes, as amostras tomam o lugar do agregado.
- `sync_finished`: `true` num último envio, depois que todos os tipos chegaram. É o que `GET /ingest/recent` consulta para dizer se vale a pena sincronizar de novo. Um envio que chega sem ele conta só para os grupos daquele envio.
- `goal_active_energy` (kcal), `goal_exercise_min` (minutos) e `goal_stand_hours` (horas): as metas diárias de atividade, como número ou texto (`500`, `1.200`, `12`). Ausente ou vazio não muda nada. Zero, negativo ou texto que não é número recusa o envio inteiro com 422.
  - Cada meta vale a partir do dia em que chega. Os dias anteriores ficam com a antiga, ou sem meta; de vários envios no mesmo dia, vale o último.
  - Podem ir em todo envio: o servidor só grava quando a meta muda. O resumo do dia mostra a meta, o valor e se ela foi batida; o da semana, em quantos dias.
- `goals`: as metas de dias passados, uma linha por dia. Elas vêm da exportação do app Saúde. Cada meta é opcional e segue a validação dos campos acima:

  ```json
  {
    "goals": [
      {"date": "2026-07-05", "goal_active_energy": 500, "goal_exercise_min": 30, "goal_stand_hours": 12},
      {"date": "2026-07-06", "goal_exercise_min": 30}
    ]
  }
  ```

  - A lista manda só nos dias dela. Um dia listado sem uma das metas mantém a última conhecida. Uma data que não está na lista fica como estava.
  - Por isso, a lista não dá meta ao dia seguinte ao último dela. Para a meta continuar valendo, mande junto os campos simples, que valem de hoje em diante.
  - Pode vir em vários envios, em qualquer ordem, ou repetida: o resultado é o mesmo.
  - Data inválida, ou a mesma data com metas diferentes, recusa o envio inteiro com 422.
- `shortcut_version`: a versão do atalho, um texto de até 20 caracteres. `get_health_overview` mostra a última que chegou, em `status`.
- Com `POST /ingest?reply=text`, o servidor responde só `accepted`, mais fácil de testar no atalho do que um JSON.

### Treinos em colunas

O servidor também aceita `workout_start`, `workout_end` (datas com fuso) e `workout_activity`. Cada linha representa um treino. As colunas opcionais são `workout_duration` (por exemplo, `1 h 5 min`), `workout_energy` (kcal), `workout_distance` (km), `workout_source` e a FC em bpm, sem a unidade, em `workout_hr_average`, `workout_hr_min` e `workout_hr_max` (as três ou nenhuma). Mantenha uma linha vazia quando faltar um valor. Sem duração, vale o intervalo entre início e fim.

Em vez das colunas, dá para mandar `workout_rows`: um treino por linha, com seis campos separados por tabulação, nesta ordem: início, fim, atividade, origem, energia e distância. Um campo vazio fica vazio, sem deslocar os outros. É o que o atalho manda, porque uma propriedade lida de uma lista de treinos pode pular os vazios, e aí as colunas desalinham. Não mande `workout_rows` junto com as colunas.

Um treino enviado de novo (mesmo início, atividade e origem) troca o que estava guardado, menos os números que o novo envio deixou vazios: duração, energia, distância e FC. Assim o atalho não apaga o que só a exportação traz.

Use `workout_complete=true` só para uma sequência completa por data de início. O servidor remove treinos ausentes estritamente entre o primeiro e o último início. Um envio vazio preserva tudo. A lista `workouts`, com um objeto por treino, continua válida.

Limites: cada `POST` aceita até 5 MB, e cada consulta MCP cobre até 366 dias.

## Alternativa: montar à mão

É o modelo antigo, para quem não tem um Mac e quer só alguns tipos. Ele não informa a versão, não marca a sincronização como completa e não limpa o que o Saúde apagou. Também não entende a palavra `auto`: numa automação, reenvia tudo a cada vez que o app abre.

1. **Texto** com a URL do serviço, terminando em `/ingest`, e **Texto** com o `INGEST_TOKEN`. Guarde cada um numa variável.
2. **Buscar Amostras de Saúde**: o tipo, escolhido na lista do iPhone; `Data de Início` nos últimos **3 dias**; sem limite e sem "Agrupar por", que muda os horários de fim e cria um registro novo a cada envio.
3. Cinco ações **Combinar Texto** com **Novas Linhas**: início e fim no formato `yyyy-MM-dd'T'HH:mm:ssXXXXX`, valor, unidade e origem.
4. **Obter Conteúdo do URL**: método **POST**, cabeçalho `Authorization` = `Bearer ` + token (com o espaço) e corpo JSON com `<tipo>_start`, `<tipo>_end`, `<tipo>_value`, `<tipo>_unit` e `<tipo>_source`. A resposta esperada é `{"ok": true, "samples": …}`.

Monte um tipo, teste e duplique as ações de 2 a 4 para os outros. As permissões são as da seção 3, e o gatilho da automação é o da seção 4, sem a palavra `auto`.

## Histórico

O passado entra pela [exportação do app Saúde](historico.md). O jeito antigo era uma cópia do atalho com janela longa. Não use mais: uma busca de muitos meses para o atalho, e agrupar por dia troca as amostras por um total sem origem, que não separa iPhone e Watch. Quem já carregou o passado assim corrige com a exportação.

## Armadilhas ao gerar o atalho por script

Um atalho gerado com `plistlib` é importado mesmo quando está errado. Estes erros já aconteceram:

- **Nome do tipo:** o plist guarda o nome que o app Atalhos usa por dentro, em inglês mesmo com o iPhone em português. Nem sempre é o nome do app Saúde: energia ativa é `Active Calories`, e preparo cardiorrespiratório é `VO2 Max`. Um nome que o Atalhos não conhece é importado sem erro, e a busca para tudo. A [tabela](#tipos-e-formatos-esperados) traz os nomes certos, e o app Atalhos do Mac tem a mesma lista, no binário do ActionKit.
- **Tipos que não existem no Atalhos:** exposição à luz do dia, distúrbios respiratórios, redução de som, notificações de ruído e esforço físico. Também não há ação para ler metas de atividade nem batimento a batimento. Treinos, só pelo app Actions.
- **O limite não deixa a busca rápida; a janela, sim.** O iPhone lê a janela inteira antes de cortar no limite. Dez anos de passos levaram mais de 20 segundos, mesmo para trazer 75 amostras.
- **Amostras demais numa ação só** param o atalho com "Houve um problema ao executar o atalho". Um envio com pouco mais de 2.500 passou; juntar dezenas de milhares, não.
- **Sono, horas em pé, atenção plena e alertas cardíacos** vêm sem unidade e sem origem. Atenção plena e alertas vêm também sem valor, e o gerador não manda essa coluna.
- **Sem data, sete dias:** uma busca sem filtro de data procura só nos últimos 7 dias. Escreva sempre o período.
- **Busca vazia para tudo:** o iPhone mostra "Nenhuma Amostra Encontrada", e nada depois dela roda. O aviso é o mesmo para nome errado, falta de permissão e falta de amostra no período. Por isso a janela de cada tipo é a maior que ainda fica rápida, e os tipos da lista local ficam de fora.
- **"Se" com a entrada do atalho vazia:** dá "Escolha um valor para cada parâmetro nesta ação". Passe a entrada por uma ação **Texto** antes de testar.
- **Ação de outro app (Find Workout, do Actions):** sem `WFContentItemInputParameter` igual a `Library`, o iPhone pede para escolher um treino. Uma lista passada a uma ação que espera um item só também abre um seletor: junte antes com **Combinar Texto**.
- **O limite da busca de treinos não foi conferido no iPhone.** A ação mostra os mais novos primeiro. Se o Actions ignorar o limite, o atalho manda todos os treinos, o que só deixa o envio maior.
- **"Tem qualquer valor" num texto vazio é verdadeiro.** Para saber se há conteúdo, teste com "contém". Já uma variável que nunca recebeu nada conta como vazia.
- **Atalho que roda outro:** no iPhone funciona pelo nome e devolve texto, se o atalho chamado terminar com a ação **Parar e Gerar Saída** (`output`). O iPhone pergunta uma vez se pode. No Mac, a confirmação aparece fora do app Atalhos.
- **Assinar às vezes falha na primeira tentativa.** Repita o `shortcuts sign`.

Para testar a lógica sem o iPhone, importe no Mac e rode com `shortcuts run "Nome"`. As ações do Saúde não funcionam no Mac, e a pergunta de acesso à rede aparece fora do app Atalhos. Para testar sem importar nada, `tests/test_shortcut.py` executa as ações geradas contra o servidor, com dados inventados.

## Segurança do token

- O atalho que guarda o `INGEST_TOKEN` (o `Health Sync chave` ou o montado à mão) não deve ser compartilhado nem exportado. Quem tiver o token pode gravar ou sobrescrever dados.
- Se vazar, gere outro no Railway (variável `INGEST_TOKEN`), espere o redeploy e troque o texto nesse atalho.
- O `INGEST_TOKEN` não abre o `/mcp`, e vice-versa.

## Problemas comuns

| Sintoma | Causa provável |
|---|---|
| Aviso "falta o token" | O `Health Sync chave` está sem texto: abra e cole o `INGEST_TOKEN` |
| Aviso "o servidor recusou parte do envio" | Todos os grupos na lista: o token está errado. Só alguns: o servidor não aceitou o formato de algum tipo deles. Só `confirmação final`: os dados chegaram, mas a sincronização não contou como completa; rode de novo |
| Busca parada, ou erro com "ToolKit" | Acontece na [primeira execução](#3-primeira-execução): pare e rode de novo |
| 401 | Token errado ou falta o `Bearer ` |
| 422 | Data sem fuso, ou colunas de uma métrica com número de linhas diferente; a resposta lista os primeiros erros |
| "Nenhuma Amostra Encontrada" | Tipo não reconhecido pelo iPhone (escolha na lista), permissão de leitura desligada no app Saúde › sua foto › Apps › Atalhos, ou nenhum dado no período |
| Nada chega de madrugada | O iOS bloqueia o Saúde com o iPhone travado. A próxima execução traz o que faltou, se vier em até uns três dias |
| Passos, distância ou escadas diferentes do app Saúde | Num dia de passos da carga do histórico, sem origem, não dá para separar iPhone e Watch. Nos outros, veja se o Watch está acima do iPhone em Fontes de Dados e Acesso, na tela do tipo: o servidor supõe essa ordem |

## Tipos e formatos esperados

Use a chave no JSON e o nome em inglês no arquivo do atalho: é o nome interno do app Atalhos, que nem sempre é o do app Saúde. "Não existe" quer dizer que o Atalhos não lê aquele tipo, embora o servidor o aceite. Os nomes em português ajudam a localizar a opção no aparelho e podem variar com o iOS.

Os exemplos são fictícios. A unidade é a da consulta. O iPhone usa o nome que o HealthKit dá a ela, e o servidor reconhece os dois: `Cal` na energia, `count/min` nas frequências, `dBASPL` no som, `degC` na temperatura, `km/hr` na velocidade de caminhada, `mL/min·kg` no preparo cardiorrespiratório, `kcal/hr·kg` no esforço físico e `count` no índice de massa corporal. Num iPhone de outra região pode vir outra unidade, como `mi` ou `lb`, e o servidor converte. Percentuais vão de 0 a 100: `0,5` é meio por cento. Para eventos, o servidor conta registros. Para atenção plena, calcula o intervalo entre início e fim.

| Chave | Nome no arquivo | Nome esperado no iPhone | Exemplo | Unidade na consulta |
|---|---|---|---|---|
| `steps` | Steps | Passos | 120 | count |
| `distance` | Walking + Running Distance | Distância a Pé + Correndo | 0,7 | km |
| `flights` | Flights Climbed | Lances de Escada | 2 | count |
| `active_energy` | Active Calories | Energia Ativa | 15,2 | kcal |
| `basal_energy` | Resting Calories | Energia de Repouso | 42 | kcal |
| `exercise_min` | Exercise Time | Minutos de Exercício | 10 | min |
| `stand_min` | Stand Time | Minutos em Pé | 4 | min |
| `stand_hours` | Stand Hour | Horas em Pé | Ficou em pé ou Ocioso | hours |
| `daylight_min` | não existe | Tempo de Exposição à Luz do Sol | 30 | min |
| `mindful_min` | Mindful Session | Minutos de Atenção Plena | intervalo de 5 min | min |
| `heart_rate` | Heart Rate | Frequência Cardíaca | 90 | bpm |
| `resting_hr` | Resting Heart Rate | Frequência Cardíaca Média em Repouso | 61 | bpm |
| `walking_hr` | Walking Heart Rate Average | Frequência Cardíaca Média em Caminhada | 98 | bpm |
| `hrv` | Heart Rate Variability | Variabilidade de frequência cardíaca | 43,2 | ms |
| `respiratory_rate` | Respiratory Rate | Frequência Respiratória | 15 | breaths/min |
| `oxygen` | Oxygen Saturation | Oxigênio no Sangue | 97 | % |
| `wrist_temp` | Sleep Wrist Temperature | Temperatura do Pulso | 35,3 | °C |
| `vo2max` | VO2 Max | Preparo Cardiorrespiratório | 36,4 | mL/kg/min |
| `breathing_disturbances` | não existe | Distúrbios Respiratórios | 2 | count |
| `weight` | Weight | Peso | 70,2 | kg |
| `body_fat` | Body Fat Percentage | Percentual de Gordura Corporal | 22,5 | % |
| `bmi` | Body Mass Index | Índice de Massa Corporal | 23,4 | kg/m2 |
| `lean_mass` | Lean Body Mass | Massa Corporal Magra | 54 | kg |
| `env_audio` | Environmental Audio Exposure | Níveis de Som Ambiental | 63 | dBA |
| `sound_reduction` | não existe | Redução de som ambiente | 8 | dBA |
| `headphone_audio` | Headphone Audio Exposure | Níveis dos Fones de Ouvido | 70 | dBA |
| `noise_events` | não existe | Notificações de Ruído | um evento | count |
| `high_hr_events` | High Heart Rate | Notificações de Frequência Cardíaca Alta | um evento | count |
| `hypertension_events` | não existe | Notificações de Hipertensão | um evento | count |
| `ecg` | não existe | Eletrocardiogramas (ECG) | Ritmo Sinusal | count |
| `walking_steadiness` | Walking Steadiness | Estabilidade ao Caminhar | 92 | % |
| `walking_asymmetry` | Walking Asymmetry | Assimetria ao Caminhar | 3,5 | % |
| `double_support` | Double Support Time | Tempo de Apoio Duplo | 25 | % |
| `walking_speed` | Walking Speed | Velocidade de Caminhada | 4,7 | km/h |
| `step_length` | Step Length | Comprimento do Passo ao Caminhar | 68 | cm |
| `six_minute_walk` | Six-Minute Walk | Caminhada de Seis Minutos | 485 | m |
| `stair_up_speed` | Stair Speed: Up | Velocidade em Escadas: Subida | 0,5 | m/s |
| `stair_down_speed` | Stair Speed: Down | Velocidade em Escadas: Descida | 0,6 | m/s |
| `physical_effort` | não existe | Esforço Físico | 4,2 | MET |
| `sleep` | Sleep | Sono | Essencial, Profundo, REM, Sem Dormir ou Na Cama | min |
