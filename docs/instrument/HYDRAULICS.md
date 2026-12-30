# Sistema hidráulico: líneas de la bomba peristáltica

Las [etapas hidráulicas de diciembre de 2026](../references/hydraulics/Solution_provider_16_12_2026.pdf)
representan las rutas programadas durante los barridos, el lavado y los cronogramas.
El [diagrama de 2024](../references/hydraulics/Solutionprovider_14-05-24.pdf)
documenta una configuración anterior.

**Factor de conversión utilizado: 1 pulgada = 25,4 mm (exacto).**

Para convertir: diámetro en mm = diámetro en pulgadas × 25,4. Las medidas recibidas en pulgadas se muestran convertidas a milímetros con dos decimales y con la medida original entre paréntesis. Así, **1,59 mm (1/16 pulgadas)** corresponde a 1,5875 mm redondeado a dos decimales.

## Configuración actual

Se utilizan las líneas **1, 3 y 4** de la bomba peristáltica. La **línea 2 está actualmente fuera de uso**, a la espera de la llegada de la válvula de tres vías. Todas las medidas indicadas corresponden al **diámetro interno** del tubo.

La válvula V4 de tres vías anterior se retiró por fugas. Está pendiente la llegada de una válvula de tres vías para sustituir las válvulas de dos vías V2 y V3 y unir las líneas 2 y 3. Su salida común conectará directamente con **L23-T1**; desaparecen los tramos L2-T4 y L3-T4 y la unión Y-23. Hasta que llegue y se instale, la línea 2 permanece fuera de uso y la línea 3 sigue la ruta disponible hacia la MPV.

L2-T3, L3-T3 y L23-T1 tienen un DI de **1,59 mm (1/16 pulgadas)**. Tras L23-T1 se mantiene L23-T2, de 1,02 mm, hasta la válvula multiposición (MPV).

La línea 1 no entra en la MPV: después de L1-T2 pasa por L1-T3 y se incorpora a la salida de la MPV en una unión Y antes del plasma. La salida de la MPV pasa primero por S-T0, de 1,02 mm, y después por S-T1 hasta esa unión. Tanto L1-T3 como S-T1 son secciones de **2,06 mm con *glass beads***. Las secciones que antes se denominaban S-T2a y S-T2b se han desplazado a estos dos ramales, antes de la unión; después de ella el recorrido continúa por S-T3.

La línea 4 entra en la MPV por el puerto que anteriormente utilizaba la línea 1. En la **posición 1**, la MPV dirige las líneas 2/3 hacia el plasma y la línea 4 hacia el residuo; en la **posición 2**, intercambia esos destinos. La línea 1 sigue conectada directamente al plasma en ambas posiciones.

El flujo de las líneas se dirige hacia el plasma o hacia el residuo. El residuo se recoge en un recipiente con ácido y metales pesados, cuyo contenido se recicla periódicamente. La bañera del plasma también drena al mismo recipiente: la descarga no consume todo el caudal que recibe, por lo que el sobrante se recoge, aunque se mantiene el caudal de entrada necesario para la estabilidad del plasma.

Las *glass beads* de L1-T3 y S-T1 se encuentran en ramales separados, antes de la unión Y. Su efecto sobre la homogeneización y la estabilidad del flujo debe comprobarse experimentalmente.

## Restricciones de DI y resistencia hidráulica

Con la disposición anterior, con las secciones de *glass beads* aguas abajo de la Y, se observó que a L1 le costaba avanzar. Aún no se han medido las presiones ni se ha aislado la contribución de cada tramo; queda por comprobar el comportamiento con las secciones situadas antes de la unión.

- Las entradas y salidas tienen la restricción de **0,76 mm (0,03 pulgadas) de DI**: 0,03 × 25,4 = 0,762 mm. Queda pendiente identificar exactamente qué entradas, salidas y racores están sujetos a esta restricción y medir su longitud de paso. No se han cambiado los DI de la tabla por esta condición.
- Las secciones con bolas tienen un **DI nominal de 2,06 mm**. Se estima un área efectiva disponible del **25 % ± 10 puntos porcentuales** del área nominal, aproximadamente entre el 15 % y el 35 %. Es una estimación de diseño, no una medida de porosidad ni de pérdida de presión. Si representa área libre de paso, corresponde aproximadamente a 0,50–1,17 mm², con 0,83 mm² como valor central. No equivale al comportamiento de un tubo liso de la misma área: el tamaño de las bolas, el empaquetamiento, la longitud y la geometría de los poros también afectan a la resistencia.
- La elección de DI en los cabezales de bomba y en los demás tramos debe considerar conjuntamente el caudal realmente entregado, las restricciones de las conexiones, la contrapresión, el volumen de transporte y la mezcla. Aumentar un DI aislado no garantiza corregir el problema si otro componente domina la pérdida de presión.

