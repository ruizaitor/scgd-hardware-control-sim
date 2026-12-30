# Reanudar Schedule Testing

Related: [Cloud calibration recovery protocol](RECOVERY.md).

`Start Sequence` crea una ejecución nueva. `Resume Sequence` muestra las
ejecuciones interrumpidas con fecha, nombre, paso y estado. También incluye
XY_SCAN completados cuando se confirma que deben repetirse medidas, y
calibraciones pendientes de análisis. Una ejecución completada desaparece salvo
que necesite esa recuperación de espectros; una calibración sin patrones
pendientes también desaparece. La lista se actualiza al abrirla y no borra datos.
Los registros dañados o incompatibles no se muestran; al seleccionar uno se
vuelven a verificar sus referencias dark. La ejecución conserva su
`sequence_run_id`, sus bloques y sus darks.
Los archivos incluyen fecha UTC, nombre de secuencia y UUID. El progreso se
escribe de forma atómica antes/después de cada bloque y tras guardar cada CSV.
Estos archivos locales están excluidos de Git; no contienen credenciales.
La verificación en la nube de una ejecución anterior puede continuar mientras
empieza otra secuencia. La misma recuperación se protege frente a cambios
concurrentes: reanudarla espera a su propia verificación y no se reconcilia
mientras esa ejecución está activa o termina su cierre.

Antes de iniciar o reanudar, Schedule reserva el espectrómetro. Si Sample Test
tiene Live activo, solicita su parada y espera hasta 15 segundos a confirmar que
el proceso haya terminado. Si no se confirma, envía una orden de respaldo al
proceso de Live identificado por la propia aplicación y espera otros 15 segundos.
Durante la espera la interfaz sigue respondiendo y Stop cancela el inicio.
Si el cierre no se confirma tras los dos intentos, la secuencia no comienza y
la reserva permanece activa para impedir otro arranque hasta que se pueda
confirmar el cierre. Una medición Manual en curso también bloquea el inicio.
Si otro programa ocupa USB, el error se registra y no se cierra ese programa.

Al abrir una recuperación se propone el bloque interrumpido, o el bloque de
bombeo inmediatamente anterior si tiene la misma posición registrada. Se puede
elegir otro bloque anterior con XYZ registrado. La ventana muestra el destino,
el ID y el número de espectros registrados en los bloques que se repetirán.
Se ejecuta la copia guardada, no las posibles ediciones de la lista actual.

La descarga se confirma apagada antes de parar las bombas y recuperar XYZ.
El backend comprueba la referencia; hace homing si la referencia local se perdió
o la Duet no informa todos los ejes referenciados. Después del movimiento espera
idle y verifica `move.axes[].homed` y `userPosition`, con umbral de error de 0,01 mm autorizado por el usuario (no se encontró una resolución mecánica explícita en Informe_Duet.pdf).
La recuperación divide X en tramos absolutos de hasta 1 mm y comprueba X dentro
de la tolerancia tras cada tramo; después posiciona Y/Z y verifica los tres ejes.
Los movimientos verifican la posición informada por Duet y, si el error por eje supera 0,01 mm, ejecutan una corrección relativa igual a objetivo menos posición confirmada. Se permiten como máximo cinco correcciones, con nueva lectura, límites y cancelación. Si no convergen, no se continúa y se invalida la referencia local.
En la segunda corrección de X se apunta 0,01 mm más allá del objetivo original
en la dirección del error, siempre que el objetivo desplazado esté dentro de
los límites de X. La lectura se sigue evaluando frente al objetivo original;
las demás correcciones utilizan el objetivo original. Este desplazamiento no
modifica los pasos/mm ni garantiza mayor precisión mecánica.
Si la tolerancia se excede tras corregir, el error registra
las lecturas que la Duet ofrezca (`machinePosition`, `stepPos`, `stepsPerMm` y
`phaseStep`) para facilitar el diagnóstico.
No admite reanudar mediante el modo simulado. Un fallo de parada de bombas,
homing, lectura o coincidencia XYZ impide iniciar los bloques restantes.
Stop cancela las esperas mediante el mecanismo existente y no espera al hilo
de recuperación desde Tk. La comprobación es del estado de la controladora:
no detecta por sí sola pérdidas mecánicas de pasos.

