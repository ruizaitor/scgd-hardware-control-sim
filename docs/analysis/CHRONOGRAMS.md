# Schedule chronograms

`SAMPLE_CHRONOGRAM` alternates three sample and blank pulses. Sample stages last
120 seconds, blank stages last 180 seconds, and the final blank lasts 300 seconds.
Spectra use a 2000 ms integration time and acquisition continues throughout the
final blank. The timed stages total 17 minutes, excluding transitions.

## Sequence

1. Read the newest optimized `General` position from Firestore and move XYZ to that
   absolute position. A missing or unconfirmed position stops the sequence.
2. Capture one dark reference at 2000 ms with scan averaging 10.
3. Select MPV position 2, start L1 at 3.84 mL/min and confirm its start register.
   If L1 cannot be started or confirmed, stop the sequence before ignition.
4. Confirm that the plasma is on. L3 and L4 start as the first timed stage
   begins; acquire spectra at 2000 ms, scan averaging 1, smoothing 0 and
   `xtiming` 3.

For `SAMPLE_CHRONOGRAM`, the MPV is moved to position 2 before the plasma-on confirmation. Routine MPV
movements do not stop pumps or request plasma prompts. The driver still makes
its two bounded movement attempts; an unconfirmed result invokes the emergency
stop for every pump line. The pump controller's start register does not measure
the physical liquid flow.

## Hydraulic stages

L1 remains at 3.84 mL/min and L3 and L4 at 0.16 mL/min throughout the
acquisition. V3 stays open. MPV=2 selects L4 sample and MPV=1 selects L3 blank.
`XY_SCAN` has its own pattern and blank routing; see `SISTEMA_HIDRAULICO.md`.

| Stage | Duration | Route selected by MPV |
| --- | ---: | --- |
| Sample 1 | 120 s | MPV=2 |
| Blank 1 | 180 s | MPV=1 |
| Sample 2 | 120 s | MPV=2 |
| Blank 2 | 180 s | MPV=1 |
| Sample 3 | 120 s | MPV=2 |
| Blank 3 | 300 s | MPV=1 |

There is no initial priming interval. Each stage starts after its hydraulic
commands finish. Spectra crossing a stage boundary are excluded. The number of
spectra varies with acquisition cadence. The local recovery record associates
each saved spectrum with a zero-based stage index. Calculation of pulse means
and errors is not implemented.

## Cloud verification

After the acquisition finishes, the sequence is checked in the background against
BigQuery, including the saved spectrum digest and stage assignments for every
recorded sample and blank frame. Firestore configuration ownership is checked for
the same run. Missing points are retried when safe; uncertain insert outcomes
remain pending instead of being blindly resent. Local spectra are retained.

As for calibration, fewer than five consecutive unavailable frames may be
registered as gaps when their positions and insertion outcomes are known. Five
or more consecutive missing frames, incomplete stage evidence, or ambiguous
cloud data leave verification pending. A verified run is registered in
`analysis_sequences`, with its frame and stage indexes. Pending checks are
retried in the background, including after an application restart. The progress
display identifies verification completed with missing spectra separately from
complete verification.

## Firestore optimal-position contract

Schedule Testing reads the per-device optimal-position document written by the
Cloud portal. It is stored in the configured Firestore collection
(`device_configuration` by default), under document ID
`optimal_positions_<sha256(device_id)>`. The document has
`record_type: "optimal_positions"` and an `optimal_positions` field mapping
position keys (such as `Cu` and `General`) to history lists:

```json
{
  "device_id": "raspi-id",
  "record_type": "optimal_positions",
  "optimal_positions": {
    "Cu": [
      {
        "position": {"x": 1.0, "y": 2.0, "z": 3.0},
        "snr": 18.6,
        "date": "16/11/26 15:58:47.3",
        "sequence_run_id": "raspi-id|XY_SCAN|1794528000000|0123456789abcdef0123456789abcdef"
      }
    ]
  }
}
```

The portal retains the ten newest measurement dates for each element and sorts
each list by the epoch timestamp inside `sequence_run_id`. Schedule Testing
validates that ID belongs to this device and an `XY_SCAN`, then selects the
entry with the greatest embedded timestamp for the requested element. The
formatted `date` string and SNR are returned as metadata; they do not decide
which entry is newest. Schedule Testing reads only this portal document
contract; the retired `optimal_positions/{device_id}` format is not read or
written.

## CALIBRATION_CHRONOGRAM

The calibration chronogram uses the latest saved General position, the same dark settings,
plasma confirmations and uninterrupted Live acquisition. Before asking the
operator to turn on the discharge, Schedule starts L1 at the first stage's
flow. After confirmation, L3 and L4 start and V3 stays open. MPV=2 selects
pattern from L4 and MPV=1 selects blank from L3. Both lines continue pumping.
Each of five concentrations has three 120-second pattern stages, each followed
by a blank stage. The first 14 blanks last 180 seconds and the final blank lasts
300 seconds, for 77 minutes of timed stages. Before the next pattern, changed flow registers are updated in the
order L1, L4, L3 and then the MPV is moved. The concentration profile is:

