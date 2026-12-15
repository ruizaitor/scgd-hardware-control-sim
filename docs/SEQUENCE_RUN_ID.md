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
