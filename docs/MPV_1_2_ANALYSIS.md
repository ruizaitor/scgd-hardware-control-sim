# Análisis del movimiento MPV 1 ↔ 2

Fecha: 19 de octubre de 2026. Comparación de `68362cd`, `d668003` y
`effd070`. El checkout sigue basado en `68362cd`. Este análisis no es una
validación física de tiempos, presión, caudal ni configuración de Duet.

## Solución 1 implementada

La implementación actual añade aproximación rápida, búsqueda local del borde y
centrado confirmado a la base `68362cd`. Las secciones posteriores conservan el
análisis de los tres commits originales.

- Para un puerto desde un centro confirmado, la aproximación es 2,191 B. Si solo
  se conoce la ventana inicial, se reduce a 1,916 B para cubrir su incertidumbre.
- El tramo final usa pasos de 0,1 B y un máximo de 10 pasos. Tras detectar una
  entrada estable desde 1111 al patrón objetivo, avanza unos 0,226 B hacia el
  centro. El margen de aproximación es 0,2 B; F600 se conserva.
- Cada bloque espera una respuesta única emitida por `echo` después de `M400`.
  Requiere firmware RRF con soporte de `echo` (RRF 3). No se ha verificado en el
  equipo instalado. Un HTTP 200, un marcador anterior o estado idle no bastan.
  Un helper repite una vez el envío/confirmación y las lecturas fallidas. Si Duet
  ejecuta el movimiento pero se pierde su respuesta, el reintento puede repetir
  el desplazamiento. Ningún otro consumidor de rr_reply debe competir por la respuesta.
- El encoder se lee tras completar el movimiento y estabilizar 10 ms, con tres
  lecturas separadas por 5 ms. El centrado tiene la incertidumbre del paso de
  detección; no es una medida analógica de ángulo ni de presión.
- Si se selecciona la ventana actual sin centro conocido, sale localmente de ella
  y vuelve a entrar para referenciar su borde. Si el patrón inicial es 1111,
  rechaza el movimiento: requiere recuperar deliberadamente una ventana mediante
  los controles manuales. No busca automáticamente durante una vuelta completa.
- Se limpia exclusivamente el GPIO del encoder. Un jog o fallo invalida el centro
  recordado. También se comprueba el patrón después de liberar el motor.
- Manual solicita apagar la fuente antes de un movimiento MPV y encender la
  descarga después. Schedule aplica las mismas confirmaciones antes de cada
  movimiento MPV y, además, pide encender la descarga antes de la primera medida.
  Cada ventana modal espera el botón Okay; cerrar o pulsar Escape no la confirma.
- La bomba peristáltica continúa funcionando durante los movimientos MPV.
  Solo si el movimiento falla se intenta detener las cuatro líneas.
- `MPV phases` registra preparación, aproximación, alineamiento, limpieza, número
  de bloques y pasos finos. `MPV operation timing` registra duración total sin
  pausa rutinaria de bomba.

La primera prueba física registrada tras aplicar la solución 1 mostró 0,732–0,799 s
en la MPV, 2,097–2,101 s de parada de las cuatro líneas y 0,526 s de reanudación
con un solo canal activo (total 3,358–3,427 s). El controlador de bomba contiene
una espera de 0,5 s por escritura. Esos tiempos se tomaron cuando aún se detenían
las bombas durante el movimiento; el ciclo actualizado con bombeo continuo está
pendiente de medición física.

La geometría, las inversiones, el protocolo y los fallos de bombas se comprueban
con simulación y mocks. Quedan pendientes los tiempos, presión y repetibilidad
físicos, especialmente en la inversión 2→1. No se ha movido hardware al implementar.

## Instrumentación previa

- Manual ofrece las selecciones exactas 1 y 2; conserva los jogs existentes.
- `move_mpv_to_position()` registra `MPV timing`, destino, duración y resultado
  en éxito, falta de confirmación y excepción. Se usa `time.perf_counter()`.
- El tiempo engloba la llamada al controlador: preparación, búsqueda y limpieza.
  No mide exclusivamente giro mecánico, ni tiempo sin alimentación. El resultado
  `confirmed` ahora exige el procedimiento de centrado descrito arriba; el
  controlador original aceptaba una sola coincidencia del patrón.
- La selección exacta de Schedule también recibe el log. Su rango 1–6 sigue
  disponible.

## Dónde se consume el tiempo

| Etapa | `68362cd` | `d668003` | `effd070` |
| --- | --- | --- | --- |
| Preparación | Configura GPIO y envía M564, G91, G92 | Igual | Añade M17 B y lectura inicial estable |
| Transporte | Cada orden usa rr_gcode y rr_reply, sin sesión reutilizada | Una petición por orden con Session | Conserva Session; añade M400 tras cada paso |
| Recorrido | Solo sentido positivo, pasos de 0,1 B | Ruta corta; pasos finos de 0,2 B | Misma ruta y paso fino |
| Aproximación | Ninguna | Solo avanza grueso si faltan al menos dos puertos | Igual: entre 1 y 2 no hay aproximación gruesa |
| Esperas | 10 ms por paso | 10 ms por paso y entre lecturas estables | 150 ms por paso y entre lecturas estables |
| Destino | Primera coincidencia del patrón | Tres lecturas iguales | Detecta borde, confirma, avanza hacia centro y confirma otra vez |
| Bombas | Sin pausa específica por MPV | Igual | Pausa antes del cambio y reanuda tras confirmación |

