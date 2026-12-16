# Paridade com o HealthAPI

O health-sync existe para substituir o HealthAPI, um app que lê o Apple Health e o expõe ao Claude por MCP. Esta página mostra o que já está coberto e o que falta. O trabalho que falta está nas issues com o rótulo [`paridade`](https://github.com/fcoalcantarajr/health-sync/issues?q=label%3Aparidade).

## Situação

- **No ar:** o atalho envia e o servidor mostra.
- **Servidor pronto:** o servidor guarda e mostra, mas o atalho ainda não envia.
- **Falta:** ainda não dá para receber ou mostrar.

A situação fala do que o software faz, não de quais dados uma pessoa tem.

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
| `get_workouts` | Servidor pronto: o atalho ainda não envia treinos |
| `get_workout_heart_rate` | Servidor pronto: depende dos treinos e da FC contínua |

### Tipos de dado

A chave do health-sync é usada no envio, no bucket e nas ferramentas. A regra de cada tipo (soma, média, unidade) está em [`metrics.py`](../src/health_sync/metrics.py).

| Grupo | HealthAPI → health-sync | Situação |
|---|---|---|
| Atividade | `stepCount` → `steps` | No ar; só os dias da carga do histórico, sem origem, ainda somam iPhone e Watch |
| Atividade | `distanceWalkingRunning` → `distance`, `flightsClimbed` → `flights`, `activeEnergyBurned` → `active_energy`, `basalEnergyBurned` → `basal_energy`, `exerciseTime` → `exercise_min`, `appleStandTime` → `stand_min`, `appleStandHours` → `stand_hours`, `timeInDaylight` → `daylight_min`, `mindfulSession` → `mindful_min` | Servidor pronto |
| Metas | `activeEnergyBurnedGoal` → `goal_active_energy`, `appleExerciseTimeGoal` → `goal_exercise_min`, `appleStandHoursGoal` → `goal_stand_hours` | Servidor pronto; a origem é a exportação do app Saúde, porque o app Atalhos não lê metas |
| Coração | `restingHeartRate` → `resting_hr`, `heartRateVariability` → `hrv` | No ar |
| Coração | `heartRate` → `heart_rate`, `walkingHeartRate` → `walking_hr`, `vo2Max` → `vo2max`, `highHeartRateEvent` → `high_hr_events` | Servidor pronto |
| Coração | `heartbeatSeries` (batimento a batimento) → `heartbeats`, lido por `get_heartbeats` | Servidor pronto; a origem é a exportação do app Saúde, porque o app Atalhos não lê |
| Noite | sono → `sleep` | No ar |
| Noite | `respiratoryRate` → `respiratory_rate`, `wristTemperature` → `wrist_temp`, `breathingDisturbances` → `breathing_disturbances` | Servidor pronto |
| Corpo | `bodyMass` → `weight`, `bodyFatPercentage` → `body_fat`, `bodyMassIndex` → `bmi`, `leanBodyMass` → `lean_mass` | Servidor pronto |
| Audição | `environmentalAudioExposure` → `env_audio`, `environmentalSoundReduction` → `sound_reduction`, `headphoneAudioExposure` → `headphone_audio`, `environmentalAudioExposureEvent` → `noise_events` | Servidor pronto |
| Mobilidade | `appleWalkingSteadiness` → `walking_steadiness`, `walkingAsymmetryPercentage` → `walking_asymmetry`, `walkingDoubleSupportPercentage` → `double_support`, `walkingSpeed` → `walking_speed`, `walkingStepLength` → `step_length`, `sixMinuteWalkTestDistance` → `six_minute_walk`, `stairAscentSpeed` → `stair_up_speed`, `stairDescentSpeed` → `stair_down_speed`, `physicalEffort` → `physical_effort` | Servidor pronto |
| Treinos | treinos → `workouts` | Falta o envio; o servidor guarda e mostra |

O health-sync também aceita `oxygen` (oxigênio no sangue).

Todos esses tipos também entram pela [exportação do app Saúde](historico.md), com os anos anteriores e com o que o app Atalhos não lê.

"Servidor pronto" não é "conferido": o servidor já entende as unidades e os rótulos que o iPhone manda, mas falta comparar os números com os do app Saúde.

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
| [#11](https://github.com/fcoalcantarajr/health-sync/pull/11) | Servidor pronto para todos os tipos acima, as quatro ferramentas que faltavam e a limpeza do que o Saúde juntou ou apagou |

Fora do repositório, no iPhone e no claude.ai: o atalho roda sozinho ao abrir um app de uso diário, o primeiro envio automático chegou ao servidor e o conector do claude.ai lê os dados.