En una calibración parcial, el tiempo estimado del indicador corresponde a las
etapas restantes identificadas por el análisis. No incluye el lavado de
recuperación, el movimiento XYZ, la nueva referencia dark ni los tiempos de
confirmación del operador. Si se pulsa Stop durante esa preparación, se utiliza
el cierre solicitado por Stop y se registra la interrupción de la preparación.
El lavado previo dura 120 segundos; se solapa con la recuperación de XYZ y la
captura dark y no modifica las duraciones de los blancos del cronograma.

Referencia de campos Duet:
https://github.com/Duet3D/RepRapFirmware/wiki/Object-Model-Documentation
`userPosition` representa un destino encolado mientras hay movimiento; por eso
se lee después de completar el movimiento y confirmar idle.

Los darks se copian al directorio propio de la ejecución y se verifican por
SHA-256. El worker lee esa copia, aunque otra secuencia cambie
`data/dark_references/`.
La coincidencia sigue siendo rango, integración, smooth y xTiming; no se añade
un requisito de averages. Una copia dañada o ausente bloquea la recuperación;
el worker no degrada silenciosamente a intensidad sin corregir cuando recibe
un directorio de dark de ejecución.

El esquema de medidas de BigQuery no cambia: el mismo ID agrupa varias
configuraciones; cada configuración conserva sus parámetros reales. Repetir un
bloque añade espectros y no borra ni deduplica los anteriores. El contador local
es información de recuperación, no prueba de que los datos llegaron a BigQuery.
Un corte entre guardar un CSV y actualizar el registro puede dejar el contador
retrasado. No se reconstruyen automáticamente movimientos que no tengan una
posición registrada. Si el último bloque terminó
pero el programa se cerró durante el apagado, no se repiten medidas al reanudar.

### Registro y recuperación de XY_SCAN

Para nuevas ejecuciones XY_SCAN y TUNNING, cada espectro se guarda localmente
con su identidad, configuración y huella antes de encolarlo para su subida
serial a BigQuery en segundo plano. La adquisición puede continuar mientras se
sube el bloque anterior. Al finalizar, se detienen primero los periféricos y
se espera a que termine la cola antes de cerrar la sesión y verificar la nube.
En XY_SCAN, al completar el último bloque se inicia una verificación de solo
lectura en segundo plano antes de solicitar apagar la descarga; espera a los
envíos ya encolados sin retrasar el diálogo. Si concluye y las capturas no han
cambiado, la reconciliación final reutiliza esa comprobación. La publicación
requiere que la secuencia y el apagado terminen correctamente. Si la comprobación
anticipada falla o todavía no ha terminado, la verificación final se repite.
Si una subida falla, los CSV y la instantánea se conservan; no se muestra el
aviso de éxito y queda pendiente la reconciliación. Cada lote conserva un
diario local de intentos en `.schedule_runs/<instantanea>.uploads/`; los
resultados inciertos no se reenvían a ciegas tras un fallo o reinicio.

La instantánea conserva la identidad, ruta y
huella de cada espectro local. Un worker verifica todos sus puntos en BigQuery
al terminar y reintenta en segundo plano al iniciar la aplicación y mientras
existan verificaciones pendientes. En XY_SCAN, el registro `analysis_sequences`
solo se publica cuando todos los puntos coinciden; TUNNING se verifica sin
publicar una entrada de análisis. Las filas rechazadas
de forma explícita pueden resubirse desde el CSV original. Una inserción de
resultado incierto queda pendiente de comprobación: no se reenvía a ciegas,
ya que eso podría duplicar puntos. Los errores de nube no se presentan como
archivos locales ausentes.