Para 1 ↔ 2, `coarse_positions = max(0, ports_to_move - 1)` siempre da cero.
Así, la optimización de trayecto no evita buscar todo el intervalo a pasos finos.
En el primer commit, además, una de las dos direcciones de la alternancia debe
recorrer casi una vuelta, porque solo se ordenan incrementos positivos.

Partiendo del centro y suponiendo 16 B/vuelta, el siguiente borde está a unos
2,391 B. Con pasos de 0,2 B son aproximadamente 12 pasos. En `effd070` eso
introduce unos 1,8 s de pausas explícitas antes de centrar. La lectura inicial,
la confirmación del borde y la confirmación final añaden otros 0,9 s si todas
aciertan a la primera; el paso de centrado añade 0,15 s más. Son aproximadamente
2,85 s solo de pausas de Python en ese caso ideal, además de HTTP y ejecución
del movimiento que no quede solapada. Los reintentos alargan este presupuesto.
No son tiempos medidos en la válvula.

El desplazamiento adicional de centrado es solo unos 0,176 B en ese commit.
A F300, su tiempo ideal a velocidad constante sería unos 35 ms. La mayor
oportunidad está en evitar las iteraciones y pausas repetidas del recorrido.

## Documentación y límites de la interpretación

Fuente local: [IDEX, Motion Profile Development Assistance Package](<references/hardware/valves/Motion Profile Development Assistance Package for Compact Valves 2322665A 12-4-17.pdf>), páginas 5–10.

La documentación establece 200 pasos completos por vuelta, microstepping 1/8,
transmisión 1:1, separación de 60° y ventana de encoder de 12,4° con el puerto
en el centro. Describe aproximación rápida, desaceleración, detección del borde
y pasos adicionales hasta el centro. El patrón digital indica una ventana,
no una coordenada precisa dentro de ella.

El perfil recomendado de seis posiciones indica 75 ms por cambio, con 267
micropasos, pico de 4200 micropasos/s y ciclo de trabajo de 0,5 Hz. Es una
referencia del fabricante bajo su perfil, no una promesa para este montaje ni
una autorización para conmutar continuamente a 13 Hz. El fabricante contempla
un paso completo de holgura al invertir: 1,8°, equivalentes a 0,08 B si realmente
hay 16 B/vuelta. Debe medirse en ambos sentidos antes de compensar.

La escala 16 B/vuelta procede del código. No se ha consultado la configuración
activa de Duet (pasos, microstepping, velocidad, aceleración, corriente o firmware).
El documento local Valve_connection_doc.docx describe un montaje con L298N y
GPIO de motor; no basta para establecer la configuración actual con Duet.

Hay que corregir una interpretación de la comparación anterior: enviar M400
por HTTP no demuestra por sí solo que Python espere hasta que termine el giro.
M400 establece una espera dentro del flujo de comandos del firmware, mientras
que la API rr_gcode documenta una respuesta con espacio de búfer. Para el
firmware instalado hay que implementar y verificar una señal de finalización
correlacionada con esa orden antes de leer el encoder. Un HTTP 200 no basta.
Fuentes: [API HTTP de RepRapFirmware](https://github.com/Duet3D/RepRapFirmware/wiki/HTTP-requests)
y [M400 de Duet](https://docs.duet3d.com/User_manual/Reference/Gcodes/M400).

## Estrategia propuesta

1. Obtener una referencia centrada al inicializar y después de cualquier pérdida
   de referencia o jog. Un patrón válido inicial no basta para asumir el centro.
2. Para cada 1 ↔ 2, invertir el sentido y avanzar de una vez hasta antes del borde
   esperado. Con centro inicial conocido y 16 B/vuelta, el borde está a 2,391 B;
   la aproximación debe restar un margen por incertidumbre y holgura. Por ejemplo,
   2,2 B es una hipótesis de ensayo, no un parámetro validado.
3. Buscar solo el tramo restante con pasos pequeños, detectar una transición
   real de entrada y calcular el centro considerando la resolución del paso.
   Confirmar el patrón completo y la finalización de la orden. Acotar la búsqueda
   y detenerse con error si no aparece el borde esperado.
4. Sustituir las pausas fijas de 150 ms por sincronización efectiva con el
   controlador y un tiempo de estabilización medido. Reutilizar conexiones,
   agrupar preparación cuando sea posible y propagar fallos de las órdenes.
5. Mantener la coordinación de bombas del diseño de seguridad, midiendo por
   separado parada, MPV y reanudación. La pausa de bombeo debe abarcar el paso
   hidráulicamente bloqueado y la confirmación, sin búsquedas largas rutinarias.
   Si la búsqueda falla, la recuperación completa requiere gestionar la descarga;
   no conviene reanudar bombeo hacia una posición sin confirmar.

Tras comprobar repetibilidad, un desplazamiento directo entre centros calibrados
con verificación final podría reducir aún más el tiempo. El encoder por sí solo
no verifica el centro de llegada: esta opción depende de una referencia centrada,
pasos fiables y caracterización de las inversiones. La aproximación al borde
mantiene una referencia geométrica renovada en cada cambio.

Para valorar el resultado, comparar 1→2 y 2→1 por separado: mediana, percentil
95, máximo, fallos y recuperaciones; incluir presión y continuidad de alimentación.
El volumen consumido durante una pausa es Q·t/60 mL para Q en mL/min y t en s.
Sin caudal de descarga y volumen útil aguas abajo no puede fijarse un tiempo
máximo admisible. El objetivo inicial es reducir la búsqueda rutinaria de todo
un puerto a una breve corrección final, conservando confirmación y control de
fallos. No se han ejecutado movimientos físicos para este análisis.
