# Diagnóstico de la validación real de MASSIVE

## Línea base reproducida

- Commit base: `0dcc65179c5ace1d8f046cb98e11d14377af29e1` (`main`).
- Comando: `make validate-lab-full`.
- Pre-registro: `4c557ccc2b2380470bb5093f0d365cd8e99efec9af8d85667654e466f3d4ece2`.
- Veredicto: **FAIL** científico; `G1` y `G2` pasaron, `G0` y `T4` quedaron `BLOCKED`, y `G3`, `G4`, `T5`, `T6` y `T7` fallaron.

| Métrica real | Línea base |
|---|---:|
| Casos compatibles | 6 |
| MAE del modelo | 0.0996195 |
| MAE de persistencia | 0.0583333 |
| Ratio MAE / persistencia | 1.70776 |
| p-value pareado | 0.25 |
| Wasserstein de trayectoria | 0.0963834 |
| KL simétrica gaussiana | 437.507 |
| DTW-RMSE | 0.102202 |
| Error de dirección | 0.75 |
| Cobertura 90 % | 0.388889 |
| Ancho medio del intervalo | 0.156840 |
| ECE | 0.511111 |
| MAE medio transferencia | 0.110104 |
| Plazos de transferencia que baten persistencia | 2/6 |

## Causas raíz de pipeline corregidas

1. **Contrato de inicialización distinto entre calibración y pronóstico.** La calibración construía un único estado latente por caso con una semilla derivada; el pronóstico construía uno distinto por miembro del ensemble. Ahora calibración, pronóstico, recuperación sintética y sensibilidad comparten `case_initial_opinions` y `case_simulation_seed`. El ensemble conserva ruido de proceso independiente por miembro, pero todos comparten el mismo estado de día 0.
2. **Configuración de mecanismos ignorada.** `_section` buscaba las opciones solo en la raíz y omitía el bloque `mechanisms` del YAML real. En la línea base `T5` se ejecutó con los valores smoke por defecto (80 agentes, 3 semillas, 8 pasos) en vez del protocolo real (200 agentes, 10 semillas, 20 pasos). Ahora se lee el bloque anidado y se verifica con una regresión.
3. **T5 validaba física no calibrada.** `lod_equivalence` no recibía el candidato y usaba σ/ε/λ por defecto. Ahora recibe los parámetros del candidato y registra `physics_source: candidate`, de modo que la fidelidad micro/LOD corresponde al modelo calibrado.
4. **Resumen de priors con unidades incorrectas.** `scipy.stats.truncnorm.stats()[1]` devuelbe varianza; se publicaba como `truncated_std`. Ahora se toma la raíz cuadrada y se compara con el valor teórico en un test.

## Qué no se cambió

- No se modificó ningún threshold.
- No se usó el holdout para seleccionar modelo, priors, semillas o configuración.
- No se modificaron los datos reales ni los splits.
- No se convirtieron `FAIL` o `BLOCKED` en `PASS` artificialmente.
- Las correcciones se justifican por contratos de inicialización, configuración y teoría estadística; el protocolo corregido se sella de nuevo sobre un commit limpio antes de evaluar.

## Limitaciones científicas que permanecen

- El corpus sigue en Tier 1: 169 observaciones reconstruidas, 11–15 por caso, sin identificabilidad caso a caso.
- El modelo compacto no demuestra superioridad sobre persistencia ni calibración de intervalos adecuada en la línea base.
- La compresión LOD colapsa heterogeneidad intra-clúster; puede fallar aunque el control `M=N` sea exacto.
- La prueba de asimilación es sintética y exige que la corrupción empeore la divergencia final; es una sonda de estrés, no evidencia empírica.
- Faltan experimentos reales y revisión experta final; `T4` y la parte experta de `T7` deben seguir `BLOCKED`.

El reporte final con métricas después de las correcciones se publica junto a la PR; este documento no anticipa ese resultado.
