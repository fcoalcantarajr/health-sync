# Histórico pela exportação do app Saúde

O atalho traz só as amostras mais novas de cada tipo, e sete tipos ele nem consegue ler: `daylight_min`, `breathing_disturbances`, `sound_reduction`, `noise_events`, `physical_effort`, `hypertension_events` e `ecg`. Treinos, metas dos anéis e batimento a batimento, muito menos. A exportação do próprio app Saúde tem tudo, de todos os anos. Um comando no Mac lê esse arquivo e envia ao servidor.

## Passo a passo

1. **No iPhone:** app Saúde › sua foto › **Exportar Todos os Dados de Saúde**. Demora alguns minutos. Mande o `exportar.zip` para o Mac por AirDrop e guarde **fora da pasta do repositório**, que é público: o arquivo tem tudo o que o Saúde sabe de você, sem senha.
2. **No Mac, veja o que há nele**, sem enviar nada:

   ```bash
   uv run python -m health_sync.apple_export ~/Downloads/exportar.zip --dry-run
   ```

   Cada linha traz o tipo, quantas amostras, o período e a unidade. No batimento a batimento, quantas séries e quantos batimentos. Nas metas, quantos dias e quantas vezes elas mudaram. Uma unidade com `unknown to the server` seria guardada, mas ficaria fora das contas.
3. **Envie.** O token vem só da variável de ambiente `INGEST_TOKEN`. Digitado assim, ele não aparece na tela nem fica no histórico do terminal:

   ```bash
   read -rs INGEST_TOKEN && export INGEST_TOKEN
   uv run python -m health_sync.apple_export ~/Downloads/exportar.zip --url https://<serviço>
   unset INGEST_TOKEN
   ```
4. **Apague o zip** quando terminar.

| Opção | Efeito |
|---|---|
| `--since 2026-01-01` | começa nesse dia; sem ela, do começo do arquivo |
| `--until 2026-06-30` | termina nesse dia; sem ela, na véspera da exportação |
| `--types heart_rate,sleep` | só esses tipos, pelas chaves de [`metrics.py`](../src/health_sync/metrics.py), mais `heartbeats` (batimento a batimento), `workouts` (treinos) e `goals` (metas) |
| `--dry-run` | mostra, sem enviar |

Se a conexão cair no meio, rode o mesmo comando de novo.

O que só vem por aqui não chega sozinho: para dados novos, repita os passos com outra exportação.

## O que acontece com o que já está no servidor

- **Nada duplica.** O servidor reconhece uma amostra pelo início, pelo fim e pela origem, e o importador manda os três como o atalho manda. Repetir a importação não muda nada. Se o Saúde tem duas amostras iguais, porque o aparelho gravou a mesma caminhada duas vezes, vão as duas, e as duas contam.
- **O dia da exportação fica para o atalho.** Ele ainda não tinha acabado quando o arquivo foi gerado, e o Watch entrega algumas amostras ao iPhone com minutos de atraso: importar esse dia apagaria as que o atalho já mandou e o arquivo não tem. Use `--until` para incluí-lo mesmo assim. Treinos, metas e batimento a batimento desse dia vão, porque o atalho não os envia.
- **O que o Saúde não tem mais sai.** De cada tipo, o servidor apaga o que guardou entre a primeira e a última amostra enviadas e que não está no arquivo. Por isso, **use sempre uma exportação nova**: uma antiga apagaria o que entrou no Saúde depois dela com data anterior, como um peso anotado com atraso.
- **Os totais diários antigos de passos e VFC dão lugar às amostras,** menos no primeiro dia da importação: ali o servidor não tem como saber se a manhã veio e mantém o total. Se já existe histórico em totais diários, comece na véspera do primeiro dia dele: com totais a partir de 10 de março, use `--since` com 9 de março.
- **Os valores têm até seis dígitos.** O atalho manda mais casas, então um dia que os dois cobrem pode mudar depois da sexta.

## Treinos e metas

- **Treinos:** atividade, início, fim, duração sem as pausas, energia ativa e distância. A atividade vai com o nome em inglês da Apple, como `Traditional Strength Training`. A FC média, mínima e máxima vão com o treino, como o Saúde as guarda. Em treino sem elas, saem das leituras de `heart_rate` no horário dele, de onde vem sempre a série de `get_workout_heart_rate`. Para completar treinos enviados antes disso, importe de novo com `--types workouts`. Os treinos novos também podem vir pelo atalho, com o app Actions ([docs/atalho.md](atalho.md#treinos-pelo-app-actions)); a FC e a duração sem pausas deles continuam vindo daqui.
- **Metas:** cada dia recebe as metas que tinha. Se o arquivo terminou há no máximo dois dias, as mais novas passam a valer também de hoje em diante. Num arquivo mais antigo, elas podem ter mudado, e só os dias dele recebem meta. Se a meta mudar no app, importe outra vez.

## Batimento a batimento

Cada leitura de VFC do Watch guarda os batimentos de mais ou menos um minuto. Eles vão como uma série ligada à leitura pelo mesmo início, fim e origem. O servidor guarda um objeto por dia, separado dos tipos, e `get_heartbeats` mostra até 7 dias e 100 séries por consulta. Se houver mais séries do que o limite pedido, a resposta avisa e diz quantas são. O formato no `POST /ingest`:

```json
{
  "heartbeats": [
    {
      "start": "2026-12-14T03:00:00-03:00",
      "end": "2026-12-14T03:01:00-03:00",
      "source": "Watch",
      "beats": [[1.0, 60], [2.0, 60], [2.9, 67], [5.9, 67]]
    }
  ]
}
```

Cada batimento é um par: os segundos depois do início e o `bpm` daquele instante. O `bpm` vai junto porque a gravação perde batimentos. Ele vem do intervalo real anterior, então um intervalo bem maior do que ele indica é um buraco: no exemplo, entre 2,9 s e 5,9 s. A ferramenta separa os trechos sem buraco, para ninguém calcular a variação por cima dele. Batimento que não é número, fora de ordem ou fora do intervalo da leitura recusa o envio com 422, e a resposta diz qual.

O importador manda também `"heartbeats_complete": "true"`: como nos outros tipos, o servidor apaga as séries guardadas entre a primeira e a última do envio que não vieram nele.

## O que não vai

- **O traçado do eletrocardiograma.** Vão só a data e o resultado de cada um, com as palavras do iPhone, e `get_samples` de `ecg` os mostra. Na exportação, cada eletrocardiograma é um arquivo à parte, com o nome e a data de nascimento no começo: eles não são enviados nem aparecem em mensagens de erro. O importador entende o arquivo de um iPhone em português ou em inglês.
- **As rotas de treino.**
- **Os tipos que o servidor não conhece.** O `--dry-run` lista quais são.
