# Informe sobre el registro de errores con `journald` y `App.log()`

## 1. Objetivo

Este informe compara dos mecanismos de registro aplicables a GELP:

- El panel de logs de la interfaz, alimentado por `App.log()`.
- El sistema de registro de Linux formado por `systemd` y `journald`.

El objetivo es determinar qué información conserva cada mecanismo, qué errores permite diagnosticar y cuál resulta más apropiado para operar GELP en una Raspberry Pi.

## 2. Situación actual de `App.log()`

Actualmente, `App.log()` recibe un mensaje y lo inserta en el widget `Text` situado en la parte inferior de la interfaz. Esto permite que el operador vea inmediatamente acciones como movimientos, mediciones, cambios de válvula y errores controlados.

Sin embargo, el contenido solo existe en la memoria del proceso. No se copia a un archivo ni a otro sistema de registro. Al cerrar la aplicación, reiniciar la Raspberry Pi o producirse una caída del proceso, el historial desaparece.

Además, el panel solo contiene los mensajes que el código envía explícitamente a `App.log()`. Un `print()`, una excepción no controlada o un error producido antes de crear la ventana puede aparecer únicamente en la terminal y no en el panel.

## 3. Qué es `journald`

`journald` es el servicio de registro integrado en `systemd`, el gestor de servicios utilizado habitualmente por Raspberry Pi OS y otras distribuciones Linux. Cuando una aplicación se ejecuta como servicio de `systemd`, `journald` puede recoger automáticamente:

- La salida estándar del proceso (`stdout`).
- La salida de errores (`stderr`).
- Los tracebacks de excepciones no controladas.
- Los mensajes de inicio, parada y reinicio del servicio.
- Metadatos como fecha, proceso, usuario, identificador de servicio y arranque del sistema.

Los registros se consultan mediante `journalctl`. Por ejemplo:

```bash
journalctl -u gelp
journalctl -u gelp -f
journalctl -u gelp -b
journalctl -u gelp -p err
```

El primer comando muestra el historial del servicio, `-f` sigue los mensajes en tiempo real, `-b` limita el resultado al arranque actual y `-p err` muestra únicamente mensajes clasificados como errores.

## 4. Ventajas de `journald`

### 4.1. Conserva información después de una caída

Si GELP termina de forma inesperada, el contenido del panel gráfico se pierde. `journald` puede conservar el traceback y los mensajes emitidos inmediatamente antes del fallo, por lo que permite investigar el problema después de reiniciar la aplicación.

La persistencia entre reinicios depende de la configuración de Linux. Puede habilitarse almacenamiento persistente mediante `/var/log/journal` o configurando `Storage=persistent` en `journald.conf`.

### 4.2. Captura errores que la interfaz no llega a mostrar

Un error durante la importación de módulos, la creación de Tkinter o el inicio de un thread puede ocurrir antes de que `App.log()` esté disponible. Si el traceback se escribe en `stderr`, `journald` puede conservarlo.

También puede registrar mensajes procedentes de librerías y procesos secundarios siempre que estos utilicen `stdout` o `stderr` y no redirijan su salida a otro lugar.

### 4.3. Añade contexto automáticamente

Cada entrada puede incluir fecha, hora, proceso, servicio y arranque del sistema. Esto facilita relacionar un error con un reinicio, una actualización o una interrupción del proceso.

### 4.4. Gestiona el tamaño y la rotación

`journald` limita el espacio utilizado según su configuración y elimina registros antiguos cuando es necesario. No hace falta implementar manualmente nombres como `gelp.log.1`, `gelp.log.2`, etc.

### 4.5. Permite filtrar y buscar

`journalctl` permite buscar por servicio, prioridad, intervalo temporal o arranque. Por ejemplo:

```bash
journalctl -u gelp --since "2026-08-25 14:00" --until "2026-08-25 15:00"
```

Esto resulta útil cuando se conoce aproximadamente la hora en la que ocurrió un fallo.

### 4.6. Puede integrarse con la supervisión del proceso

Al ejecutar GELP como servicio, `systemd` también puede iniciarlo automáticamente y reiniciarlo cuando termina con error. Esta función no pertenece directamente al registro, pero complementa el diagnóstico porque el journal deja constancia de cada inicio, parada y reinicio.

## 5. Desventajas de `journald`

### 5.1. Requiere ejecutar GELP como servicio

Para aprovecharlo correctamente hay que crear y mantener una unidad de `systemd`. Esto añade configuración externa al repositorio y comandos administrativos para instalar, habilitar o reiniciar el servicio.

### 5.2. Una interfaz Tkinter necesita una sesión gráfica

GELP no es un proceso de fondo convencional: necesita acceso al servidor gráfico. Un servicio del sistema iniciado sin `DISPLAY` o sin autorización para acceder a la sesión gráfica puede fallar antes de mostrar la ventana.

En este caso suele ser preferible un servicio `systemd --user` asociado a la sesión del operador, o una unidad configurada expresamente para arrancar después del entorno gráfico.

