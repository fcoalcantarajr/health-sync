# Montando o Atalho "Health Sync"

Há dois jeitos de ter o atalho:

- **Gerado**, com todos os tipos que o app Atalhos lê: um comando monta o arquivo, e você só importa. É a próxima seção.
- **Montado à mão**, com poucos tipos: o [passo a passo](#passo-a-passo) lê os últimos 3 dias e faz um `POST /ingest` por métrica.

Nos dois, cada campo vai como uma coluna de texto, uma linha por amostra. Assim o atalho não precisa de "Repetir com Cada", que leva minutos com algumas centenas de amostras.

## Atalho gerado, com todos os tipos

Num Mac, na raiz do repositório:

```bash
uv run python -m health_sync.shortcut --url https://<serviço> --out ~/Downloads
```

O comando monta e assina dois arquivos:

- **`Health Sync chave.shortcut`** guarda o `INGEST_TOKEN`. Importe uma vez só e cole o token quando o iPhone pedir. Não mude o nome dele: é por ele que o outro o encontra.
- **`Health Sync.shortcut`** lê o Saúde e envia. Não tem segredo nem pergunta: pega o token com o primeiro. Numa versão nova, só este precisa ser importado de novo.

Depois de importar, rode o `Health Sync` com o iPhone desbloqueado. Na primeira vez o iPhone pergunta se ele pode executar o outro atalho e se pode enviar cada tipo de dado: escolha **Permitir Sempre** ([privacidade](#2-privacidade)). Se a execução ficar parada logo depois de uma permissão, pare e rode de novo.

**Deixe de fora os tipos que você não tem.** Uma busca vazia para o atalho inteiro. Escreva as chaves de [`metrics.py`](../src/health_sync/metrics.py), uma por linha, em `local/skip-types.txt`, ou aponte outro arquivo com `--skip-file`:

```
# exemplo inventado
bmi
vo2max
```

O git ignora a pasta `local/` e os arquivos `.shortcut`, porque os dois mostram que dados a pessoa tem. Se uma busca vier vazia mesmo assim, o aviso do iPhone traz o nome do tipo em inglês: ponha a chave dele na lista, gere e importe de novo. Os tipos que o Atalhos não lê já ficam de fora sozinhos; a [tabela](#tipos-e-formatos-esperados) diz quais são.

O que o atalho faz:

- De cada tipo, busca as amostras mais novas. Cada um tem a sua janela de dias e o seu limite de amostras, em `GROUPS`, no gerador. Um tipo medido de vez em quando procura até 10 anos para trás, e a última leitura vem mesmo que seja antiga. Um tipo medido o tempo todo procura só uma ou duas semanas, e o limite cobre uns três dias.
- Faz um envio por grupo de tipos, com até 2.500 amostras. Vêm primeiro os grupos em que é mais difícil uma busca voltar vazia, porque ela impede tudo o que vem depois. Se o servidor recusar um grupo, os outros seguem.
- Se tudo deu certo, não mostra nada. Se algum envio foi recusado, mostra um aviso só, no fim, com os tipos que faltaram. Nesse caso a sincronização não conta como completa, e a próxima execução tenta de novo. Sem token, avisa e para antes de ler qualquer dado.
- Uma execução automática (a que recebe `auto`) pergunta antes ao servidor o que já chegou:
  - Se houve uma sincronização completa há menos de 60 minutos, para ali e não envia nada.
  - Se a última ficou pela metade, porque a conexão caiu ou um envio foi recusado, envia só os grupos que não chegaram inteiros nos últimos 60 minutos.
  - Um grupo aproveitado pode ter até 60 minutos quando a sincronização se completa. O que o iPhone gravou nele nesse meio-tempo vem na próxima execução automática depois de uma hora, ou numa execução manual.
  - Vale quando o servidor recebeu cada tipo, não quem mandou: uma carga pelo importador do histórico também conta, e o grupo pode ser pulado por até uma hora.
- Uma execução manual envia sempre tudo.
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

- Tipos: qualquer chave de [`metrics.py`](../src/health_sync/metrics.py). O atalho atual envia `steps`, `resting_hr`, `hrv` e `sleep`.
- `start`, `end` e `value` precisam ter o mesmo número de linhas. `unit` e `source` podem vir vazios.
- Em `mindful_min`, `noise_events` e `high_hr_events` só o horário conta, e o iPhone pode não mandar valor. Ali o servidor ignora a coluna `value` que faltar ou que não tiver uma linha por amostra.
- Datas **sempre com fuso** (formato `yyyy-MM-dd'T'HH:mm:ssXXXXX`). Sem fuso, o servidor responde 422.
- Números podem vir no formato brasileiro (`72,5`, `8.432`); o servidor converte.
- No sono, `value` é o nome do estágio como o iPhone mostra (`Na Cama`, `Essencial`, `Profundo`, `REM`, `Sem Dormir`…, em português ou inglês).
- O formato antigo, com uma lista `samples` de objetos, continua sendo aceito.

Campos opcionais, para um atalho que sincroniza todos os tipos:

- `<tipo>_complete`: `true` quando o envio traz todas as amostras do tipo entre a primeira e a última dele. Toda busca ordenada por data é assim, com ou sem limite. O servidor então apaga o que guardou nesse intervalo e o Saúde não tem mais. Não mande numa carga com "Agrupar por: Dia".
- Para uma carga agrupada por dia, envie `steps_daily_aggregate=true` ou `hrv_daily_aggregate=true` nas colunas, ou `daily_aggregate=true` em cada objeto. Não use `_complete` nessa carga. Uma leitura nova sem origem continua individual por padrão. Para os arquivos anteriores a essa marca, o servidor presume que um registro único sem origem de passos ou VFC veio da carga agrupada.
  - Se o primeiro dia do envio já está no servidor como um agregado (uma amostra sem origem que vale pelo dia inteiro), o agregado fica, e as amostras desse dia são ignoradas. O envio pode ter começado no meio do dia, e somar os dois daria um número errado. Nos dias seguintes, as amostras tomam o lugar do agregado.
- `sync_finished`: `true` num último envio, depois que todos os tipos chegaram. É o que `GET /ingest/recent` consulta para dizer se vale a pena sincronizar de novo. Um envio que chega sem ele conta só para os grupos daquele envio.
- `goal_active_energy` (kcal), `goal_exercise_min` (minutos) e `goal_stand_hours` (horas): as metas diárias de atividade, como número ou texto (`500`, `1.200`, `12`). Ausente ou vazio não muda nada. Zero, negativo ou texto que não é número recusa o envio inteiro com 422.
  - Cada meta vale a partir do dia em que chega. Os dias anteriores ficam com a antiga, ou sem meta; de vários envios no mesmo dia, vale o último.
  - Podem ir em todo envio: o servidor só grava quando a meta muda. O resumo do dia mostra a meta, o valor e se ela foi batida; o da semana, em quantos dias.
- `goals`: as metas de dias passados, uma linha por dia. O app Atalhos não lê as metas dos anéis, então elas vêm da exportação do app Saúde. Cada meta é opcional e segue a validação dos campos acima:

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

Use `workout_complete=true` só para uma sequência completa por data de início. O servidor remove treinos ausentes estritamente entre o primeiro e o último início. Um envio vazio preserva tudo. A lista `workouts` continua válida. O gerador ainda não busca treinos. Falta confirmar os campos e unidades disponíveis no iPhone.

## Passo a passo

### 0. Variáveis fixas
1. **Texto** → URL do serviço terminando em `/ingest`. **Definir Variável** `URL`.
2. **Texto** → o `INGEST_TOKEN`. **Definir Variável** `Token`.

### 1. Uma métrica (repita para cada uma)

| Métrica | Tipo na lista do iPhone | `<tipo>` |
|---|---|---|
| Passos | Passos | `steps` |
| FC em repouso | Frequência Cardíaca em Repouso | `resting_hr` |
| VFC | Variabilidade da Frequência Cardíaca | `hrv` |
| Sono | Sono | `sleep` |

1. **Buscar Amostras de Saúde**:
   - **Tipo:** escolha na lista do iPhone, conforme a tabela.
   - **Filtro:** `Data de Início` está nos últimos **3 dias**.
   - **Ordem:** por Data de Início, mais antigos primeiro.
   - **Sem limite e sem "Agrupar por".** Agrupar gera horários de fim instáveis, e cada reenvio viraria um registro novo.
2. Cinco ações **Combinar Texto**, todas com separador **Novas Linhas**, aplicadas às amostras encontradas:
   1. Data de Início, formatada como data personalizada `yyyy-MM-dd'T'HH:mm:ssXXXXX`.
   2. Data de Término, no mesmo formato.
   3. Valor.
   4. Unidade.
   5. Origem.
3. **Obter Conteúdo do URL**:
   - **URL:** a variável `URL`, método **POST**.
   - **Cabeçalho:** `Authorization` = `Bearer ` + `Token` (com o espaço).
   - **Corpo JSON:** campos `<tipo>_start`, `<tipo>_end`, `<tipo>_value`, `<tipo>_unit` e `<tipo>_source`, cada um com o texto combinado correspondente.
4. **Mostrar Notificação** com o resultado (resposta esperada: `{"ok": true, "samples": …}`).

Dica: monte Passos inteiro, teste, depois **duplique** o bloco e troque o tipo e os nomes dos campos.

Atenção: se o atalho for gerado por script, o nome do tipo precisa ser exatamente o que o iPhone reconhece. Um nome desconhecido não dá erro na importação, mas a busca falha com "Nenhuma Amostra Encontrada". Na dúvida, abra a ação no iPhone e escolha o tipo na lista.

### 2. Privacidade
Na primeira vez que cada tipo de dado é enviado, o iOS pergunta se o atalho pode enviar amostras de saúde para o domínio do serviço. Escolha **Permitir Sempre**. Sem isso, as automações ficam paradas nessa pergunta.

### 3. Automação
No iOS 26, uma automação é um atalho com gatilho: **+** › categoria **Automação** › escolha o gatilho › ação **Executar Atalho** › Health Sync.

O gatilho precisa disparar com o iPhone desbloqueado. Com ele bloqueado, o iOS não deixa ler o Saúde e nada chega ao servidor: uma automação de **Hora do Dia** às 22:10, com o iPhone bloqueado, não fez nenhum `POST`. Por isso, prefira **App › É Aberto**, com um app que você abre todo dia. Reenviar a mesma janela é idempotente, então rodar várias vezes por dia não duplica nada. Esse gatilho não dispara quando o app é aberto pelo Espelhamento do iPhone; teste com o iPhone na mão.

### 4. Histórico (carga inicial)
O atalho diário só cobre os últimos 3 dias. Para trazer o passado uma vez, duplique o atalho e mude só a cópia. Um ano amostra por amostra não funciona: a busca de passos e a de VFC param com "Houve um problema ao executar o atalho", porque são amostras demais.

| Busca | Na cópia | Resultado |
|---|---|---|
| Passos | últimos 365 dias, **Agrupar por: Dia**, "Preencher Inf. Ausente" desligado | um total por dia |
| FC em repouso | últimos 365 dias, sem agrupar | funciona (uma amostra por dia) |
| VFC | últimos 365 dias, **Agrupar por: Dia**, "Preencher Inf. Ausente" desligado | uma média por dia |
| Sono | não agrupe (os estágios se perdem); **últimos 90 dias** | 90 dias funcionam (cerca de 1.800 amostras); 120, 180 e 365 param com "Houve um problema" |

Cuidados:
- As amostras agrupadas chegam **sem origem** (`source` vazio). Nos dias que o atalho diário também já enviou, elas somam com as amostras brutas e o dia fica dobrado. Depois da carga, apague dos arquivos desses dias as amostras sem origem; as brutas sempre têm origem. Um envio com `<tipo>_complete`, como o do atalho gerado, faz essa troca sozinho em todos os dias que cobre, menos no primeiro.
- "Agrupar por: Dia" só soma as amostras: o total diário de passos também conta duas vezes o que iPhone e Watch registram juntos (veja os problemas conhecidos no AGENTS.md).
- Rode a cópia uma vez, com o Saúde acessível (iPhone desbloqueado ou pelo Espelhamento do iPhone), escolha "Permitir Uma Vez" nos avisos de privacidade e apague a cópia depois.

Quando uma busca para com "Houve um problema", a falha é no iPhone, antes do envio: o servidor nem recebe aquele tipo. Na carga de 120 dias de sono, por exemplo, passos e FC em repouso chegaram, e o sono não.

Para sono mais antigo que 90 dias, junte dois filtros de data na mesma busca e faça ela exigir os dois ao mesmo tempo: "está nos últimos 150 dias" e "não está nos últimos 90 dias", e assim por diante, 60 dias por vez. Esse caminho ainda não foi testado.

Limites: cada `POST` aceita até 5 MB e cada consulta MCP cobre até 366 dias.

## Armadilhas ao gerar o atalho por script

Um atalho gerado com `plistlib` é importado mesmo quando está errado. Estes erros já aconteceram:

- **Nome do tipo:** o plist guarda o nome que o app Atalhos usa por dentro, em inglês mesmo com o iPhone em português. Nem sempre é o nome do app Saúde: energia ativa é `Active Calories`, e preparo cardiorrespiratório é `VO2 Max`. Um nome que o Atalhos não conhece é importado sem erro, e a busca para tudo. A [tabela](#tipos-e-formatos-esperados) traz os nomes certos, e o app Atalhos do Mac tem a mesma lista, no binário do ActionKit.
- **Tipos que não existem no Atalhos:** exposição à luz do dia, distúrbios respiratórios, redução de som, notificações de ruído e esforço físico. Também não há ação para ler treinos, metas de atividade nem batimento a batimento.
- **O limite não deixa a busca rápida; a janela, sim.** O iPhone lê a janela inteira antes de cortar no limite. Dez anos de passos levaram mais de 20 segundos, mesmo para trazer 75 amostras.
- **Amostras demais numa ação só** param o atalho com "Houve um problema ao executar o atalho". Um envio com pouco mais de 2.500 passou; juntar dezenas de milhares, não.
- **Sono, horas em pé, atenção plena e alertas cardíacos** vêm sem unidade e sem origem. Atenção plena e alertas vêm também sem valor, e o gerador não manda essa coluna.
- **Sem data, sete dias:** uma busca sem filtro de data procura só nos últimos 7 dias. Escreva sempre o período.
- **Busca vazia para tudo:** o iPhone mostra "Nenhuma Amostra Encontrada", e nada depois dela roda. O aviso é o mesmo para nome errado, falta de permissão e falta de amostra no período. Por isso a janela de cada tipo é a maior que ainda fica rápida, e os tipos da lista local ficam de fora.
- **"Se" com a entrada do atalho vazia:** dá "Escolha um valor para cada parâmetro nesta ação". Passe a entrada por uma ação **Texto** antes de testar.
- **"Tem qualquer valor" num texto vazio é verdadeiro.** Para saber se há conteúdo, teste com "contém". Já uma variável que nunca recebeu nada conta como vazia.
- **Atalho que roda outro:** no iPhone funciona pelo nome e devolve texto, se o atalho chamado terminar com a ação **Parar e Gerar Saída** (`output`). O iPhone pergunta uma vez se pode; até alguém responder, uma automação pode ficar parada ali. No Mac, a confirmação aparece fora do app Atalhos.
- **Permissão dada no meio da execução** às vezes deixa a busca parada. Pare e rode de novo.
- **Assinar às vezes falha na primeira tentativa.** Repita o `shortcuts sign`.

Para testar a lógica sem o iPhone, importe no Mac e rode com `shortcuts run "Nome"`. As ações do Saúde não funcionam no Mac, e a pergunta de acesso à rede aparece fora do app Atalhos. Para testar sem importar nada, `tests/test_shortcut.py` executa as ações geradas contra o servidor, com dados inventados.

## Segurança do token
- O atalho que guarda o `INGEST_TOKEN` (o `Health Sync chave` ou o montado à mão) não deve ser compartilhado nem exportado. Quem tiver o token pode gravar ou sobrescrever dados.
- Se vazar, gere outro no Railway (variável `INGEST_TOKEN`), espere o redeploy e troque o texto nesse atalho.
- O `INGEST_TOKEN` não abre o `/mcp`, e vice-versa.

## Problemas comuns

| Sintoma | Causa provável |
|---|---|
| 401 | Token errado ou falta o `Bearer ` |
| 422 | Data sem fuso, ou colunas de uma métrica com número de linhas diferente; a resposta lista os primeiros erros |
| "Nenhuma Amostra Encontrada" | Tipo não reconhecido pelo iPhone (escolha na lista), permissão de leitura desligada em Ajustes › Saúde › Atalhos, ou nenhum dado no período |
| Nada chega de madrugada | O iOS pode bloquear o Saúde com o iPhone travado; a próxima execução cobre a janela de 3 dias |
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
