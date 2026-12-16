# Paridade com o HealthAPI

O health-sync existe para substituir o HealthAPI, um app que lê o Apple Health e o expõe ao Claude por MCP. Esta página mostra o que já está coberto e o que falta. O trabalho que falta está nas issues com o rótulo [`paridade`](https://github.com/fcoalcantarajr/health-sync/issues?q=label%3Aparidade).

## Situação

- **No ar, pelo atalho:** o atalho envia sozinho e o servidor mostra. São os 33 tipos que o app Atalhos lê.
- **Servidor pronto; entra pela exportação:** o servidor guarda e mostra, mas o app Atalhos não lê. O dado entra quando a pessoa importa a [exportação do app Saúde](historico.md).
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
| `get_workouts` | Servidor pronto; os treinos entram pela exportação |
| `get_workout_heart_rate` | Servidor pronto; a FC vem pelo atalho e os treinos, pela exportação |

### Tipos de dado

A chave do health-sync é usada no envio, no bucket e nas ferramentas. A regra de cada tipo (soma, média, unidade) está em [`metrics.py`](../src/health_sync/metrics.py).

| Grupo | HealthAPI → health-sync | Situação |
|---|---|---|
| Atividade | `stepCount` → `steps` | No ar, pelo atalho; só os dias da carga do histórico, sem origem, ainda somam iPhone e Watch |
| Atividade | `distanceWalkingRunning` → `distance`, `flightsClimbed` → `flights`, `activeEnergyBurned` → `active_energy`, `basalEnergyBurned` → `basal_energy`, `exerciseTime` → `exercise_min`, `appleStandTime` → `stand_min`, `appleStandHours` → `stand_hours`, `mindfulSession` → `mindful_min` | No ar, pelo atalho |
| Atividade | `timeInDaylight` → `daylight_min` | Servidor pronto; entra pela exportação |
| Metas | `activeEnergyBurnedGoal` → `goal_active_energy`, `appleExerciseTimeGoal` → `goal_exercise_min`, `appleStandHoursGoal` → `goal_stand_hours` | Servidor pronto; a origem é a exportação do app Saúde, porque o app Atalhos não lê metas |
| Coração | `restingHeartRate` → `resting_hr`, `heartRateVariability` → `hrv` | No ar, pelo atalho |
| Coração | `heartRate` → `heart_rate`, `walkingHeartRate` → `walking_hr`, `vo2Max` → `vo2max`, `highHeartRateEvent` → `high_hr_events` | No ar, pelo atalho |
| Coração | `heartbeatSeries` (batimento a batimento) | Falta: o app Atalhos não lê; a exportação traz, e o servidor ainda não guarda ([#34](https://github.com/fcoalcantarajr/health-sync/issues/34)) |
| Noite | sono → `sleep` | No ar, pelo atalho |
| Noite | `respiratoryRate` → `respiratory_rate`, `wristTemperature` → `wrist_temp` | No ar, pelo atalho |
| Noite | `breathingDisturbances` → `breathing_disturbances` | Servidor pronto; entra pela exportação |
| Corpo | `bodyMass` → `weight`, `bodyFatPercentage` → `body_fat`, `bodyMassIndex` → `bmi`, `leanBodyMass` → `lean_mass` | No ar, pelo atalho |
| Audição | `environmentalAudioExposure` → `env_audio`, `headphoneAudioExposure` → `headphone_audio` | No ar, pelo atalho |
| Audição | `environmentalSoundReduction` → `sound_reduction`, `environmentalAudioExposureEvent` → `noise_events` | Servidor pronto; entra pela exportação |
| Mobilidade | `appleWalkingSteadiness` → `walking_steadiness`, `walkingAsymmetryPercentage` → `walking_asymmetry`, `walkingDoubleSupportPercentage` → `double_support`, `walkingSpeed` → `walking_speed`, `walkingStepLength` → `step_length`, `sixMinuteWalkTestDistance` → `six_minute_walk`, `stairAscentSpeed` → `stair_up_speed`, `stairDescentSpeed` → `stair_down_speed` | No ar, pelo atalho |
| Mobilidade | `physicalEffort` → `physical_effort` | Servidor pronto; entra pela exportação |
| Treinos | treinos → `workouts` | Servidor pronto; entra pela exportação |

O health-sync também recebe `oxygen` (oxigênio no sangue), pelo atalho.

Todos esses tipos também entram pela [exportação do app Saúde](historico.md), com os anos anteriores e com o que o app Atalhos não lê.

Nenhuma das duas situações quer dizer "conferido". Passos, distância e lances de escada já foram comparados com o app Saúde (#29); os outros tipos ficam para a [#23](https://github.com/fcoalcantarajr/health-sync/issues/23).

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
| [#25](https://github.com/fcoalcantarajr/health-sync/pull/25) | Média de som calculada pela energia, como se mede som |
| [#26](https://github.com/fcoalcantarajr/health-sync/pull/26) | Metas de atividade no resumo do dia e da semana; leitura em unidade desconhecida fica fora da conta e é avisada |
| [#27](https://github.com/fcoalcantarajr/health-sync/pull/27) | Gerador do atalho, que envia por grupos e só avisa quando algo falha; treinos em colunas no servidor |
| [#28](https://github.com/fcoalcantarajr/health-sync/pull/28) | Tabela dos 38 tipos, com nome, exemplo e unidade |
| [#29](https://github.com/fcoalcantarajr/health-sync/pull/29) | Passos, distância e lances de escada contados uma vez só quando iPhone e Watch registram juntos, como no app Saúde |
| [#30](https://github.com/fcoalcantarajr/health-sync/pull/30) | Tipos que o iPhone manda sem valor deixam de derrubar o envio inteiro |
| [#31](https://github.com/fcoalcantarajr/health-sync/pull/31) | Metas de dias passados: cada dia guarda a meta que valia nele |
| [#32](https://github.com/fcoalcantarajr/health-sync/pull/32) | Atalho versão 9: os 33 tipos pelos nomes que o app Atalhos usa, cada um com a sua janela, e o token num atalho à parte |
| [#33](https://github.com/fcoalcantarajr/health-sync/pull/33) | Importador da exportação do app Saúde: o passado, os treinos, as metas e os cinco tipos que o app Atalhos não lê |

Fora do repositório, no iPhone e no claude.ai: o atalho versão 9 está instalado e já completou uma sincronização, uma automação o chama ao abrir um app de uso diário, e o conector do claude.ai lê os dados.
