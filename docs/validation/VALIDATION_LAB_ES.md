# MASSIVE Validation Lab

## Propósito

Validation Lab es un entorno ejecutable para calibrar MASSIVE y validarlo de forma independiente contra evidencia del mundo real. Implementa el workflow T1-T7 con comandos sellados y reproducibles, y reporta `PASS`, `FAIL` o `BLOCKED` para cada gate.

Identidad canónica del proyecto: **Mathematical Architecture for Scalable Social Interactions and Virtual Engine**.

## Reglas no negociables

- El calibrador escribe un artefacto candidato; nunca escribe el veredicto de validación.
- El pre-registro es inmutable, está autenticado con HMAC-SHA256 y vincula código, configuración, hashes de datos, splits, umbrales, priors y semillas. La clave vive fuera del repositorio en `~/.config/massive/preregistration.key` por defecto; `MASSIVE_PREREG_KEY_FILE` permite cambiarla.
- Los pronósticos ciegos parten de condiciones de día 0 y no asimilan observaciones del holdout.
- Solo se agrupan casos con el mismo `target_variable`, `target_units` y `observation_operator`.
- El validador autentica el rol, método, éxito, IDs de entrenamiento, vínculo de código, hash de pre-registro y payload científico completo del candidato con HMAC-SHA256.
- Los datos sintéticos se usan únicamente para smoke, estrés y recuperación de parámetros.
- Los experimentos reales, observaciones distribucionales, mediciones GPU o revisión experta ausentes se reportan `BLOCKED`; nunca se inventan.
- Cada artefacto registra commit, semillas, versiones de paquetes, hashes de entrada y hashes de salida.

## Contrato de inicialización y mecanismos

Calibración, pronóstico ciego, recuperación sintética y sensibilidad Morris usan el mismo helper observable-a-estado de día 0 y la misma derivación de semillas. Los miembros del ensemble comparten ese estado latente inicial, pero conservan semillas independientes para el ruido de proceso. La configuración de mecanismos se lee del bloque anidado `mechanisms`, y el gate de fidelidad LOD usa los parámetros σ/ε/λ del candidato calibrado en lugar de física por defecto. Los resúmenes de priors publican la desviación estándar truncada, no su varianza.

El FAIL real reproducido y las correcciones de pipeline están documentados en [REAL_VALIDATION_DIAGNOSIS.md](REAL_VALIDATION_DIAGNOSIS.md). No se cambió ningún threshold ni split de datos reales.

## Selección de protocolo solo train

`make validate-lab-select` construye folds walk-forward dentro de los slices externos de entrenamiento y compara objetivos de calibración, rondas ABC, muestreo/resumen de ensemble, mezclas con persistencia e intervalos raw/conformales con selección leave-one-fold-out. El comando escribe un reporte JSON estricto y una configuración YAML seleccionada en `reports/validation_lab/phase2/`; su API pública solo acepta arrays de entrenamiento. La configuración seleccionada se commitea y sella antes de evaluar el holdout final.

## Inicio rápido

```bash
# Smoke sintético end-to-end (seguro para CI)
python scripts/run_validation_lab.py smoke \
  --config configs/validation_lab.smoke.yaml \
  --out reports/validation_lab/smoke

# Protocolo con corpus real
python scripts/run_validation_lab.py seal \
  --config configs/validation_lab.yaml \
  --out reports/validation_lab/run/preregistration.yaml

python scripts/run_validation_lab.py calibrate \
  --prereg reports/validation_lab/run/preregistration.yaml \
  --out reports/validation_lab/run/calibration_candidate.json

python scripts/run_validation_lab.py validate \
  --prereg reports/validation_lab/run/preregistration.yaml \
  --candidate reports/validation_lab/run/calibration_candidate.json \
  --out reports/validation_lab/run/artifacts
```

Códigos de salida: `0` pass, `1` fallo científico, `2` bloqueado o entrada inválida. El comando `smoke` devuelve cero cuando la ejecución y los artefactos se completan, independientemente del estatus científico de los datos sintéticos.

## Mapa de pruebas

