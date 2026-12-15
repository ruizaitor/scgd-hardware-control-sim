# Integración del Puente Remoto en la Raspberry Pi (`GELP-dev-interfaz`)

Este paquete conecta la interfaz portátil (`GELP-dev-interfaz/main.py`) con el portal remoto (`Remote Schedule Testing`) mediante Firestore `on_snapshot` (baja latencia sub-segundo con fallback automático a polling rápido).

## Variables de entorno requeridas en la Raspberry Pi

| Variable | Obligatoria | Descripción |
| --- | --- | --- |
| `GELP_DEVICE_ID` | Sí | Identificador único del equipo portátil (ej. `gelp-portable-01`). |
| `GOOGLE_APPLICATION_CREDENTIALS` | Sí* | Ruta al JSON de cuenta de servicio con permisos sobre Firestore (*o ADC configurado en el sistema). |
| `REMOTE_AGENTS_COLLECTION` | No | Colección de heartbeats (por defecto `remote_device_agents`). |
| `REMOTE_COMMANDS_COLLECTION` | No | Colección de comandos remotos (por defecto `remote_schedule_commands`). |

## Integración mínima en `GELP-dev-interfaz/main.py`

Copia la carpeta `bridge/` junto a `main.py` (o añádela al `PYTHONPATH`) y añade el siguiente bloque al inicializar la aplicación Tkinter (una vez creada `schedule_page = ScheduleTestingPage(...)`):

```python
import os, sys
from google.cloud import firestore
from bridge import RemoteScheduleBridge, install_interfaz_prompt_adapters


def _start_remote_bridge(app, schedule_page):
    device_id = os.environ.get("GELP_DEVICE_ID", "").strip()
    if not device_id:
        return None
    fs = firestore.Client()

    def _run_remote(command, ctx):
        schedule_page.sequence_blocks = list(command["blocks"])
        schedule_page._loaded_sequence_name = command["sequence_name"]
        app.after(0, schedule_page.start_sequence)
        while (
            getattr(schedule_page, "_sequence_thread", None) is None
            and not ctx.is_abort_requested()
        ):
            ctx.abort_event.wait(0.05)
        worker = getattr(schedule_page, "_sequence_thread", None)
        if worker is not None:
            worker.join()

    bridge = RemoteScheduleBridge(
        device_id=device_id,
        firestore_client=fs,
        on_execute=_run_remote,
        on_abort=lambda _cmd: app.after(0, schedule_page.stop_sequence),
        saved_sequences_provider=lambda: [
            {"name": k, "blocks": v} for k, v in schedule_page.saved_sequences.items()
        ],
    )
    install_interfaz_prompt_adapters(
        sys.modules[__name__], ScheduleTestingPage, bridge.prompt_bridge
    )
    bridge.start()
    return bridge
```

Al cerrar la aplicación (`WM_DELETE_WINDOW`), llama a `bridge.stop()` para cerrar los listeners `on_snapshot` limpiamente.

## Garantías de seguridad

- **Modo local intacto**: si un usuario pulsa *Start* directamente en la Raspberry Pi, no hay `remote_execution_scope` activo y los avisos de encender/apagar plasma siguen abriendo el diálogo modal Tkinter local.
- **Exclusividad de sesión**: en una secuencia remota, los avisos de plasma **nunca** se muestran en la pantalla de la Raspberry Pi; se envían a Firestore vinculados al `origin_session_id` del administrador que lanzó la secuencia y solo esa sesión puede confirmar o cancelar.
- **Timeout seguro**: si el aviso de plasma expira o llega un aborto remoto, el puente devuelve `False` inmediatamente y nunca continúa la secuencia sin confirmación explícita.