Antes de seleccionar nuevos diámetros, conviene medir el caudal real de L1 y comparar el recorrido común por etapas, con líquido compatible y descarga libre; registrar longitudes, conexiones y presiones cuando sea posible. Detener y despresurizar antes de desconectar; no bloquear la descarga. Verificar también la llegada, mezcla y lavado del patrón, ya que más volumen de mezcla puede ensanchar los pulsos. No se han establecido nuevos DI ni se ha validado físicamente una solución.

## Tramos y conexiones

La conexión de L2 y L3 mediante la válvula de tres vías muestra la configuración prevista, pendiente de la llegada e instalación de la válvula.

| Recorrido | Tramo | Diámetro interno | Conexión siguiente |
| --- | --- | --- | --- |
| Línea 1 | L1-T1 | 1,59 mm (1/16 pulgadas) | L1-T2 |
| Línea 1 | L1-T2 | 2,29 mm | L1-T3 |
| Línea 1 | L1-T3 | 2,06 mm, con *glass beads* | Unión Y con la salida de la MPV |
| Línea 2 | L2-T1 | 1,59 mm (1/16 pulgadas) | L2-T2 |
| Línea 2 | L2-T2 | 1,85 mm | L2-T3 |
| Línea 2, fuera de uso | L2-T3 | 1,59 mm (1/16 pulgadas) | Válvula de tres vías pendiente |
| Línea 3 | L3-T1 | 1,59 mm (1/16 pulgadas) | L3-T2 |
| Línea 3 | L3-T2 | 1,85 mm | L3-T3 |
| Línea 3 | L3-T3 | 1,59 mm (1/16 pulgadas) | Válvula de tres vías pendiente |
| Salida común de la válvula de tres vías | L23-T1 | 1,59 mm (1/16 pulgadas) | L23-T2 |
| Salida común de las líneas 2 y 3 | L23-T2 | 1,02 mm | MPV |
| Línea 4 | L4-T1 | 1,59 mm (1/16 pulgadas) | L4-T2 |
| Línea 4 | L4-T2 | 1,85 mm | L4-T3 |
| Línea 4 | L4-T3 | 1,59 mm (1/16 pulgadas) | L4-T4 |
| Línea 4 | L4-T4 | 1,02 mm | MPV |
| Salida de la MPV hacia el plasma | S-T0 | 1,02 mm | S-T1 |
| Salida de la MPV hacia el plasma | S-T1 | 2,06 mm, con *glass beads* | Unión Y con L1 |
| Salida común hacia el plasma | S-T3 | 1,59 mm (1/16 pulgadas) | S-T4 |
| Salida hacia el plasma | S-T4 | 1,02 mm | Plasma |

Los tramos L1-T2, L2-T2, L3-T2 y L4-T2 corresponden a los tubos instalados en los cabezales de la bomba: **Tube ID 229** para el canal 1 y **Tube ID 185** para los canales 2, 3 y 4.

## Diagrama detallado

```mermaid
flowchart LR
    subgraph LINEA1["Linea 1"]
        A1["L1-T1<br/>DI 1,59 mm (1/16 pulgadas)"]
        A2["L1-T2<br/>DI 2,29 mm"]
        A3["L1-T3<br/>DI 2,06 mm + glass beads"]
        A1 --> A2 --> A3
    end

    subgraph LINEA2["Linea 2 - fuera de uso"]
        B1["L2-T1<br/>DI 1,59 mm (1/16 pulgadas)"]
        B2["L2-T2<br/>DI 1,85 mm"]
        B3["L2-T3<br/>DI 1,59 mm (1/16 pulgadas)"]
        B1 --> B2 --> B3
    end

    subgraph LINEA3["Linea 3"]
        C1["L3-T1<br/>DI 1,59 mm (1/16 pulgadas)"]
        C2["L3-T2<br/>DI 1,85 mm"]
        C3["L3-T3<br/>DI 1,59 mm (1/16 pulgadas)"]
        C1 --> C2 --> C3
    end

    V23{"Valvula de 3 vias<br/>Pendiente de llegada e instalacion"}
    B3 -.-> V23
    C3 -.-> V23
    D1["L23-T1<br/>DI 1,59 mm (1/16 pulgadas)"]
    D2["L23-T2<br/>DI 1,02 mm"]
    V23 -.-> D1
    D1 --> D2

    subgraph LINEA4["Linea 4"]
        E1["L4-T1<br/>DI 1,59 mm (1/16 pulgadas)"]
        E2["L4-T2<br/>DI 1,85 mm"]
        E3["L4-T3<br/>DI 1,59 mm (1/16 pulgadas)"]
        E4["L4-T4<br/>DI 1,02 mm"]
        E1 --> E2 --> E3 --> E4
    end

    MPV["Valvula multiposicion MPV<br/>Posiciones 1 y 2"]
    D2 -->|"Posicion 1: hacia plasma"| MPV
    E4 -->|"Posicion 2: hacia plasma"| MPV

    S0["S-T0<br/>DI 1,02 mm"]
    S1["S-T1<br/>DI 2,06 mm + glass beads"]
    YMIX{"Y de mezcla con linea 1"}
    S3["S-T3<br/>DI 1,59 mm (1/16 pulgadas)"]
    S4["S-T4<br/>DI 1,02 mm"]
    PLASMA["Plasma"]
    MPV --> S0 --> S1 --> YMIX --> S3 --> S4 --> PLASMA
    A3 --> YMIX
```

