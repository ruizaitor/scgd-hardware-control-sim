# To Do

Esta lista recoge trabajo pendiente. Una tarea solo se retirará de la lista
cuando el usuario haya revisado el resultado y dado su visto bueno, aunque ya
esté implementada o marcada como terminada.

Salvo la primera tarea, para cada tarea se utilizará un agente de implementación
y otro agente independiente de revisión. La revisión debe indicar qué se ha
comprobado, los problemas encontrados y las limitaciones; después se presentará
el resultado al usuario para su aprobación. El visto bueno no se presupone.

## Tareas

- [ ] **Reparar V2 y comprobar la línea L2.** Resolver el problema de V2 y
  comprobar el funcionamiento de L2 como futura línea de blanco antes de
  modificar las rutas de operación. Confirmar con el usuario el estado físico
  y la ruta que se utilizará.

- [ ] **Actualizar las secuencias para usar L2 como blanco.** Una vez reparada
  V2 y confirmada la ruta, revisar y actualizar las secuencias afectadas, sus
  perfiles y recuperación, manteniendo coherentes las representaciones
  correspondientes. Comprobar el orden real de las transiciones y no asumir
  que una prueba de software confirma el funcionamiento hidráulico.

- [ ] **Retirar la MPV de la ruta tras solucionar V2.** La futura configuración
  prevista lleva blanco y muestra por la misma ruta. Revisar y acordar la
  conexión física y la lógica de conmutación antes de retirar la MPV o cambiar
  las secuencias, la recuperación y la documentación.

- [ ] **Revisar y actualizar la clasificación en el portal.** Al adoptar L2
  como blanco, comprobar qué lógica clasifica cada adquisición como patrón,
  muestra o blanco y actualizarla donde corresponda en **CALIBRATION**,
  **Position Scan** y **sample measurement**. Revisar también las
  representaciones e identidades de los datos que utilice cada análisis.

- [ ] **Actualizar el sistema hidráulico y su documentación.** Revisar los
  cambios necesarios en el sistema al incorporar L2 como blanco y reflejar la
  instalación y las rutas confirmadas en
  [SISTEMA_HIDRAULICO.md](SISTEMA_HIDRAULICO.md). Mantener coherentes el texto,
  las tablas y los esquemas; distinguir los cambios propuestos de los ya
  comprobados físicamente.

- [ ] **Crear un esquema interactivo.** Explicar de forma interactiva cómo
  funciona el sistema hidráulico y las lógicas seleccionadas de las secuencias,
  incluidos los recorridos y las transiciones entre estados. Basarlo en la
  instalación y el comportamiento confirmados.
