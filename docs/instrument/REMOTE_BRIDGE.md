# Integración del Puente Remoto en la Raspberry Pi (`GELP-dev-interfaz`)

Este paquete conecta la interfaz portátil (`main.py`) con el portal remoto (`Remote Schedule Testing`) mediante Firestore `on_snapshot` (baja latencia sub-segundo con fallback automático a polling rápido).

## Conexión en la interfaz portátil (doble interruptor AND)

El control remoto se divide en **dos interruptores independientes** en `devices/{device_id}.remote_control`:
- `portable_enabled`: solo lo puede modificar el botón físico de la interfaz portátil (`main.py`), y arranca siempre en `false`.
- `portal_enabled`: solo lo puede modificar el administrador desde la barra lateral del portal (`POST /api/remote-schedule/remote-control`).

La conexión efectiva es `enabled = portable_enabled AND portal_enabled`: ninguna parte puede modificar el interruptor de la otra. Si se desconecta desde el portal (`portal_enabled = false`), el portal puede volver a conectar mientras la máquina siga habilitada (`portable_enabled = true`); si se desconecta desde la máquina (`portable_enabled = false`), el portal nunca podrá reconectarla hasta que un operador local vuelva a activarla. Antes de conectar, revisa las órdenes pendientes en Schedule Testing. Al estar ambos interruptores activos, el agente publica su heartbeat y reclama las órdenes en cola.

El puente utiliza el cliente Firestore de la interfaz portátil. La variable
`GELP_FIRESTORE_CREDENTIALS` permite elegir el archivo de cuenta de servicio.

| Ajuste | Valor predeterminado |
| --- | --- |
| Identificador del agente (`GELP_DEVICE_ID`) | `gelp_v0` |
| Colección de agentes (`REMOTE_AGENTS_COLLECTION`) | `remote_device_agents` |
| Cola compartida (`REMOTE_COMMANDS_COLLECTION`) | `remote_schedule_commands` |
| Subcolección efímera de estado (`REMOTE_SEQUENCE_STATE_SUBCOLLECTION`) | `sequence_state` (doc `live`) |
| Intervalo de actualización de progreso (`REMOTE_STATE_SYNC_INTERVAL_S`) | `15.0` s |

Los portales local y Cloud Run deben apuntar al mismo proyecto y colecciones
que el portátil. El estado `queued` indica que Firestore ha guardado la orden.
El estado `claimed` indica que el agente destinatario la ha reclamado.

## Sincronización de estado en vivo y limpieza efímera

- **Actualización periódica cada 15 s**: mientras la secuencia se ejecuta (y durante la subida paralela y verificación SHA-256 en BigQuery), `main.py` publica cada `15 s` el progreso de hardware, subida y verificación en la subcolección efímera `remote_schedule_commands/{command_id}/sequence_state/live` y lo refleja en `remote_schedule_commands/{command_id}` para el stream SSE del portal.
- El agente publica el progreso también al aceptar la confirmación de encendido del plasma y al empezar o completar una reconexión USB del espectrómetro. En Firestore, la publicación de progreso actualiza los campos de `progress` y la marca de tiempo del comando.
- **Avisos de plasma instantáneos**: cuando la secuencia requiere encender o apagar el plasma (`plasma_on`, `plasma_off`, `abort_plasma_off`), `RemotePlasmaPromptBridge` publica al instante en Firestore (sin esperar al ciclo de 15 s) y el stream SSE (`text/event-stream`, excluido de la compresión gzip en `app.py`) abre el modal inmediatamente en la sesión administradora que lanzó la secuencia.
- **Borrado automático al finalizar**: una vez completada toda la secuencia —incluidas la subida y verificación en BigQuery— (o en caso de aborto o error), el puente elimina todos los documentos de `remote_schedule_commands/{command_id}/sequence_state` para que la subcolección efímera desaparezca de Firestore.

## Garantías de seguridad

- **Modo local intacto**: si un usuario pulsa *Start* directamente en la Raspberry Pi, no hay `remote_execution_scope` activo y los avisos de encender/apagar plasma siguen abriendo el diálogo modal Tkinter local.
- **Exclusividad de sesión**: en una secuencia remota, los avisos de plasma **nunca** se muestran en la pantalla de la Raspberry Pi; se envían a Firestore vinculados al `origin_session_id` del administrador que lanzó la secuencia y solo esa sesión puede confirmar o cancelar.
- **Timeout seguro**: si el aviso de plasma expira o llega un aborto remoto, el puente devuelve `False` inmediatamente y nunca continúa la secuencia sin confirmación explícita.