En la subida final de calibración, la barra cuenta cada espectro completo cuyos
puntos hayan recibido respuesta de aceptación; una respuesta incierta no se
cuenta como aceptada. La comprobación posterior consulta hasta 32 espectros y
65.536 puntos esperados por lote (un espectro mayor se consulta por separado),
y sigue comparando la huella completa de cada espectro antes de registrarlo.
El progreso de subida no equivale a la verificación independiente en BigQuery.

Si faltan datos en BigQuery y el CSV correspondiente no está disponible o ha
cambiado, `Resume Sequence` propone continuar después de la última medida
verificada anterior; si no existe, propone el primer bloque. Se ejecutan las
órdenes necesarias de posición y periféricos, pero se omiten las medidas
posteriores ya verificadas. Antes de continuar se reconstruyen las órdenes
explícitas de los periféricos, se confirma XYZ y se espera el tiempo del último
bloque de bomba que estableció esa ruta. Las válvulas que nunca aparecen en la
secuencia no se alteran. Si faltan estados, posición, referencia oscura o
evidencia necesaria, la recuperación se bloquea con un mensaje. La consulta
de nube se realiza fuera del hilo de la interfaz y Stop sigue disponible.

Al reanudar se oculta la ejecución del análisis hasta una nueva verificación;
las posiciones óptimas anteriores de esa ejecución se conservan marcadas como
obsoletas y no se usan en calibración. Las ejecuciones históricas sin evidencia
suficiente necesitan la [revisión individual](../analysis/CHRONOGRAMS.md).

Durante una medida programada, Schedule reintenta la conexión USB del espectrómetro
durante un máximo de 45 segundos con los periféricos activos. El primer intento
empieza tras cerrar el worker anterior y la pausa entre intentos es de 250 ms.
El nuevo worker prueba primero el último índice conocido y verifica la banda
antes de medir. Si vuelve la conexión, Schedule completa los espectros pendientes
con el mismo `sequence_run_id` y la misma configuración de ingesta. Stop sigue
disponible durante el reintento. Si vence el plazo, se solicita apagar la descarga
antes de parar los periféricos. En un cronograma temporizado, una desconexión
requiere reiniciar el bloque para preservar sus ventanas de adquisición.

## Recuperación del XY_SCAN del 28/10/2026

`python tools/prepare_xy_scan_recovery.py` prepara el archivo local sin acceder a
hardware ni a la nube. Comprueba el log, la secuencia de 74 bloques y el CSV del
dark original. No sobrescribe una recuperación ya existente.

En la recuperación original se seleccionó la ejecución XY_SCAN iniciada el
28/10/2026 a las 11:14:22 UTC y se aceptó el paso propuesto **39**. El destino
es **X=6,5; Y=10,5; Z=0 mm**. Se repite Pump sample y después se ejecutan los
pasos 40–74, sin repetir blancos ni dark. La copia preparada incorpora los
canales **2,3** con flujos **2,2 mL/min** y abre las válvulas individuales **2 y
3**, según las correcciones posteriores al fallo. El dark se reconstruye del
CSV original de las 12:15, no del último dark global.

La preparación no inicia medidas. Se requiere pulsar Resume y confirmar la
descarga apagada y el recorrido libre antes de mover los ejes.

## Interrupted calibration

An interrupted `CALIBRATION_CHRONOGRAM` is verified against BigQuery before a
request is created in Firestore for that execution and attempt. A private portal
worker identifies Mn pulses followed by the onset of blank and records the next
pattern stage in BigQuery. Firestore notifies the interface when the result is
available. `Resume Sequence` validates the execution identity and shows the
stage before continuing. Preparation runs a blank wash with discharge off while
restoring XYZ and capturing a new dark.

Each attempt retains its spectra and has a separate cloud request and result.
The local snapshot stores the latest decision and retains earlier captures.
An `undetermined` result requires review. This workflow requires the worker and
trigger to be deployed. Local tests with simulated cloud services do not validate
live cloud integration or physical hardware.

