# Revisión experta asistida por IA — no es firma de expertos humanos

## Estado y alcance

`configs/validation_lab/expert_review.yaml` es un paquete de **AI-assisted literature review; no human expert sign-off**. Contiene dos revisiones independientes (`ai-reviewer-a` y `ai-reviewer-b`) para cada uno de los seis fenómenos requeridos, con clasificación, evidencia académica DOI/HTTP y limitaciones. El artefacto permanece en `status: draft`, `adjudication_complete: false` y `human_signoff: false`; **T7 no se marca `PASS`** y no se afirma revisión humana.

La auditoría de capacidad se limita al modelo compacto que usa Validation Lab en `massive/core/physics_calibration.py:simulate_opinion_dynamics`: una opinión escalar por agente, media de vecinos con confianza acotada sobre grafo completo, paisaje de doble pozo simétrico, ruido gaussiano y acoplamiento social escalar. No incluye estado privado/público, instituciones o medios, topología dirigida/ponderada, interés económico, identidad ni voto/abstención. Otros módulos de MASSIVE quedan fuera de este alcance.

## Método de revisión

- Dos revisores de IA trabajaron por separado, sin coordinación, y produjeron expedientes independientes en `reviews/independent_reviewer_a.json` y `reviews/independent_reviewer_b.json`.
- Cada revisor seleccionó literatura académica real y registró título, autoría, año, localizador DOI/HTTP, afirmación soportada y limitaciones de la fuente.
- Se reunieron 35 entradas de evidencia con 31 DOI únicos. Todos los DOI resolvieron registros en Crossref; algunos años de citación corresponden a publicación impresa y difieren del metadata en línea de Crossref.
- La revisión es narrativa y dirigida, no sistemática; no incluye cribado exhaustivo ni evaluación formal de riesgo de sesgo.
- `expected_classification` se propone solo cuando ambos revisores independientes coinciden con confianza `high`. En esta versión los seis coinciden en `requires_new_module`, pero la propuesta sigue pendiente de aprobación experta humana.

## Matriz de fenómenos

| Fenómeno | Revisor A | Revisor B | `expected_classification` propuesta | Evidencia ancla | Limitación principal | Módulo propuesto |
|---|---|---|---|---|---|---|
| `spiral_of_silence` | `requires_new_module` | `requires_new_module` | `requires_new_module` | Teoría de la espiral del silencio y meta-análisis de expresión política.[1][2][15] | Se mide principalmente disposición a hablar, no divergencia privado/público. | `private_public_opinion_expression` |
| `institutional_distrust` | `requires_new_module` | `requires_new_module` | `requires_new_module` | Desconfianza mediática y credibilidad de fuentes.[16][17][18] | Confianza institucional, confianza mediática y credibilidad son constructos relacionados pero distintos. | `institutional_source_trust` |
| `influencer_vs_peer` | `requires_new_module` | `requires_new_module` | `requires_new_module` | Influencia en Twitter y cascadas de difusión.[5][19][20] | Grado/alcance no equivale a persuasión; mucha evidencia mide difusión o adopción. | `directed_weighted_influence_network` |
| `economic_interest` | `requires_new_module` | `requires_new_module` | `requires_new_module` | Autointerés económico y preferencias redistributivas.[41][23][33] | La literatura discrepa sobre magnitud y generalidad; la comparación directa con amigos es escasa. | `economic_interest_state` |
| `identity_anchor` | `requires_new_module` | `requires_new_module` | `requires_new_module` | Razonamiento motivado y cognición protectora de identidad.[8][9][36] | Persistencia actitudinal no es señal tribal; la resistencia al evidencias es condicional. | `identity_motivated_reasoning` |
| `strategic_voting` | `requires_new_module` | `requires_new_module` | `requires_new_module` | Abstención estratégica y efectos de encuestas.[38][39][40] | Voto estratégico y abstención son conductas distintas; los efectos de encuestas son mixtos. | `electoral_strategic_choice` |

## Evidencia y limitaciones por fenómeno

### Espiral del silencio

