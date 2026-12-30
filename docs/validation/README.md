# Validation — PVU-BS / Validación

> **EN:** This folder contains the MASSIVE Protocol of Validated Use (PVU-BS) in both languages, plus pre-registration and report templates.  
> **ES:** Esta carpeta contiene el Protocolo de Uso Validado de MASSIVE (PVU-BS) en ambos idiomas, junto con plantillas de pre-registro y reporte.

---

## Documents / Documentos

| Document / Documento | English | Español |
|----------------------|---------|---------|
| PVU Protocol | [PVU_MASSIVE_EN.md](PVU_MASSIVE_EN.md) | [PVU_MASSIVE_ES.md](PVU_MASSIVE_ES.md) |
| Pre-registration template | [preregistration_template_EN.md](preregistration_template_EN.md) | [preregistration_template_ES.md](preregistration_template_ES.md) |
| Validation report template | [validation_report_template_EN.md](validation_report_template_EN.md) | [validation_report_template_ES.md](validation_report_template_ES.md) |
| Data sourcing plan | [DATA_SOURCES.md](DATA_SOURCES.md) | |
| Agent team prompt | [PROMPT_CALIBRACION_EQUIPO_AGENTES.md](PROMPT_CALIBRACION_EQUIPO_AGENTES.md) ||
| Validation Lab | [VALIDATION_LAB.md](VALIDATION_LAB.md) | [VALIDATION_LAB_ES.md](VALIDATION_LAB_ES.md) |
| Experiment registry and provenance | [datasets/validation_lab/README.md](https://github.com/Adlgr87/MASSIVE/blob/main/datasets/validation_lab/README.md) | |
| Real-validation diagnosis | [REAL_VALIDATION_DIAGNOSIS.md](REAL_VALIDATION_DIAGNOSIS.md) | [REAL_VALIDATION_DIAGNOSIS.md](REAL_VALIDATION_DIAGNOSIS.md) |

---

## Quick Start / Inicio Rápido

```bash
# 0. Synthetic end-to-end smoke (no scientific claims):
python scripts/run_validation_lab.py smoke \
  --config configs/validation_lab.smoke.yaml \
  --out reports/validation_lab/smoke

# 1. Validate dataset (all 12 cases must pass):
python scripts/validate_dataset.py

# 2. Run baselines on all 12 cases (G0-quarter):
python scripts/run_baselines.py

# 3. Seal, calibrate, and independently validate the real corpus:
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

# 4. Validate CfC walk-forward (arena rule check):
python scripts/validate_cfc_walkforward.py

# 5. Full test suite:
pytest tests/ -q
```

Results are saved to `reports/`:
- `baselines_12cases.json` — per-case baseline metrics
- `backtest_results.json` — per-case backtest gate results
- `cfc_validation.json` — CfC disqualification evidence
- `audit_baseline.json` — baseline audit report

---

## Sample vs Real Validation / Casos de Muestra vs Validación Real

> ⚠️ **EN:** The `datasets/pvu_cases/sample_case_*` folders contain **synthetic** test data.  
> They are provided only to verify the pipeline works. No scientific claims may be drawn from them.  
> Real PVU validation requires **N ≥ 10 independent real-world cases** (see PVU § 2.1).  
> The 12 historical cases in `datasets/real_cases/` provide 169 reconstructed observations, but their independence and measurement provenance still require review; they do not by themselves establish full PVU real-validation assurance.

> ⚠️ **ES:** Las carpetas `datasets/pvu_cases/sample_case_*` contienen datos de **prueba sintéticos**.  
> Existen solo para verificar que el pipeline funciona. No se pueden derivar afirmaciones científicas de ellas.  
> La validación PVU real requiere **N ≥ 10 casos del mundo real independientes** (ver PVU § 2.1).  
> Los 12 casos históricos de `datasets/real_cases/` aportan 169 observaciones reconstruidas, pero su independencia y procedencia aún requieren revisión; por sí solos no establecen garantía completa de validación PVU real.

## Real experiment registry / Registro de experimentos reales

> **EN:** `datasets/validation_lab/experiments.csv` contains 13 curated contrast-level experiments from six peer-reviewed papers. `datasets/validation_lab/provenance.json` records full citations, license evidence, source tables/passages, sample-size notes, and extraction decisions. The T4 gate is directional only and does not pool heterogeneous effect sizes.
>
> **ES:** `datasets/validation_lab/experiments.csv` contiene 13 experimentos de contraste curados de seis artículos revisados por pares. `datasets/validation_lab/provenance.json` registra citas completas, evidencia de licencia, tablas/pasajes fuente, notas de tamaño muestral y decisiones de extracción. El gate T4 es solo direccional y no agrega tamaños de efecto heterogéneos.
