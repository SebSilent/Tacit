[**English**](README.md) | [简体中文](README.zh-CN.md) | **Español**

# Tacit

**El agente de programación donde nada está oculto y nada se mueve sin ti.**

![license: MIT](site/assets/badges/license.svg)
![runtime: Python 3.10+](site/assets/badges/runtime.svg)
![architecture: Local-First / No DB](site/assets/badges/architecture.svg)
![build: Zero Build Step](site/assets/badges/build.svg)
![privacy: No Tracking](site/assets/badges/privacy.svg)

Tacit es un agente de programación que ejecutas tú y usas en el navegador. Lee tus archivos, ejecuta comandos, edita código, busca en la web y se conecta a herramientas externas. Las peticiones van a un proveedor de modelos que configuras; todo lo demás queda en tu máquina. Sin cuentas, sin telemetría, sin servicios que instalar.

La aplicación es un programa Python que sirve páginas web planas: sin paso de build, sin toolchain de front-end, sin base de datos. Un harness de programación es la parte del stack que deberías poder leer, y una plataforma adentro de él es la parte que no puedes. Tacit es del tipo legible.

> **El número para recordar.** Un turno cuesta una cantidad fija antes de que tu pregunta sea leída: 1266 caracteres de instrucciones permanentes más cada descripción de herramienta que la sesión recibe. La pareja a recordar es 841 tokens en Minimal y 2.466 en Default, y un test los vuelve a derivar del código en cada corrida.

![A turn streaming in the Tacit interface](site/assets/demo.gif)