La teoría fundacional vincula miedo al aislamiento, percepción del clima de opinión y supresión de expresiones minoritarias.[1] El meta-análisis de Glynn, Hayes y Shanahan encontró una relación positiva pequeña pero significativa entre apoyo percibido y disposición a hablar.[2] Una revisión posterior de 66 estudios reprodujo una asociación media modesta y mayor en discusiones con familiares, amigos o vecinos sobre temas obtrusivos.[15] La limitación central es que estas medidas no observan directamente una opinión privada oculta frente a una expresión pública conformista.

### Desconfianza institucional

La desconfianza mediática puede llevar a descartar noticias de campaña y apoyarse más en predisposiciones partidistas.[16]
El trabajo cualitativo de Ternullo muestra que la desconfianza generalizada puede dificultar formar opiniones con seguridad durante la pandemia.[17]
Los experimentos de Druckman muestran que la credibilidad percibida de la fuente modera efectos de framing.[18]
La evidencia adicional incluye un meta-análisis de confianza política,[29] un experimento sobre credibilidad de información gubernamental[30] y una revisión de persuasión por credibilidad de fuente.[31]
No existe una función universal que convierta desconfianza en un peso de influencia institucional dentro de un modelo dinámico.

### Influencer frente a peer

Cha y colaboradores muestran que un grado alto en Twitter no garantiza influencia medida por retweets o menciones.[5]
Bakshy y colaboradores encuentran que los grandes cascos suelen venir de usuarios previamente influyentes, pero que predecir qué usuario generará un cascada grande es poco fiable.[19]
Watts y Dodds muestran mediante simulación que una masa crítica de agentes fácilmente influenciables puede importar más que unos pocos influyentes excepcionales.[20]
Kitsak y colaboradores muestran que los difusores eficientes no tienen por qué ser los nodos de mayor grado o centralidad.[21]
La evidencia de contagio aleatorizado en Facebook respalda influencia entre pares, pero sobre adopción de productos, no opinión política.[32]
Por tanto, añadir solo un parámetro de grado sería insuficiente: hace falta topología y pesos de influencia diferenciados.

### Interés económico

Sears y Funk revisan evidencia de que el autointerés económico estrecho suele tener efectos pequeños o inconsistentes, salvo cuando los intereses materiales son grandes e inmediatos.[41]
Weeden y Kurzban argumentan que intereses económicos, sociales y grupales más amplios pueden ser determinantes importantes.[23]
Melcher encuentra relación sistemática entre inseguridad económica percibida y actitudes redistributivas, de clase y raciales.[24]
Desde teoría económica, Meltzer y Richard derivan redistribución a partir de la posición en la distribución de ingreso.[33]
Guillaud encuentra que posición laboral e ingreso familiar pesan en preferencias redistributivas en 33 países.[34]
Kinder y Kiewiet muestran que juicios sociotrópicos pueden importar más que agravios económicos personales.[35]
La literatura no sostiene una regla universal “interés económico por encima de amigos”.

### Ancla de identidad

Taber y Lodge documentan sesgo de confirmación y desconfirmación que puede polarizar actitudes tras leer argumentos equilibrados.[8]
Kahan y colaboradores encuentran que la polarización cultural sobre riesgo climático es mayor entre quienes tienen más alfabetización científica y numérica.[9]
Akerlof y Kranton formalizan identidad como utilidad y costo de violar comportamientos prescritos por categorías sociales.[36]
Van Bavel y Pereira sintetizan evidencia de que la afiliación partidista puede sesgar razonamiento, memoria y percepción.[37]
Kim muestra que la resistencia al evidencia es condicional al contexto afectivo hostil, no inevitable.[25]
Un atractor de doble pozo puede imitar persistencia, pero no señal tribal ni procesamiento asimétrico de evidencia.

### Voto estratégico

Battaglini, Morton y Palfrey encuentran abstención significativamente mayor entre votantes desinformados en elecciones de laboratorio.[38]
Rich muestra que informar el margen de error de encuestas puede aumentar voto estratégico en una muestra pequeña.[39]
Ansolabehere e Iyengar encuentran que información de encuestas cambia creencias y preferencias, pero no la decisión de votar en sus experimentos.[40]
La evidencia adicional incluye sensibilidad a encuestas diarias en Alemania,[26] reacciones estratégicas de abstainentes en España,[27] y efectos de encuestas y fuentes partidistas en Asia Oriental.[28]
El modelo compacto carece de opciones de voto/abstención, viabilidad, pronósticos publicados y regla de actualización estratégica.

