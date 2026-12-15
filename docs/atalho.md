# Montando o Atalho "Health Sync"

O atalho lê os últimos 3 dias do Apple Health e faz um `POST /ingest` por métrica. Cada campo vai como uma coluna de texto, uma linha por amostra. Assim o atalho não precisa de "Repetir com Cada", que leva minutos com algumas centenas de amostras.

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
- Datas **sempre com fuso** (formato `yyyy-MM-dd'T'HH:mm:ssXXXXX`). Sem fuso, o servidor responde 422.
- Números podem vir no formato brasileiro (`72,5`, `8.432`); o servidor converte.
- No sono, `value` é o nome do estágio como o iPhone mostra (`Na Cama`, `Essencial`, `Profundo`, `REM`, `Sem Dormir`…, em português ou inglês).
- O formato antigo, com uma lista `samples` de objetos, continua sendo aceito.

Campos opcionais, para um atalho que sincroniza todos os tipos:

- `<tipo>_complete`: `true` quando o envio traz todas as amostras do tipo entre a primeira e a última dele. Toda busca ordenada por data é assim, com ou sem limite. O servidor então apaga o que guardou nesse intervalo e o Saúde não tem mais. Não mande numa carga com "Agrupar por: Dia".
- `sync_finished`: `true` num último envio, depois que todos os tipos chegaram. É o que `GET /ingest/recent` consulta para dizer se vale a pena sincronizar de novo.
- `goal_active_energy` (kcal), `goal_exercise_min` (minutos) e `goal_stand_hours` (horas): as metas diárias de atividade, como número ou texto (`500`, `1.200`, `12`). Ausente ou vazio não muda nada. Zero, negativo ou texto que não é número recusa o envio inteiro com 422.
  - Cada meta vale a partir do dia em que chega. Os dias anteriores ficam com a antiga, ou sem meta; de vários envios no mesmo dia, vale o último.
  - Podem ir em todo envio: o servidor só grava quando a meta muda. O resumo do dia mostra a meta, o valor e se ela foi batida; o da semana, em quantos dias.
- Com `POST /ingest?reply=text`, o servidor responde só `accepted`, mais fácil de testar no atalho do que um JSON.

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
- As amostras agrupadas chegam **sem origem** (`source` vazio). Nos dias que o atalho diário também já enviou, elas somam com as amostras brutas e o dia fica dobrado. Depois da carga, apague dos arquivos desses dias as amostras sem origem; as brutas sempre têm origem.
- "Agrupar por: Dia" só soma as amostras: o total diário de passos também conta duas vezes o que iPhone e Watch registram juntos (veja os problemas conhecidos no AGENTS.md).
- Rode a cópia uma vez, com o Saúde acessível (iPhone desbloqueado ou pelo Espelhamento do iPhone), escolha "Permitir Uma Vez" nos avisos de privacidade e apague a cópia depois.

Quando uma busca para com "Houve um problema", a falha é no iPhone, antes do envio: o servidor nem recebe aquele tipo. Na carga de 120 dias de sono, por exemplo, passos e FC em repouso chegaram, e o sono não.

Para sono mais antigo que 90 dias, junte dois filtros de data na mesma busca e faça ela exigir os dois ao mesmo tempo: "está nos últimos 150 dias" e "não está nos últimos 90 dias", e assim por diante, 60 dias por vez. Esse caminho ainda não foi testado.

Limites: cada `POST` aceita até 5 MB e cada consulta MCP cobre até 366 dias.

## Armadilhas ao gerar o atalho por script

Um atalho gerado com `plistlib` é importado mesmo quando está errado. Estes erros já aconteceram:

- **Nome do tipo:** o plist guarda o nome em inglês do app Saúde (`Active Energy`, `Walking + Running Distance`, `Cardio Fitness`), mesmo com o iPhone em português. Está confirmado para os quatro tipos do atalho atual; os outros nomes ainda não passaram por um envio real. A lista está no Mac, em `/System/Library/Frameworks/HealthKit.framework/Versions/A/Resources/`, nos arquivos `Localizable-*.loctable`.
- **Sem data, sete dias:** uma busca sem filtro de data procura só nos últimos 7 dias. Escreva sempre o período.
- **Busca vazia para tudo:** o iPhone mostra "Nenhuma Amostra Encontrada", e nada depois dela roda. O aviso é o mesmo para nome errado, falta de permissão e falta de amostra no período. Uma saída, ainda não testada: em vez dos últimos dias, buscar as N amostras mais recentes num período de anos, com `<tipo>_complete`.
- **"Se" com a entrada do atalho vazia:** dá "Escolha um valor para cada parâmetro nesta ação". Passe a entrada por uma ação **Texto** antes de testar.
- **"Tem qualquer valor" num texto vazio é verdadeiro.** Para saber se há conteúdo, teste com "contém". Já uma variável que nunca recebeu nada conta como vazia.
- **Atalho que roda outro:** no Mac, a execução ficou parada esperando uma confirmação que aparece fora do app Atalhos. Numa automação isso pode travar tudo, então prefira um atalho só.
- **Assinar às vezes falha na primeira tentativa.** Repita o `shortcuts sign`.

Para testar a lógica sem o iPhone, importe no Mac e rode com `shortcuts run "Nome"`. As ações do Saúde não funcionam no Mac, e a pergunta de acesso à rede aparece fora do app Atalhos.

## Segurança do token
- O atalho preenchido contém o `INGEST_TOKEN`: não compartilhe nem exporte. Quem tiver o token pode gravar ou sobrescrever dados.
- Se vazar, gere outro no Railway (variável `INGEST_TOKEN`), espere o redeploy e cole o novo no atalho.
- O `INGEST_TOKEN` não abre o `/mcp`, e vice-versa.

## Problemas comuns

| Sintoma | Causa provável |
|---|---|
| 401 | Token errado ou falta o `Bearer ` |
| 422 | Data sem fuso, ou colunas de uma métrica com número de linhas diferente; a resposta lista os primeiros erros |
| "Nenhuma Amostra Encontrada" | Tipo não reconhecido pelo iPhone (escolha na lista), permissão de leitura desligada em Ajustes › Saúde › Atalhos, ou nenhum dado no período |
| Nada chega de madrugada | O iOS pode bloquear o Saúde com o iPhone travado; a próxima execução cobre a janela de 3 dias |
| Passos diferentes do app Saúde | Num dia da carga do histórico, sem origem, não dá para separar iPhone e Watch. Nos outros, veja se o Watch está acima do iPhone em Passos › Fontes de Dados e Acesso: o servidor supõe essa ordem |