| Prueba | Implementación | Gate |
|---|---|---|
| T1 holdout temporal pre-registrado | `preregistration.py`, `data.py`, `forecasting.py` | G1, G2 |
| T2 baselines y persistencia | `forecasting.py`, `benchmarks.baselines` | G3 |
| T3 métricas de proceso y subgrupos | `metrics.py` | G3 |
| T4 experimentos reales de conducta social | `mechanisms.evaluate_experiment_registry` | T4 |
| T5 micro versus LOD agregado | `mechanisms.lod_equivalence` | T5 |
| T6 ABC-SMC, recuperación sintética, sensibilidad, intervalos, asimilación | `calibration.py`, `mechanisms.py`, `metrics.py` | G4, T6 |
| T7 transferencia y revisión experta | `transfer.py`, YAML de revisión experta | T7 |

## Límites actuales del corpus real

El repositorio tiene 12 casos históricos y 169 observaciones, todas marcadas `empirical_estimated`. Cada caso tiene solo 11-15 observaciones escalares; el corpus sigue en Tier 1 y ningún caso alcanza el umbral de 30 observaciones para calibración.

Los casos declaran cinco familias objetivo. El simulador compacto solo implementa `std(opinion)`; seis casos `polarization_index` son compatibles. Voto, participación, apoyo a protestas y cascadas de consenso se reportan como no soportados en lugar de compararse en silencio.

El registro de experimentos contiene 13 experimentos de contraste curados de seis artículos revisados por pares, con citas completas y evidencia de extracción en [`datasets/validation_lab/provenance.json`](../../datasets/validation_lab/provenance.json). T4 requiere al menos 10 experimentos reales con fuentes y licencias no placeholder, localizadores DOI o HTTP(S), tamaños de efecto finitos y tamaños muestrales positivos; la auditoría de procedencia bloquea T4 si falta evidencia o si no coincide con el registro. T4 evalúa si las direcciones observadas coinciden con las direcciones pre-registradas; no agrega tamaños de efecto heterogéneos ni establece validez de magnitud. El artefacto de revisión experta es una revisión bibliográfica asistida por IA con dos revisiones independientes de IA por fenómeno requerido; no constituye firma de expertos humanos. Mantiene deliberadamente `status: draft` y `human_signoff: false`, por lo que T7 sigue `BLOCKED` hasta que expertos humanos del dominio aprueben clasificaciones, evidencia, limitaciones y clasificaciones esperadas pre-registradas. El acuerdo es la fracción de revisiones que coinciden con la clasificación esperada, promediada solo sobre fenómenos requeridos; debe ser al menos 0.6. El escalar declarado se contrasta con el valor calculado.

Estas son limitaciones científicas, no fallos del pipeline.

## Revisión bibliográfica asistida por IA — no es firma de expertos humanos

`configs/validation_lab/expert_review.yaml` es una **revisión bibliográfica asistida por IA, no una firma de expertos humanos**. Dos revisores de IA independientes evaluaron cada fenómeno requerido contra literatura académica real y el modelo compacto de Validation Lab, registrando clasificaciones, evidencia DOI/HTTP y limitaciones. El paquete queda deliberadamente en `status: draft` con `human_signoff: false`; no se afirma T7 `PASS` ni revisión humana.

Antes de que T7 pueda pasar, el owner debe designar al menos dos expertos humanos del dominio, pedirles revisión independiente de cada fenómeno requerido, adjudicar desacuerdos, confirmar o corregir cada `expected_classification` pre-registrada y registrar una firma nominal. Solo después de esa aprobación el artefacto puede pasar a `status: final` con `human_signoff: true`. La matriz completa de fenómenos, citas y checklist del owner está en [EXPERT_REVIEW_AI_ASSISTED.md](EXPERT_REVIEW_AI_ASSISTED.md).

## Artefactos

Cada ejecución escribe:

- `preregistration.yaml` y `preregistration.yaml.sha256`
- `calibration_candidate.json`
- `report.json`
- `report.md`
- `metrics.csv`
- `manifest.json`

Los reportes de runtime están ignorados por Git y deben publicarse como artefactos de CI o adjuntarse a un reporte de validación.

## Reproducibilidad

Usa el mismo entorno Python, commit, configuración, dataset y semilla. El perfil smoke es determinista. El perfil completo puede reportar `FAIL` o `BLOCKED`; es un resultado científico esperado y no debe ocultarse cambiando umbrales después de verlos.

## CI

`.github/workflows/validation-lab.yml` ejecuta tests unitarios y smoke sintético en pull requests. Las ejecuciones nocturnas y manuales corren el perfil real completo, suben artefactos y comparan contra el reporte exitoso anterior cuando está disponible. El `FAIL` científico queda como observación; los gates `BLOCKED`, artefactos inválidos o errores de comparación hacen fallar CI.