## Pruebas de integridad añadidas

El gate de revisión experta ahora:

- exige `human_signoff is True` para poder pasar; `false`, cadenas o valores no booleanos no cuentan como aprobación;
- rechaza IDs duplicados en el roster, fenómenos duplicados y votos duplicados `(phenomenon_id, reviewer_id)`;
- exige al menos dos revisores distintos del roster por fenómeno, con clasificación y evidencia válidas;
- calcula el acuerdo solo sobre fenómenos requeridos y contrasta el escalar declarado;
- impide que fenómenos extra unánimes diluyan un fenómeno requerido disputado;
- el paquete de validación (gate y pruebas de integridad) valida que el artefacto repositorio tenga seis fenómenos, dos revisiones independientes por fenómeno, evidencia DOI/HTTP y limitaciones;
- las pruebas de integridad solo permiten `expected_classification` cuando ambas revisiones coinciden con confianza alta; el gate calcula el acuerdo, pero no valida `confidence`;

## Qué queda para el owner

1. Designar al menos dos expertos humanos del dominio con perfiles adecuados para opinión pública, redes, economía política, identidad y comportamiento electoral.
2. Pedir revisión humana independiente de cada fenómeno, incluyendo fuentes, clasificaciones y limitaciones; no limitarse a aprobar el consenso de IA.
3. Adjudicar cualquier desacuerdo y confirmar o corregir cada `expected_classification` propuesta.
4. Registrar firma nominal, rol y fecha en `signoff`; cambiar `human_signoff` a `true` solo después de aprobación real.
5. Cambiar `status` a `final` y `adjudication_complete` a `true` solo cuando el expediente humano esté completo.
6. Ejecutar la validación completa: T7 también requiere que el componente de transferencia pase; la firma experta por sí sola no convierte T7 en `PASS`.

Mientras estos pasos no ocurran, la revisión experta permanece bloqueada y T7 no puede pasar; el estado global puede ser `BLOCKED` o `FAIL` según la evidencia de transferencia.

## Sources

[1] https://doi.org/10.1111/j.1460-2466.1974.tb00367.x
[2] https://doi.org/10.1086/297808
[5] https://doi.org/10.1609/icwsm.v4i1.14033
[8] https://doi.org/10.1111/j.1540-5907.2006.00214.x
[9] https://doi.org/10.1038/nclimate1547
[15] https://doi.org/10.1177/0093650217745429
[16] https://doi.org/10.1007/s11109-010-9123-z
[17] https://doi.org/10.1017/S000305542200003X
[18] https://doi.org/10.1111/0022-3816.00100
[19] https://doi.org/10.1145/1935826.1935845
[20] https://doi.org/10.1086/518527
[21] https://doi.org/10.1038/nphys1746
[23] https://doi.org/10.1111/pops.12392
[24] https://doi.org/10.1007/s11109-021-09694-x
[25] https://doi.org/10.1017/S0007123424000899
[26] https://doi.org/10.1016/j.electstud.2026.103142
[27] https://doi.org/10.1177/1354068813499869
[28] https://doi.org/10.1177/0021909618763950
[29] https://doi.org/10.1007/s11109-024-09916-y
[30] https://doi.org/10.1177/0275074015580390
[31] https://doi.org/10.1111/j.1559-1816.2004.tb02547.x
[32] https://doi.org/10.1287/mnsc.1110.1421
[33] https://doi.org/10.1086/261013
[34] https://doi.org/10.1007/s10888-011-9205-0
[35] https://doi.org/10.1017/S0007123400002544
[36] https://doi.org/10.1162/003355300554881
[37] https://doi.org/10.1016/j.tics.2018.01.004
[38] https://doi.org/10.1257/aer.98.2.194
[39] https://doi.org/10.1017/S104909651400208X
[40] https://doi.org/10.1080/10584609.1994.9963048
[41] https://doi.org/10.1016/0090-5720%2890%2990030-B