### 5.3. No captura automáticamente el contenido de `App.log()`

`App.log()` escribe directamente en un widget de Tkinter. Esos mensajes no pasan por `stdout` ni por `stderr`, por lo que `journald` no los recibe por sí solo.

Para que el journal contenga exactamente lo mostrado en la interfaz, `App.log()` tendría que enviar también el mensaje a `stdout` o al módulo estándar `logging`. Por ejemplo, podría mantener la escritura en el widget y añadir una salida equivalente mediante `print(message, flush=True)`.

### 5.4. El acceso puede requerir permisos

Según la configuración del sistema, un usuario puede no tener permiso para consultar todos los registros. Puede ser necesario usar `sudo` o pertenecer al grupo autorizado por la distribución.

Esto hace que el journal sea menos accesible que un archivo de texto guardado dentro del proyecto.

### 5.5. Los registros no forman parte del workspace

El journal se almacena y administra fuera de la carpeta de GELP. Para analizarlo hay que ejecutar `journalctl` en la Raspberry Pi. Un archivo como `docs/logs/gelp_ui.log` sería más sencillo de inspeccionar, copiar o adjuntar.

### 5.6. Puede registrar información sensible

Todo lo enviado a `stdout` o `stderr` puede quedar almacenado. No deberían imprimirse claves API, credenciales, respuestas que contengan secretos ni datos personales sin una política de retención adecuada.

## 6. Ventajas de `App.log()`

- Presenta información inmediata al operador sin abandonar la interfaz.
- Permite redactar mensajes específicos y comprensibles para cada operación.
- No requiere conocimientos de Linux ni comandos de terminal.
- Funciona aunque GELP se inicie manualmente y no esté instalado como servicio.
- Su implementación actual es pequeña y fácil de mantener.
- Puede actualizarse desde distintos componentes mediante el logger que la aplicación les proporciona.

## 7. Desventajas de `App.log()`

- El historial se pierde al cerrar o bloquearse la aplicación.
- No permite analizar un fallo que impidió crear la ventana.
- Solo registra mensajes enviados explícitamente a `App.log()`.
- No conserva automáticamente tracebacks, `stdout` o `stderr`.
- No incorpora fecha, gravedad ni origen del mensaje de forma sistemática.
- El operador debe copiar manualmente el contenido antes de cerrar la aplicación si quiere conservarlo.
- No dispone de rotación, límites de tamaño ni búsqueda histórica.

## 8. Comparación resumida

| Característica | `App.log()` actual | `journald` |
|---|---|---|
| Visible desde la interfaz | Sí | No |
| Persiste al cerrar GELP | No | Sí, si está configurado como persistente |
| Captura fallos antes de crear la UI | No | Sí |
| Captura `stdout` y `stderr` | No | Sí |
| Captura automáticamente mensajes de `App.log()` | Sí, en pantalla | No; requiere enviarlos también a logging o `stdout` |
| Añade fecha y metadatos | No | Sí |
| Rotación y límite de espacio | No | Sí |
| Requiere configuración del sistema | No | Sí |
| Facilidad para el operador | Alta | Media; requiere `journalctl` |
| Facilidad para inspeccionar desde el repositorio | Baja, porque no persiste | Media; depende de permisos y acceso al sistema |
| Puede ayudar a reiniciar GELP tras un fallo | No | Sí, mediante `systemd` |

## 9. Estrategia recomendada para GELP

No se recomienda sustituir el panel de la interfaz por `journald`, porque tienen objetivos distintos:

- `App.log()` informa al operador mientras trabaja.
- `journald` conserva información técnica para diagnosticar fallos del proceso y del sistema.

La solución más completa consiste en mantener ambos y utilizar una única entrada central de logging:

1. `App.log()` continúa escribiendo en el panel.
2. El mismo mensaje se envía también al módulo estándar `logging` o a `stdout`.
3. Si GELP se ejecuta mediante `systemd`, `journald` conserva esa segunda salida.
4. Las excepciones no controladas y los tracebacks quedan registrados aunque la interfaz se cierre.

Como alternativa más sencilla, antes de instalar GELP como servicio puede añadirse un archivo rotativo local. Este archivo facilitaría el acceso desde el workspace, mientras que `journald` se reservaría para una futura instalación con arranque automático y supervisión del proceso.

## 10. Conclusión

`App.log()` es adecuado para información operativa inmediata, pero no constituye por sí solo un sistema de diagnóstico persistente. `journald` ofrece persistencia, metadatos, filtrado, rotación y registro de caídas completas, a cambio de una configuración adicional y de ciertas dificultades propias de ejecutar una interfaz Tkinter como servicio.

Para GELP, la opción con mayor cobertura es conservar el panel de logs y duplicar sus mensajes hacia un canal persistente. Si la aplicación va a administrarse con `systemd`, ese canal puede ser `journald`. Si se priorizan simplicidad y acceso directo desde el proyecto, conviene comenzar con un archivo local rotativo y añadir `journald` cuando se configure el arranque automático de la aplicación.