| Pattern stage | L1 (mL/min) | L4 (mL/min) | Dilution factor L4 / total |
| --- | ---: | ---: | ---: |
| 1 | 3.96 | 0.04 | 0.010 |
| 2 | 3.94 | 0.06 | 0.015 |
| 3 | 3.92 | 0.08 | 0.020 |
| 4 | 3.90 | 0.10 | 0.025 |
| 5 | 3.88 | 0.12 | 0.030 |

L3 runs at the same flow as L4 at each concentration.

## TUNNING

The Schedule Testing sequence starts the 180-second pattern prime at the XY_SCAN
flows, moves to the latest General position, and captures an XY_SCAN dark
reference while the pumps run. Measurement waits for the full prime. It then captures the XY_SCAN pattern measurement, runs the same
blank preparation and 30-second wash, and captures the XY_SCAN blank measurement.
Pattern and blank use 2500 ms integration and averaging 4, with 4 and 10
repetitions respectively.

Settings stores channel roles as Line 1 Blank, Line 2 Blank, Line 3 Sample and
Line 4 Pattern. The editable compositions start as:

- Pattern: Mn 1014 mg/L, Cd 1010 mg/L, Cu 1006 mg/L, Li 26 mg/L, Mg 20 mg/L
  and HNO_3 1 % v/v.
- Blank: HNO_3 1 % v/v.

Only the `Pattern` composition is copied into the calibration Firestore
configuration metadata. The experimental line assignment and the Blank
composition are deliberately not sent. The metadata retains the stage flows;
portal analysis of timed stages has not been validated here.

## Validation boundary

Automated tests can verify the sequence data, frame boundaries, transition
order, metadata and failure paths. They do not prove physical flow, valve
timing, Firestore access, plasma state or spectrometer cadence on the rig.

---

# Identificación de ejecuciones: plan y contrato de acceso

## Plan acordado

1. Añadir únicamente `sequence_run_id` a `device_configuration` en Firestore.
2. Tomar el dispositivo de `resolve_device_identity()`. Schedule toma el nombre
   de la secuencia cargada/guardada; Sample Test usa `live`.
3. Capturar el identificador una vez al iniciar. Reutilizar configuraciones solo
   dentro de esa ejecución. Mantener las cuatro columnas de BigQuery.
4. Verificar aislamiento de sesiones, reintentos, transición dark/live y filtros.
5. Revisión independiente del agente sobre estructura, acceso y resultado.

Estado: implementado; 62 pruebas focalizadas aprobadas y revisión independiente
aprobada. El revisor detectó y se corrigió el reinicio de Schedule mientras el
hilo anterior seguía terminando: ahora el nuevo inicio espera a que ese hilo
finalice. La revisión no incluyó acceso a los servicios desplegados.

## Formato

`URL(device_id)|URL(sequence_name)|epoch_ms_13|uuid_hex`

El inicio es UTC en milisegundos, con 13 dígitos. El UUID distingue arranques en
el mismo milisegundo. Cada componente de texto se codifica mediante
`urllib.parse.quote(value, safe="")`: espacios, barras, `%` y `|` no crean
ambigüedad. El nombre conserva mayúsculas/minúsculas. `Quick dark test` se
representa como `Quick%20dark%20test`; `XY_SCAN` se conserva como tal.

`gelp.cloud.firestore.sequence_run.parse_sequence_run_id()` recupera dispositivo,
nombre e inicio. Esos valores derivados no se escriben como campos adicionales.
El `timestamp` existente del documento sigue siendo su fecha de creación.

## Origen y duración

- Schedule: `Schedule_Testing.name` en config.json, o `sequence_name` en el Excel
  al pulsar Use; guardar una nueva secuencia actualiza el nombre asociado.
  Cambiar solo la selección del desplegable no cambia el nombre de los pasos
  ya cargados. Una secuencia sin nombre debe guardarse antes de empezar.
- Los pasos se copian al comenzar. Cambios posteriores en la lista no cambian
  esa ejecución. Variantes de parámetros pueden conservar el mismo nombre.
- Sample Test: cada inicio genera un `live` nuevo. La fase dark y la posterior
  medida corregida comparten el identificador. Los lotes asíncronos conservan
  su configuration_id aunque otra sesión comience antes de finalizar el envío.
- Una reconexión USB del espectrómetro en una medida programada no inicia una
  ejecución nueva: el worker de reemplazo conserva el contexto de ingesta y el
  `sequence_run_id` de la secuencia activa. Del mismo modo, `Resume Sequence`
  reutiliza el identificador persistido en el archivo local de recuperación.
- Los documentos antiguos sin identificador siguen siendo válidos; no se les
  atribuye una ejecución y no se reutilizan para nuevas ejecuciones etiquetadas.

## Consultas para el portal

### Una ejecución

Consultar `device_configuration` con `sequence_run_id == run_id`. Recuperar los
IDs de esos documentos y consultar BigQuery mediante `configuration_id`,
ordenando capturas por `timestamp` y sus puntos por `wavelength`.
La igualdad usa el índice del campo; no requiere filtrar todo el histórico
del dispositivo. La identidad de cada configuración incluye el run.