**Leyenda:** DI = diámetro interno; MPV = válvula multiposición. El diagrama no está a escala. Las líneas discontinuas indican la conexión prevista con la válvula pendiente; no representan una conexión instalada.

## Estados hidráulicos utilizados por Schedule Testing

La tabla describe las órdenes configuradas para las válvulas V2 y V3 en el software existente. Su adaptación a la futura válvula de tres vías está pendiente; la línea 2 sigue fuera de uso.

| Ruta | Bomba y MPV | V2 | V3 |
| --- | --- | --- | --- |
| Cebado y patron de `XY_SCAN` | L1 3,94 + L3 0,06 + L4 0,06 mL/min; MPV = 2; cebado 180 s | Cerrada | Abierta |
| Lavado de blanco de `XY_SCAN` | MPV = 1; L3 4 + L1 1 mL/min; L4 parada; 30 s | Cerrada | Abierta |
| Blanco de `XY_SCAN` | L1 3,94 + L3 0,06 mL/min; L4 parada; MPV = 1 | Cerrada | Abierta |
| Muestra de `SAMPLE_CHRONOGRAM` | L1 a 3,84 y L3/L4 a 0,16 mL/min; MPV = 2 selecciona L4 | Sin operar | Abierta |
| Blanco de `SAMPLE_CHRONOGRAM` | L1 a 3,84 y L3/L4 a 0,16 mL/min; MPV = 1 selecciona L3 | Sin operar | Abierta |
| Patrón de `CALIBRATION_CHRONOGRAM` | L1/L4 suman 4 mL/min; L3 igual a L4; MPV = 2 | Sin operar | Abierta |
| Blanco de `CALIBRATION_CHRONOGRAM` | L1/L3 suman 4 mL/min; L4 igual a L3; MPV = 1 | Sin operar | Abierta |
| Uso futuro de la línea 2 | Abrir la ruta de la línea 2 | Abierta | Cerrada |
| Uso futuro de la línea 3 | Abrir la ruta de la línea 3 | Cerrada | Abierta |

La válvula GPIO V4 anterior ya no forma parte de estas rutas. V2 no está operando
correctamente y la nueva válvula de tres vías está pendiente. En `XY_SCAN`, V2 permanece cerrada y V3 abierta. Tras el barrido
de patron, se sube L3 a 4 mL/min, la MPV pasa a 1, se baja L1 a 1 mL/min
y se detiene L4. Despues de 30 s se ajustan L3 a 0,06 y L1 a 3,94 mL/min
para el barrido de blanco. Cada barrido cubre 24 puntos: X de 6,5 a 8,0 mm
e Y de 7,5 a 10,0 mm, con pasos de 0,5 mm relativos al origen inicial; el
blanco recorre los puntos en sentido inverso. Los caudales y el lavado no se
han validado fisicamente.

## Validaciones pendientes y límites

- La retirada de V4 y la causa de sus fugas son observaciones comunicadas del montaje; no han sido verificadas mediante una prueba de presión ejecutada desde el software.
- La futura conexión de las líneas 2 y 3 puede transmitir pulsaciones o contrapresión. Cuando la válvula esté instalada, deben comprobarse las rutas con líquido, sin bloquear la descarga.
- El goteo o desplazamiento pasivo de la línea 4 todavía no puede cuantificarse visualmente porque la disolución no contiene colorante.
- No se usará aire como sustituto para esa comprobación: su densidad y compresibilidad no representan la disolución acuosa de HNO₃ al 1 % (v/v).
- El `back_angle` de los cuatro canales está configurado actualmente a **0°**. El ajuste provisional de 10° de la línea 4 se ha retirado porque ya no es necesario para este montaje.

## Datos por completar

- Identificar el tipo o modelo, las dimensiones de conexión y la presión nominal de la nueva válvula de tres vías y sus racores.
- Registrar las longitudes de L1-T3 y S-T1 con *glass beads* y verificar el comportamiento de la nueva disposición.

Fuentes de apoyo:

- [Manual LabMate DRIFTON 2023](../references/hardware/pumps/LabMate USER Manual - DRIFTON 2023.pdf): instalación, parámetros y calibración independiente de los canales.
- [Masterflex: How To Reduce Pulsation in Peristaltic Pumps](https://www.vwr.com/no/no/support/tech-articles/masterflex/reducing-pulsation-peristaltic-pumping): pulsaciones y desfase entre canales unidos en Y.
- [Strategies to predict and decrease flow rate pulsation in a rotary peristaltic pump with novel tube design](https://pubmed.ncbi.nlm.nih.gov/41166016/): simulación de caídas transitorias del caudal al liberarse un rodillo.
