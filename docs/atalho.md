# Montando o Atalho "Health Sync"

Arquivos `.shortcut` não assinados não podem ser importados, então o atalho é montado à mão no app Atalhos. Leva uns 15 minutos.

## Formato que o servidor espera

```json
{
  "samples": [
    {"type": "steps", "start": "2026-12-14T00:00:00-03:00", "end": "2026-12-14T23:59:59-03:00",
     "value": "8.432", "unit": "count", "source": "iPhone"}
  ],
  "workouts": [
    {"activity": "Corrida", "start": "2026-12-14T06:00:00-03:00", "end": "2026-12-14T06:40:00-03:00",
     "energy_kcal": "350", "distance_km": "5,2", "source": "Apple Watch"}
  ]
}
```

- `type`: `steps`, `resting_hr`, `hrv` ou `sleep`.
- Datas **sempre com fuso** (ISO 8601). Sem fuso o servidor rejeita (422).
- Números podem vir no formato brasileiro (`72,5`, `8.432`); o servidor converte.
- Sono: `value` é o nome do estágio como o iPhone mostra (`Na Cama`, `Essencial`, `Profundo`, `REM`, `Acordado`… em PT ou EN).

## Passo a passo

### 0. Variáveis fixas
1. **Texto** → cole a URL do serviço terminando em `/ingest`. Renomeie a variável para `URL`.
2. **Texto** → cole o `INGEST_TOKEN`. Renomeie para `Token`.
3. **Data** → `Data Atual`; **Ajustar Data** → subtrair **3 dias**. Renomeie para `Desde`. (Janela de 3 dias cobre dias em que o atalho não rodou; reenvio não duplica.)
4. **Lista** vazia → **Definir Variável** `Amostras`.

### 1. Uma métrica (repita para cada uma)

| Métrica | Tipo no Health | Agrupar por | `type` |
|---|---|---|---|
| Passos | Passos | **Dia** (evita contar iPhone + Watch em dobro) | `steps` |
| FC repouso | Frequência Cardíaca em Repouso | Nenhum | `resting_hr` |
| VFC | Variabilidade da Frequência Cardíaca | Nenhum | `hrv` |
| Sono | Análise do Sono | Nenhum | `sleep` |

Para cada linha:
1. **Buscar Amostras de Saúde** → Tipo conforme a tabela; filtro `Data de Início` **é após** `Desde`; Agrupar conforme a tabela; sem limite.
2. **Repetir com Cada** item:
   1. **Formatar Data** → `Data de Início` do *Item Repetido*, formato **ISO 8601**, *Incluir Hora* ligado. Repita para `Data de Término`.
   2. **Dicionário** com as chaves (todas Texto):
      - `type` → valor da tabela
      - `start` → data de início formatada
      - `end` → data de término formatada
      - `value` → *Item Repetido* › **Valor**
      - `unit` → *Item Repetido* › **Unidade**
      - `source` → *Item Repetido* › **Origem**
   3. **Adicionar à Variável** `Amostras`.
3. **Fim da Repetição**.

Dica: monte a métrica de Passos completa, teste, depois **duplique** o bloco e troque tipo/`type`.

### 2. Treinos (se disponível)
O suporte a treinos no app Atalhos varia por versão do iOS. Se **Buscar Amostras de Saúde** oferecer *Treinos*, crie a lista `Treinos` com um dicionário por item: `activity` (Tipo de Treino), `start`, `end`, `energy_kcal` (Energia Ativa), `distance_km` (Distância). Se não oferecer, pule: o servidor aceita `workouts` vazio.

### 3. Envio
1. **Obter Conteúdo do URL** → `URL`
   - Método **POST**
   - Cabeçalho `Authorization` = `Bearer ` + `Token` (com espaço)
   - Corpo **JSON**: campo `samples` tipo **Matriz** = variável `Amostras`; campo `workouts` tipo **Matriz** = `Treinos` (ou vazio)
2. **Mostrar Notificação** com o resultado (opcional; resposta esperada: `{"ok": true, "samples": …}`).

### 4. Automação
Atalhos › Automação › **Hora do Dia** (ex.: 07:30 e 21:00) › **Executar Imediatamente** › Health Sync.

## Segurança do token
- O Atalho preenchido contém o `INGEST_TOKEN`: não compartilhe nem exporte. Quem tiver o token pode gravar ou sobrescrever dados.
- Se vazar, gere outro no Railway (variável `INGEST_TOKEN`), espere o redeploy e cole o novo no Atalho.
- O `INGEST_TOKEN` não abre o `/mcp` (e vice-versa).

## Problemas comuns

| Sintoma | Causa provável |
|---|---|
| 401 | Token errado ou falta o `Bearer ` |
| 422 | Data sem fuso (Formatar Data não está em ISO 8601) ou `type` digitado errado — a resposta lista os primeiros erros |
| Nada chega de madrugada | iPhone travado: o Health fica inacessível. A próxima execução desbloqueada cobre a janela de 3 dias |
| Passos dobrados | Faltou **Agrupar por Dia** |