### Nombre y fechas en un dispositivo

```python
lower, upper = sequence_run_bounds(device_id, "TUNNING", start_ms, end_ms)
```

Consultar el mismo campo con `sequence_run_id >= lower` y
`sequence_run_id < upper`, ordenado por `sequence_run_id`. El intervalo es
`[start_ms, end_ms)`. Dispositivo y nombre están incluidos en los límites;
no hace falta añadir filtros por otros campos para esta consulta.

Varias configuraciones pueden corresponder a un único run: deduplicar los
identificadores. Un límite sobre documentos no equivale a un límite sobre
ejecuciones completas; paginar documentos y completar cada run seleccionado
mediante la consulta de igualdad.

### Fechas entre distintos nombres

El orden es dispositivo, nombre, inicio. Un único rango temporal sobre el campo
no selecciona correctamente todos los nombres. Consultar por `device_id`,
decodificar IDs y filtrar fechas en el consumidor; o realizar un rango por cada
nombre conocido. Esta es la contrapartida de almacenar un solo campo.
No se ha añadido una colección de resúmenes ni índices compuestos.

### Cálculos

XY_SCAN agrupa por ejecución, XYZ y ruta de líquido. TUNNING reúne ejecuciones
por nombre y fechas. Control ordena capturas y usa el blanco anterior en el
portal. No se guardan elementos ni rangos espectrales; se seleccionan en el
portal dentro del espectro adquirido. El contador configurado `repetitions` no
prueba cuántas capturas llegaron a BigQuery: contarlas a partir de los datos.

BigQuery conserva solo `timestamp`, `wavelength`, `intensity`, `configuration_id`.
La agrupación de puntos en espectros sigue dependiendo de
`(configuration_id, timestamp)`; el nuevo ID no resuelve posibles capturas con
el mismo timestamp en milisegundos. Dark reference sigue siendo local.

## Alcance de la verificación

Pruebas con clientes y sesiones simuladas: parsing y rangos, ejecución distinta
en el mismo milisegundo, reutilización dentro del run, aislamiento de históricos,
propagación Schedule/live y lotes pendientes tras reiniciar. La revisión del
agente es de código. No equivale a ejecutar consultas contra índices desplegados
ni a una medición física; no se han migrado datos ni desplegado cambios del portal.

---

# Reviewing historical analysis executions

The same review workflow supports historical calibration chronograms. To review
them individually, use:

```sh
python3 -m tools.review_xy_scans --device 'DEVICE_ID' --sequence CALIBRATION_CHRONOGRAM
```

If a local calibration recovery snapshot exists, it must record a completed
execution before approval is offered. Counts alone cannot establish the original
stage assignment or the exact content of historical spectra; each execution
still requires explicit operator approval and is stored as `reviewed`.

New `CALIBRATION_CHRONOGRAM` executions use the same automatic point-by-point
BigQuery reconciliation as XY scans. The sequence and all blocks must finish,
the chronogram stage frame counts must add up to its configured repetitions,
and each available capture in its completed attempt must match its locally
recorded point count and digest. When local data is also unavailable, each gap
of at most four consecutive spectra, including gaps at either endpoint, can be
accepted as complete with gaps. The frame positions and reasons are preserved;
the missing spectra are excluded and no smoothing or reconstruction is done yet.
Unknown frame positions, gaps of five or more, and uncertain cloud outcomes
remain pending. New chronogram captures record a one-based frame index; older
records without reliable indices cannot automatically identify gaps.
The verifier checks the block and total captures; it does not independently
verify the assignment of each capture to a chronogram stage or measure pump flow.

New executions and historical executions have different evidence. The equipment
records the identity and local file for each new spectrum. Old executions may
only have configuration metadata, BigQuery rows, and a Schedule recovery file;
these cannot by themselves establish that all expected measurements or all
wavelength points were saved.

Run this command on the equipment with its configured Firestore and BigQuery
credentials, from the repository root:

```sh
python3 -m tools.review_xy_scans --device 'DEVICE_ID'
```

The tool reads all historical XY_SCAN configurations for that device, newest
execution first. For each one it prints the matching recovery snapshot, when
available; configuration positions, valve/pump metadata and expected
repetitions; and every proposed acquisition's configuration ID, timestamp,
point count, unique wavelength count and range. Errors in either cloud query
stop the tool. The recovery directory defaults to `.schedule_runs` and can be
changed with `--recovery-dir PATH`. To inspect one execution add `--run
'SEQUENCE_RUN_ID'`.

The operator must independently check whether the execution and the listed
spectra are complete. Counts and a `completed` snapshot are **not** proof. If
that cannot be established, press Enter to skip. To include a reviewed run,
type the exact `APPROVE` command displayed for that run. A separate approval
is required for each execution; no approval is implicit and an existing
registry entry is never overwritten. The written entry is marked `reviewed`,
not automatically verified, and includes the exact acquisition identities
approved. The command prints evidence to the terminal and does not start pumps,
move axes, or alter spectra. This operation writes to the configured Firestore
project only after the explicit approval.