**Míralo antes de instalarlo:** [la demo en vivo](https://sebsilent.github.io/Tacit/demo.html) corre un turno guionado en tu navegador, y [el sitio](https://sebsilent.github.io/Tacit/) documenta cada decisión con la línea de código que hay detrás. No trates la demo como evidencia.

---

## De un vistazo

| | |
|---|---|
| **Corre** | en tu máquina, en tu navegador; Python 3.10+ es el único requisito |
| **Guarda** | archivos planos bajo `~/.tacit`, sin base de datos |
| **Envía** | peticiones al proveedor que configuraste, y nada más |
| **Cuesta** | ~841 a ~2.691 tokens de preámbulo por turno, medido y publicado |
| **Esconde** | nada; cada decisión cae en un archivo que puedes leer |

---

## Inicio rápido

**macOS, Linux, WSL**

```sh
curl -fsSL https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.sh | bash
```

**Windows (PowerShell)**

```powershell
irm https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.ps1 | iex
```

**Windows (cmd)**

```bat
powershell -NoProfile -c "irm https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.ps1 | iex"
```

El instalador busca el código, crea un entorno virtual privado y escribe un lanzador `tacit`. Volver a correrlo actualiza el checkout; `--no-browser` salta el paso opcional de automatización de navegador.

```sh
tacit          # o ./run.sh, o run.bat
```

Abre **http://localhost:8550**, agrega un proveedor en **Settings > Providers**, y tus claves van a `~/.tacit/.env`. Desde un clone en su lugar:

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt   # Windows: .venv\Scripts\python.exe
./run.sh                                              # o run.bat
```

Instrucciones completas, incluyendo mover y eliminar una instalación:
[Install](https://sebsilent.github.io/Tacit/install.html).

---

## Qué lo hace distinto

**El costo fijo de un turno está medido, se muestra, y es tuyo para ajustar.** La mayoría de los harnesses nunca dice cuánto cuestan las instrucciones permanentes y los schemas de herramientas. Tacit lo cotiza por turno y por perfil, calculado desde la configuración activa en lugar de una tabla tipeada a mano. En un modelo de 8K, 2.466 tokens de preámbulo son un cuarto de la ventana antes de empezar a trabajar; el remedio es un perfil más chico.

**Un turno es un proceso, así que parar significa parar.** Un hilo no se puede matar en Python; un turno sí. Cada turno corre en su propio subproceso worker (`backend/turn_worker.py:11-21`) y la parada es en dos etapas: una cancelación cooperativa que cierra el stream del modelo y mata los árboles de shell del turno, y luego un kill del árbol de procesos tras un período de gracia. Las sesiones se indexan por id, así que una sesión ocupada rechaza un segundo prompt desde cualquier ventana y un abort no cruza la frontera de sesión.

**Las capacidades se cargan al primer uso.** Las skills y el conocimiento se listan por nombre y se traen sólo cuando se piden (`backend/skills.py:50`). Las descripciones de herramientas de un servidor MCP quedan fuera del prompt hasta que se activan, y sin servidor configurado hasta los schemas de ayuda se retiran (`backend/agent.py:1159-1189`). Un servidor con cincuenta herramientas no cuesta nada hasta que se usa una.

**Las sesiones largas se administran contra una reserva fija.** La compactación se dispara en la ventana del modelo menos unos 33.000 tokens, porque el espacio que necesita el turno siguiente es más o menos constante (`backend/config.py:192`). La cola se guarda por presupuesto de tokens, la salida voluminosa de herramientas se limpia antes de que la vea el resumidor, una imagen en la región plegada se escribe a disco y queda como referencia nombrada en vez de resumirse, un resumen fallado deja igual un digest determinista, y el prompt fijo y la tarea están anclados contra la elisión.

**Nada opcional está encendido, y nada aprende sin ti.** Los valores por defecto viven en un diccionario, `backend/providers.py:22-38`: sandbox `none`, memory `off`, learning `learn-off`. El presupuesto de memoria se aplica sobre el bloque renderizado (`backend/memory_modes.py:120-126`). El aprendizaje propone y no actúa; una propuesta lleva la frase exacta que la disparó y sólo se convierte en regla cuando la apruebas (`backend/proposal_pass.py:52`).

**El undo es herramienta de una persona.** Se toma un snapshot una vez por turno antes del primer cambio, y al agente nunca se le ofrece `restore`: un modelo que puede rebobinar su propio trabajo puede esconder lo que acaba de hacer.

[Arquitectura](https://sebsilent.github.io/Tacit/architecture.html) ·
[Costo y perfiles](https://sebsilent.github.io/Tacit/cost-and-profiles.html) ·
[Memoria y aprendizaje](https://sebsilent.github.io/Tacit/memory-and-learning.html)

---

## Qué cuesta un turno, contra las alternativas

Medido en una máquina con una regla: caracteres divididos por cuatro, la heurística de respaldo que Tacit usa cuando no hay un tokenizer exacto instalado. Cada cifra cuenta lo que el harness envía, no cómo se ve una factura.

| Sistema | Prompt de sistema | Herramientas | Schemas de herramientas | Costo fijo por turno |
|---|---|---|---|---|
| **Tacit, Minimal** | **1266 caracteres** | **7** | **2.0 KB** | **~841 tokens** |
| Pi | 1.352 caracteres | 7 | 4.5 KB | ~1.600 |
| **Tacit, perfil default** | **1266 caracteres** | **22** | **8.4 KB** | **~2.466** |
| little-coder | 7.747 caracteres | ~29 | 10.4 KB | ~4.600 |
| DSH | 6.195 caracteres | 25 | 26.7 KB | ~8.390 |
| Hermes Agent | 23.370 caracteres | 32 | 51.3 KB | ~18.970 |

Tacit aparece dos veces porque el perfil es la variable; las dos filas son el mismo programa: 841 tokens en Minimal y 2.466 en Default. La fila Minimal compara las mismas siete capacidades en ambos lados: read, write, edit, shell, grep, list y glob.

| Mismas siete capacidades | Tacit | Pi |
|---|---|---|
| Schemas de herramientas | **2.001 caracteres** | 4.626 caracteres |
| Prompt de sistema | **1266 caracteres** | 1.352 caracteres |
| **Costo fijo por turno** | **~841 tokens** | ~1.600 |

> **Qué no prueba esto.** Un costo fijo más chico no es una factura más baja ni una tasa de resolución más alta. El gasto total es el preámbulo por la cantidad de pasos más la transcripción; un harness que manda menos por paso pero da más pasos puede perder. Es el término que una persona puede controlar, y por eso se mide y se publica en lugar de afirmarse.

### Los perfiles incluidos

| Perfil | Herramientas | Sandbox | Memoria | Aprendizaje | Costo fijo |
|---|---|---|---|---|---|
| **minimal** | 7 | none | off | off | ~841 tokens |
| **default** | 22 | none | off | off | ~2.466 tokens |
| **safe** | 23 | tacit-micro | explicit | off | `default` + las herramientas de memoria + presupuesto |
| **power-isolation** | 23 | tacit-micro | explicit | off | `default` + las herramientas de memoria + presupuesto |
| **power-memory** | 24 | none | full, budgeted | off | `default` + las herramientas de memoria + presupuesto |
| **full** | 24 | tacit-micro | full, budgeted | off | `default` + las herramientas de memoria + presupuesto |

**Bonsai** es un perfil condicional: aparece sólo mientras el plugin Bonsai está habilitado, y habilitar ese plugin lo selecciona automáticamente. Todas las herramientas por defecto siguen habilitadas y invocables, pero el cable anuncia schemas compactos de las herramientas core más Bonsai bajo un prompt fijo más chico, así que su costo total cae por debajo de Minimal. Desactivar el plugin esconde el perfil y restaura el prompt estándar.

**La cantidad de herramientas se mueve con el modo de memoria,** porque la memoria es una capacidad que el perfil elige y no un plugin que habilita: a `explicit` se le ofrece sólo la herramienta propose, y `jit` y `full` además reciben search.

**Ningún perfil enciende el aprendizaje, ni siquiera la propuesta:** un perfil fija costo y contención, y no decide qué puede recordar Tacit por su cuenta.

### Caché, porque una sesión larga es toda la factura

Un bucle de agente reenvía su transcripción en cada paso, así que Tacit usa la estrategia de caché que el endpoint realmente soporta.

| Endpoint | Estrategia | Qué se envía |
|---|---|---|
| Anthropic (`api.anthropic.com`) | Messages API nativa | breakpoints en tools, system y el último mensaje |
| OpenRouter | forma OpenAI, passthrough | un breakpoint en el bloque system |
| Cualquier otro servidor compatible con OpenAI | automático del proveedor | **nada agregado** |

La última fila es la que más importa: un servidor que nunca vio `cache_control` puede rechazar el cuerpo de entrada, así que ahí no se agrega nada. Un rechazo se reintenta una vez sin las marcas antes de que fluya algún evento (`backend/config.py:1260-1264`). Una corrida medida en un endpoint compatible con OpenAI reportó **71.1%** de los tokens del prompt servidos desde caché.

---

## Evidencia: OpenBench

Un modelo para todas las filas: GLM 5.2 en el endpoint fp8, corrido por el runner del propio OpenBench con sus archivos `checker.sh` intactos. Tres tareas, tres intentos cada una, un build, ambos sistemas operativos. Los tokens son entrada sin caché más salida, sin contar lecturas de caché. Todas las filas son Tacit v1.0.0.

**Linux**

| Perfil | Resueltas | Tokens por resolución | Segundos de pared por celda |
|---|---|---|---|
| Default | 9/9 | 156.466 | 705 |
| Minimal | 9/9 | 133.881 | 648 |

**Windows**

| Perfil | Resueltas | Tokens por resolución | Segundos de pared por celda |
|---|---|---|---|
| Default | 6/6 | 106.522 | 530 |
| Minimal | 5/6 | 82.841 | 418 |

Schemelike se puntúa sólo en Linux por ahora: su checker lee `os.O_NONBLOCK`, que el Python de Windows no provee.

**Contra los brazos publicados, mismo modelo, mismas tres tareas**

| Brazo | Resueltas | Celdas con error |
|---|---|---|
| Tacit, Linux, default | 9/9 | 0 |
| Tacit, Linux, minimal | 9/9 | 0 |
| Pi | 8/9 | 3 |
| OpenCode | 7/9 | 3 |
| Claude | 5/9 | 5 |
| Grok | 5/9 | 6 |
| Codex | 4/9 | 5 |

Una celda con error es una corrida donde el plumbing del propio brazo decidió el resultado, y sus tokens igual se gastaron. Esa columna es lo que una tabla de tokens no puede mostrar.

> **Lee el alcance junto con el resultado.** Un modelo, un endpoint, una máquina, veinte celdas. Tres intentos por tarea alcanzan para mostrar una falla de plumbing y no alcanzan para rankear harnesses en una tarea difícil. La fila Windows Minimal en 5/6 ya es el contraejemplo que está en la tabla.

**Tres comportamientos del harness cambiaron estas puntuaciones, y están acá para que puedas descontarlos.**

- **La garantía de entrega**, encendida por defecto, termina una escritura que el turno empezó y no concretó cuando está por terminar sin nada en disco, le da tres rondas a la fase de rescate en lugar de una, y gasta los últimos minutos del presupuesto de pared en aterrizandola (`backend/config.py:681-696`, `backend/agent.py:1057-3023`): encendida, una celda fallida deja igual un artefacto evaluable, y `TACIT_DELIVER_GUARANTEE=0` es el modo crudo para turnos interactivos; las políticas autónoma y de benchmark la mantienen encendida (`backend/policy.py`).
- **El guardián de repetición** responde desde caché una llamada idéntica después de tres ejecuciones y termina el turno tras cuatro repeticiones bloqueadas (`backend/agent.py:1041-1047`), porque una celda gastó 26 de sus 29 llamadas de shell en repeticiones rechazadas y terminó sin escribir nada.
- **El reintento sin tope** vuelve a preguntar una ronda que el propio techo de salida de este harness destruyó, para que el razonamiento nunca se cobre como desperdicio; ése no forma parte del switch de entrega.

**Corre tú mismo; ese es el punto de publicarlo.** Una corrida de tres intentos de una tarea cae antes de que se enfríe el café. Las celdas que esta tabla necesita después: cualquier ruta first-party o fp8 para kimi y qwen, DeepSeek y Qwen como modelo, una línea en Apple silicon, una repetición de la nuestra sobre lo que tengas, y un port a Windows del checker de schemelike. Se acepta tuning también, ya que los otros brazos vienen tuneados para los modelos que corren y los perfiles y preferencias de Tacit son la superficie de tuning. Envía tus filas por un pull request o un issue con el jsonl adjunto, y tu fila entra a la tabla con tu nombre.

Metodología, el desglose por tarea y cómo se audita cada fila:
[Testing and benchmarks](https://sebsilent.github.io/Tacit/testing-and-benchmarks.html).

---

## Seguridad, privacidad y control

**Informa lo que aplica.** Un comando corre bajo el backend que elegiste o no corre; nada se degrada en silencio (`backend/sandbox.py:9-10`). En Windows el sistema base no tiene primitiva de aislamiento, así que el resultado dice llanamente que el aislamiento de sistema de archivos y de red no está activo. `tacit-micro` usa la primitiva más fuerte que el OS ofrece (bubblewrap en Linux, `sandbox-exec` en macOS); el backend `container` opt-in agrega namespace de red, bind del proyecto, `/tmp` privado, techos de recursos y límite de PID donde Docker o Podman corren.

**El timeout se cumple.** El árbol de procesos completo se mata y el drenaje tiene tope, así que un timeout devuelve en aproximadamente el tiempo que nombra, incluso cuando un wrapper deja nietos sosteniendo la cañería.

**Cada decisión está en un archivo que puedes leer.** Llamadas de herramienta, veredictos de sandbox, inyecciones de memoria y aprobaciones de aprendizaje se agregan a `~/.tacit/audit.jsonl`, con credenciales enmascaradas a cualquier profundidad. Nada se edita ni se borra; *clear* rota el archivo y registra la rotación.

**Apagado salvo que digas lo contrario:** control de versiones para el agente, plugins, servidores de herramientas externas, memoria, sandbox, aprendizaje y el techo de tokens por turno. Los servidores MCP nuevos arrancan deshabilitados; las herramientas que parecen destructivas preguntan primero. Tacit no instala nada por su cuenta.

**En la red.** Sin telemetría, sin analítica, sin rastreo. Las llamadas salientes son el proveedor que configuraste, la chequeo de actualización opcional, el panel de GitHub, las herramientas `fetch` y `browser` cuando se piden, y los servidores MCP que agregaste. `TACIT_HOST` es tuyo; no hay sistema de login, así que ponelo vos.

[Isolation and audit](https://sebsilent.github.io/Tacit/isolation-and-audit.html) ·
[Data and privacy](https://sebsilent.github.io/Tacit/data-and-privacy.html)

---

## Documentación

El README dice qué es Tacit y cuánto cuesta. El sitio dice cómo funciona, dónde vive cada setting y qué línea de código lo decide; un test abre cada cita. Empieza por
[la documentación](https://sebsilent.github.io/Tacit/), o saltá a
[Install](https://sebsilent.github.io/Tacit/install.html),
[Configuration](https://sebsilent.github.io/Tacit/configuration.html),
[Tools](https://sebsilent.github.io/Tacit/tools.html),
[Architecture](https://sebsilent.github.io/Tacit/architecture.html).

Cada nombre `TACIT_*` de este README se lee del ambiente por nombre en `backend/config.py`; un nombre que no está en esa tabla no es un setting. Cuando una variable duplica algo que **Settings** puede fijar, gana el ambiente y la interfaz lo dice.

---

## Contribuir y testear

```sh
python -m unittest discover -s tests -t .
python scripts/check_prose.py
```

La suite corre offline: sin red, sin modelo real, sin daemon de contenedores, sin runner de benchmark, y Tacit no instala ninguno. El número es el que reporta la suite, no uno mantenido a mano. Los archivos que cuidan la arquitectura en lugar de una funcionalidad son `test_turn_worker.py`, `test_session_isolation.py`, `test_isolation.py`, `test_engine.py`, `test_docs.py`, `test_frontend_weight.py` y `test_claims.py`, que fuerza cada comportamiento que este README afirma, incluido el bucle del agente de punta a punta.

Dos reglas son ejecutables y no editoriales: la documentación es una especificación (cada cita `path:line` tiene que apuntar a una línea real no vacía), y la prosa tiene una lista negra (sin em dashes, sin adjetivos vacíos, sin arranques de carraspeo). Si no puedes señalar la línea, no escribes la frase.

[CONTRIBUTING.md](CONTRIBUTING.md) cubre la estructura y las reglas de la casa.

---

## Estado y límites conocidos

**Funcionando y cubierto por tests:** turnos de agente contra cualquier endpoint compatible con OpenAI, subagentes, modo plan, skills, compactación, procesos en segundo plano, snapshots con restore, la terminal, proveedores, sesiones, contabilidad de tokens, perfiles de capacidad, aislamiento de sesión, el turn worker matable, MCP con activación diferida, plugins, aislamiento, memoria con presupuesto, aprendizaje con aprobación previa, el Assistant por sesión, y Brain Surgeon (la transcripción de cable, visible y editable).

**Lo que no está terminado:**

- **Windows no tiene primitiva de aislamiento.** El timeout más el reporte de cambios es todo lo que se fuerza.
- **Los conteos de tokens son estimaciones sin `tiktoken`.** Las cifras se marcan con `~` cuando son estimaciones.
- **El timeout de shell por defecto es 180 segundos.** Baja `TACIT_SHELL_TIMEOUT` para fallar más rápido.
- **El aislamiento en contenedores necesita un runtime que instalás vos**, chequeado a mano y no con un test incluido.
- **La recuperación es sólo por palabra clave**, y la franja de tarea es de sólo lectura.
- **Los breakpoints de caché de Anthropic cubren sólo el prefijo estable y el último mensaje.**
- **No hay releases.** La rama por defecto es el producto, y por eso existe el actualizador.

---

## Licencia

MIT. Ver [LICENSE](LICENSE).

---


---

Si esto te sirve, puedes apoyarlo en Ko-fi: https://ko-fi.com/sebsilent

[![ko-fi](https://img.shields.io/badge/Ko--fi-support-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/sebsilent)
