# Paridade com o HealthAPI

O health-sync existe para substituir o HealthAPI, um app que lê o Apple Health e o expõe ao Claude por MCP. Esta página mostra o que já está coberto e os limites que o dono aceitou. O trabalho está nas issues com o rótulo [`paridade`](https://github.com/fcoalcantarajr/health-sync/issues?q=label%3Aparidade).

## Situação

- **No ar pelo atalho:** chega sozinho. A [automação](atalho.md#4-automação) roda o atalho, e o servidor guarda e mostra. São os 33 tipos que o app Atalhos lê.
- **No ar pela exportação do app Saúde:** o app Atalhos não lê, então não chega sozinho. Alguém [exporta no iPhone e importa no Mac](historico.md), e o servidor guarda e mostra.
- **Limite aceito:** não dá para receber nem mostrar, e o dono aceitou ficar sem.

A situação fala do que o software faz, não de quais dados uma pessoa tem. Também não quer dizer "conferido": passos, distância, lances de escada, energia, exercício e minutos em pé já foram comparados com o app Saúde ([#29](https://github.com/fcoalcantarajr/health-sync/pull/29) e [#37](https://github.com/fcoalcantarajr/health-sync/pull/37)), e a conferência de todos os tipos é a [#23](https://github.com/fcoalcantarajr/health-sync/issues/23).

### O que a exportação manual implica

Esses dados param na última exportação e só voltam a ficar em dia quando alguém exporta e importa de novo. Até lá, um treino feito ontem não aparece, e a resposta não avisa que ele falta, a não ser que o atalho tenha a opção de treinos pelo app Actions: aí o treino chega sem a FC guardada com ele e sem a duração sem pausas. As amostras vão até a véspera da exportação; treinos, metas e batimento a batimento, até o dia dela. Uma meta mudada no iPhone também só muda aqui na importação seguinte.

Para saber até que dia há dado de cada tipo, de treinos e de batimento a batimento, veja a cobertura em `get_health_overview`. O dono aceitou essa atualização manual como limite.

### Ferramentas

| Ferramenta do HealthAPI | Situação no health-sync |
|---|---|
| `get_health_overview` | No ar, com a unidade, a cobertura e o último envio de cada tipo |
| `get_daily_summary` | No ar, com todos os tipos que tiverem dado no dia |
| `get_weekly_summary` | No ar |
| `get_trend` | No ar, com a opção de ver o menor ou o maior valor de cada dia |
| `get_samples` | No ar |
| `get_latest` | No ar |
| `get_sleep` | No ar |
| `get_workouts` | No ar, com atividade, horário, duração, energia e distância; os treinos chegam pela exportação e, com o app Actions, pelo atalho |
| `get_workout_heart_rate` | No ar; a FC chega pelo atalho e os treinos, pela exportação |

O batimento a batimento tem uma ferramenta própria, `get_heartbeats`.

### Tipos de dado

A chave do health-sync é usada no envio, no bucket e nas ferramentas. A regra de cada tipo (soma, média, unidade) está em [`metrics.py`](../src/health_sync/metrics.py).

| Grupo | HealthAPI → health-sync | Situação |
|---|---|---|
| Atividade | `stepCount` → `steps` | No ar pelo atalho; um dia guardado só como total, sem origem, soma iPhone e Watch até a exportação trazer as amostras dele |
| Atividade | `distanceWalkingRunning` → `distance`, `flightsClimbed` → `flights`, `activeEnergyBurned` → `active_energy`, `basalEnergyBurned` → `basal_energy`, `exerciseTime` → `exercise_min`, `appleStandTime` → `stand_min`, `appleStandHours` → `stand_hours`, `mindfulSession` → `mindful_min` | No ar pelo atalho |
| Atividade | `timeInDaylight` → `daylight_min` | No ar pela exportação do app Saúde |
| Metas | `activeEnergyBurnedGoal` → `goal_active_energy`, `appleExerciseTimeGoal` → `goal_exercise_min`, `appleStandHoursGoal` → `goal_stand_hours` | No ar pela exportação do app Saúde |
| Coração | `heartRate` → `heart_rate`, `restingHeartRate` → `resting_hr`, `walkingHeartRate` → `walking_hr`, `heartRateVariability` → `hrv`, `oxygenSaturation` → `oxygen`, `vo2Max` → `vo2max`, `highHeartRateEvent` → `high_hr_events` | No ar pelo atalho |
| Coração | `hypertensionEvent` → `hypertension_events`; eletrocardiograma → `ecg`, só com a data e o resultado | No ar pela exportação do app Saúde |
| Coração | `heartbeatSeries` (batimento a batimento) → `heartbeats`, lido por `get_heartbeats` | No ar pela exportação do app Saúde |
| Noite | sono → `sleep`, `respiratoryRate` → `respiratory_rate`, `wristTemperature` → `wrist_temp` | No ar pelo atalho |
| Noite | `breathingDisturbances` → `breathing_disturbances` | No ar pela exportação do app Saúde |
| Corpo | `bodyMass` → `weight`, `bodyFatPercentage` → `body_fat`, `bodyMassIndex` → `bmi`, `leanBodyMass` → `lean_mass` | No ar pelo atalho |
| Audição | `environmentalAudioExposure` → `env_audio`, `headphoneAudioExposure` → `headphone_audio` | No ar pelo atalho |
| Audição | `environmentalSoundReduction` → `sound_reduction`, `environmentalAudioExposureEvent` → `noise_events` | No ar pela exportação do app Saúde |
| Mobilidade | `appleWalkingSteadiness` → `walking_steadiness`, `walkingAsymmetryPercentage` → `walking_asymmetry`, `walkingDoubleSupportPercentage` → `double_support`, `walkingSpeed` → `walking_speed`, `walkingStepLength` → `step_length`, `sixMinuteWalkTestDistance` → `six_minute_walk`, `stairAscentSpeed` → `stair_up_speed`, `stairDescentSpeed` → `stair_down_speed` | No ar pelo atalho |
| Mobilidade | `physicalEffort` → `physical_effort` | No ar pela exportação do app Saúde |
| Treinos | treinos → `workouts` | No ar pela exportação do app Saúde; os novos, também pelo atalho com o app Actions |
| Treinos | rota, altitude, ritmo, potência, cadência, clima e queda da FC depois do fim | Limite aceito |
| Outros | alimentação e água, pressão arterial, sintomas, estado de espírito, medicamentos, ciclo menstrual, o traçado do eletrocardiograma e os demais tipos do Saúde que o HealthAPI aceita e não estão acima | Limite aceito |

A exportação também traz os anos anteriores dos tipos que chegam pelo atalho, mas o servidor só mostra o que foi importado. O dono aceitou como limite não carregar todos os anos; eles podem ser importados depois. Antes de comparar anos, veja em `get_health_overview` desde quando há dado de cada tipo.

## O que já foi feito

| PR | Entrega |
|---|---|
| [#1](https://github.com/fcoalcantarajr/health-sync/pull/1) | Envio em colunas: o atalho manda centenas de amostras sem repetir por item |
| [#2](https://github.com/fcoalcantarajr/health-sync/pull/2) | Cada sono conta inteiro na noite em que terminou, como no app Saúde |
| [#3](https://github.com/fcoalcantarajr/health-sync/pull/3), [#4](https://github.com/fcoalcantarajr/health-sync/pull/4) | Instruções para agentes de código e o plano B da revisão automática |
| [#5](https://github.com/fcoalcantarajr/health-sync/pull/5) | Por que o sono difere do HealthAPI quando começa antes das 18:00 |
| [#6](https://github.com/fcoalcantarajr/health-sync/pull/6) | Até um ano por consulta, gravações seguras e deploy automático da `main` |
| [#7](https://github.com/fcoalcantarajr/health-sync/pull/7), [#9](https://github.com/fcoalcantarajr/health-sync/pull/9), [#10](https://github.com/fcoalcantarajr/health-sync/pull/10) | Carga do histórico e os limites do iPhone em cada tipo |
| [#8](https://github.com/fcoalcantarajr/health-sync/pull/8) | FC em repouso usa a leitura mais nova do dia, não a média das versões |
| [#11](https://github.com/fcoalcantarajr/health-sync/pull/11) | Todos os tipos da tabela acima no servidor, as quatro ferramentas que faltavam e a limpeza do que o Saúde juntou ou apagou |
| [#25](https://github.com/fcoalcantarajr/health-sync/pull/25) | Média de som calculada pela energia, como se mede som |
| [#26](https://github.com/fcoalcantarajr/health-sync/pull/26) | Metas de atividade no resumo do dia e da semana; leitura em unidade desconhecida fica fora da conta e é avisada |
| [#27](https://github.com/fcoalcantarajr/health-sync/pull/27) | Gerador do atalho, que envia por grupos e só avisa quando algo falha; treinos em colunas no servidor |
| [#28](https://github.com/fcoalcantarajr/health-sync/pull/28) | Tabela dos 38 tipos, com nome, exemplo e unidade |
| [#29](https://github.com/fcoalcantarajr/health-sync/pull/29) | Passos, distância e lances de escada contados uma vez só quando iPhone e Watch registram juntos, como no app Saúde |
| [#30](https://github.com/fcoalcantarajr/health-sync/pull/30) | Tipos que o iPhone manda sem valor deixam de derrubar o envio inteiro |
| [#31](https://github.com/fcoalcantarajr/health-sync/pull/31) | Metas de dias passados: cada dia guarda a meta que valia nele |
| [#32](https://github.com/fcoalcantarajr/health-sync/pull/32) | Atalho versão 9: os 33 tipos pelos nomes que o app Atalhos usa, cada um com a sua janela, e o token num atalho à parte |
| [#33](https://github.com/fcoalcantarajr/health-sync/pull/33) | Importador da exportação do app Saúde: o passado, os treinos, as metas e os cinco tipos que o app Atalhos não lê |
| [#35](https://github.com/fcoalcantarajr/health-sync/pull/35) | Batimento a batimento de cada leitura de VFC, pela exportação, lido por `get_heartbeats` |
| [#36](https://github.com/fcoalcantarajr/health-sync/pull/36) | FC média, mínima e máxima de cada treino como o app Saúde as guarda |
| [#37](https://github.com/fcoalcantarajr/health-sync/pull/37) | Energia, exercício, minutos em pé e luz do dia contados uma vez só quando dois aparelhos registram juntos |
| [#39](https://github.com/fcoalcantarajr/health-sync/pull/39) | `health-sync doctor`: diz no Mac, só lendo, se a sincronização está em dia e o que falta provar |
| [#38](https://github.com/fcoalcantarajr/health-sync/pull/38) | Atalho versão 10: a execução automática que ficou pela metade é retomada, e só os grupos que faltam são enviados |
| [#41](https://github.com/fcoalcantarajr/health-sync/pull/41) | FC média do dia com o peso que o HealthKit dá a cada leitura, e som que passa da meia-noite contado nos dois dias |
| [#42](https://github.com/fcoalcantarajr/health-sync/pull/42) | Alertas de hipertensão e eletrocardiogramas, com data e resultado, pela exportação |

Fora do repositório, no iPhone e no claude.ai: o atalho versão 10 está instalado e já completou a sincronização sozinho, uma automação o chama ao abrir um app de uso diário, e o conector do claude.ai lê os dados.
