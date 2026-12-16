# Histórico pela exportação do app Saúde

O atalho traz só as amostras mais novas de cada tipo, e cinco tipos ele nem consegue ler: `daylight_min`, `breathing_disturbances`, `sound_reduction`, `noise_events` e `physical_effort`. Treinos e metas dos anéis, muito menos. A exportação do próprio app Saúde tem tudo, de todos os anos. Um comando no Mac lê esse arquivo e envia ao servidor.

## Passo a passo

1. **No iPhone:** app Saúde › sua foto › **Exportar Todos os Dados de Saúde**. Demora alguns minutos. Mande o `exportar.zip` para o Mac por AirDrop e guarde **fora da pasta do repositório**, que é público: o arquivo tem tudo o que o Saúde sabe de você, sem senha.
2. **No Mac, veja o que há nele**, sem enviar nada:

   ```bash
   uv run python -m health_sync.apple_export ~/Downloads/exportar.zip --dry-run
   ```

   Cada linha traz o tipo, quantas amostras, o período e a unidade. Nas metas, quantos dias e quantas vezes elas mudaram. Uma unidade com `unknown to the server` seria guardada, mas ficaria fora das contas.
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
| `--types heart_rate,sleep` | só esses tipos, pelas chaves de [`metrics.py`](../src/health_sync/metrics.py), mais `workouts` (treinos) e `goals` (metas) |
| `--dry-run` | mostra, sem enviar |

Se a conexão cair no meio, rode o mesmo comando de novo.

## O que acontece com o que já está no servidor

- **Nada duplica.** O servidor reconhece uma amostra pelo início, pelo fim e pela origem, e o importador manda os três como o atalho manda. Repetir a importação não muda nada. Se o Saúde tem duas amostras iguais, porque o aparelho gravou a mesma caminhada duas vezes, vão as duas, e as duas contam.
- **O dia da exportação fica para o atalho.** Ele ainda não tinha acabado quando o arquivo foi gerado, e o Watch entrega algumas amostras ao iPhone com minutos de atraso: importar esse dia apagaria as que o atalho já mandou e o arquivo não tem. Use `--until` para incluí-lo mesmo assim. Treinos e metas desse dia vão, porque o atalho não os envia.
- **O que o Saúde não tem mais sai.** De cada tipo, o servidor apaga o que guardou entre a primeira e a última amostra enviadas e que não está no arquivo. Por isso, **use sempre uma exportação nova**: uma antiga apagaria o que entrou no Saúde depois dela com data anterior, como um peso anotado com atraso.
- **Os totais diários antigos de passos e VFC dão lugar às amostras,** menos no primeiro dia da importação: ali o servidor não tem como saber se a manhã veio e mantém o total. Se já existe histórico em totais diários, comece na véspera do primeiro dia dele: com totais a partir de 10 de março, use `--since` com 9 de março.
- **Os valores têm até seis dígitos.** O atalho manda mais casas, então um dia que os dois cobrem pode mudar depois da sexta.

## Treinos e metas

- **Treinos:** atividade, início, fim, duração sem as pausas, energia ativa e distância. A atividade vai com o nome em inglês da Apple, como `Traditional Strength Training`. A FC de cada treino sai das leituras de `heart_rate` no horário dele.
- **Metas:** cada dia recebe as metas que tinha. Se o arquivo terminou há no máximo dois dias, as mais novas passam a valer também de hoje em diante. Num arquivo mais antigo, elas podem ter mudado, e só os dias dele recebem meta. Se a meta mudar no app, importe outra vez.

## O que não vai

Batimento a batimento, eletrocardiogramas, rotas de treino e os tipos que o servidor não conhece. O `--dry-run` conta os batimentos e lista esses tipos.