The application log reports partial spectrum verification, request publication,
and receipt and validation of the BigQuery result. Cloud processing and
notification failures are reported in the worker log and retried as configured.
The worker also attempts to publish a processing-failure signal to Firestore.
The interface validates the request identity and logs it once; a later successful
result still requires BigQuery validation. If Firestore is unavailable, the
signal itself may fail and the local timeout remains the fallback.
The application makes at most three automatic checks per interrupted attempt,
using its 30-second initial retry delay and backoff (normally at approximately
0, 30 and 90 seconds). It logs when checks stop without a validated result.
A late Firestore notification can trigger another result check; restarting the
application also checks once. If automatic checks have stopped, selecting the
snapshot in `Resume Sequence` offers one manual check of the same attempt and
another attempt to establish its Firestore listener. If verification did not
finish previously, this can publish the original request for the first time.
This does not reset the three-check automatic limit or start hardware. If the
check fails, the operator can try again later. A missing result does not establish
whether the worker failed, and resuming remains blocked until the result is
validated.

---

# Interrupted calibration recovery

Related: [Device-side schedule recovery](RECOVERY.md).

The interface verifies the acquired spectra against BigQuery and creates one Firestore document in `devices/{device_id}/recovery_requests/{request_id}` (Firestore v2; previously root `calibration_recovery_requests`) per device run, block and attempt. The interface derives a new request ID for protocol version 2 so that a legacy restart decision cannot be reused. An immutable acquisition list identifies the verified timestamps and configurations. Partial runs stay outside the completed calibration registry.

A Firestore document-created Eventarc trigger (`calibration-recovery-v2`, targeting `devices/{device_id}/recovery_requests/{request_id}`) invokes a private Cloud Run worker. It loads the verified spectra in the Mn 403.08 nm window directly from the nested BigQuery v2 `measurements` table, including neighboring wavelength samples for boundary interpolation, and integrates with a linear baseline. The worker uses a five-frame median filter. The first 15 measured frames estimate baseline and noise using the median and scaled median absolute deviation. Protocol version 2 counts the measured patterns sequentially from the first observed rise in this attempt. Each rise requires three filtered frames above baseline plus six noise widths. Three subsequent frames within three noise widths of baseline confirm the onset of blank and close that pattern, even when the blank stage is interrupted. These are software detection settings. The classifier checks the observed stage progression and returns an undetermined result when evidence cannot support an assignment.

The worker writes `identified` and the zero-based index of the next original pattern stage, skipping the observed blank, or `undetermined` and NULL when evidence is insufficient, or `no_remaining_pattern` and NULL when the final pattern has been confirmed, to `calibration_recovery_results` in the measurements dataset. Only after the BigQuery job succeeds does it mark the request document `result_ready=true`. Event redelivery looks up the deterministic BigQuery job ID in the result table's region; a terminally failed job advances to a new generation. The interface watches that document and also reads it on restart. It queries BigQuery using the request, attempt, run and device IDs and validates the stage against its local acquisition record. The notification never starts the pumps.

Provision the worker separately from the interactive portal with `tools/configure_calibration_recovery.sh` using an image containing this revision. Set PROJECT, REGION, IMAGE, SERVICE_ACCOUNT and FIRESTORE_LOCATION. The trigger identity needs permission to receive Eventarc events and invoke the worker. The worker needs access to the Firestore request and configuration records, BigQuery query jobs, the measurements table and the result table. The interface identity needs Firestore access and BigQuery result reads. Check service and trigger locations against the actual Firestore database and use an authenticated worker. The configuration script is an explicit deployment action.

Cloud Run logs record request processing, BigQuery confirmation, Firestore notification and errors. The interface logs receipt and validation of the result. A successful notification only confirms the service steps completed, not hydraulic operation. Isolation and scaling across multiple devices will be reviewed in future work.


If processing or result notification fails, the worker logs the exception and
tries to set `worker_error=processing_failed` on the same request. The device
can log this generic signal after checking the request identity; no exception
text is sent. The worker still returns HTTP 500 for Eventarc retry. Failure to
write the signal is logged separately, so a Firestore outage can prevent delivery.
A later `result_ready=true` takes precedence over any earlier error signal; the
device must still validate the BigQuery result before continuing. This behavior
requires both the updated worker and updated interface to be deployed.
