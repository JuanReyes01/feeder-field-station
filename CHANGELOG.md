# Cambios

Cada versión de la estación, en español, para quien la usa en campo. Las notas
de cada release en GitHub salen de aquí (packaging/release_notes.py): la
sección se llama con el número de versión, sin la "v" y sin "-rc".

## 0.2.0

- La estación se instala como una aplicación: instalador para Windows (menú
  Inicio, escritorio, desinstalador) y para Linux (menú de aplicaciones), o
  versión portable que se abre sin instalar.
- Avisa cuando hay una versión nueva. La instalada se actualiza con un clic;
  la portable ofrece descargar el archivo nuevo. Los datos se quedan.
- Estación › Gateway: elegir el puerto de la gateway, que se prueba al momento
  y se recuerda. Sin elegir ("Automático"), usa el único puerto USB que haya;
  con varias placas conectadas, el puerto por el que ya oyó a la gateway.
- Interfaz nueva: Inicio, cada trampa (preparar, control, configuración,
  lista de interés, visitas, bitácora), individuos, visitas, capturas y
  bitácora en vivo.
- Biomark en toda la interfaz y en las exportaciones, con 12 cifras después
  del guion bajo como en la base del CICG: los tags 901 se ven como
  `901_021000242715`, no `901_21000242715`.
- Individuos: importar la lista del CICG (Excel o CSV), agregar a mano,
  marcar de interés en todas las trampas o en algunas. Los tags que no son de
  nadie quedan como "lectura desconocida".
- Marcar de interés por filtros: especie, día de captura (marcaje o
  recaptura, de la lista del CICG), estado o búsqueda; o pegando varios
  biomark o anillos. Se marca en todas las trampas o en una, avisando antes si
  una trampa pasaría de 832.
- Cada individuo muestra si su trampa ya lo tiene, si se le está enviando o si
  lo recibe al conectarse. Una lectura desconocida se marca de interés en un
  paso.
- Importa la base de individuos del CICG (CICG_Individuals_database.xlsx): toma
  la hoja de capturas, el código CICG, el anillo (Ring), proyecto y localidad de
  cada captura, y cuenta las recapturas escritas sin PIT. Marca los tags que el
  colibrí perdió (Other code o un PIT nuevo con el mismo código) para no gastar
  cupo de la trampa en ellos.
- Filtros nuevos: sexo, edad, proyecto, localidad y rango de fechas de captura;
  se puede marcar escribiendo el código CICG.
- Visitas agrupadas como en el análisis de las estaciones (3 s sin leer cierran la visita)
  y exportación de lecturas y visitas a CSV.
- Las trampas aparecen solas al prenderse, con el nombre que sale de su MAC.
- Cada trampa lleva el número que le pone el CICG ("Trampa 3"), en
  Preparar o en Configuración. El código de la placa (el que sale de su MAC)
  se sigue viendo al lado y no cambia; dos trampas no pueden tener el mismo
  número. Las exportaciones traen la columna numero_trampa.
- El pestillo se calibra desde la estación (Preparar, paso 3, o
  Configuración): la trampa queda suelta y sin disparar, se mueve el servo de
  a 1 o 5 grados, se marcan SUELTO y ARMADO y se guardan en la trampa. Cada
  paso espera la respuesta de la trampa y la pantalla muestra el ángulo que
  ella confirmó. La estación recuerda los últimos ángulos de cada trampa y
  los ofrece si la trampa los perdió. Necesita el firmware de la trampa del
  5 de diciembre o más nuevo; la calibración por USB sigue funcionando.
- La trampa queda siempre armada: "Disparar (prueba)" suelta y rearma sin
  registrar captura; "Soltar para mantenimiento" la deja suelta.
- Al responder una captura ("Capturado" o "Sin colibrí") la trampa vuelve a
  aceptar ese mismo tag.
- Las listas de más de 26 individuos ahora sí llegan a la trampa: iban en
  partes de 27 que la gateway no podía reenviar y botaba sin avisar. Ahora van
  de a 26.
- Cada trampa admite hasta 832 individuos de interés (antes 78). Una lista
  larga se envía de a dos partes por segundo: la de 832 tarda unos 16 s.
  Necesita el firmware de la trampa del 7 de diciembre o más nuevo; una
  trampa con firmware viejo rechaza las listas de más de 130.
- Pausar ya no suelta la trampa: una trampa en pausa sigue armada, con el
  servo quieto, y registra visitas, pero no se dispara con su lista. "Pausar
  todas" / "Reanudar todas" en el menú, y "Pausar" / "Reanudar" en cada
  trampa. Lo que se muestra es lo que la trampa reporta.
- Pausa automática diaria (Estación, por defecto 17:00): cada trampa se pausa
  sola a esa hora aunque la estación esté apagada. Si se reanuda después de
  esa hora, sigue capturando hasta el día siguiente.
- Reanudación por horario, opcional: una hora a la que la estación reanuda
  todas las trampas en pausa ("Reanudarlas solas cada día", en hora local de
  la estación; por ejemplo, pausa a las 19:00 y reanudar a las 05:00 mientras
  los investigadores duermen). Una vez al día: una trampa que se pause a mano
  después queda en pausa hasta el día siguiente. Si la estación está apagada
  a esa hora, reanuda al abrirla, si todavía no es la hora de pausa; una
  trampa sin señal que no recibió la orden no se reanuda pasada la hora de
  pausa. Sin esa hora, reanudar es a mano.
- "Cerrar la trampa" en todas las pestañas de cada trampa: la suelta a mano,
  también en pausa, y queda como captura para responder, a nombre del tag que
  leyó en los últimos 10 s si hubo uno. Si la trampa no estaba armada dice por
  qué y no se mueve nada.
- "Desarmar para mantenimiento" se llama ahora "Soltar para mantenimiento" y
  pide confirmación.
- Para quien viene de la 0.2.0-rc11: "Desactivar todas" y "Activar todas" ya
  no existen. Ahora son "Pausar todas" y "Reanudar todas", que dejan las
  trampas armadas y solo apagan el disparo. Solo aparecen cuando alguna
  trampa tiene el firmware del 7 de diciembre o más nuevo: a una trampa con
  firmware anterior no se le toca la captura hasta actualizarla. Para dejar
  suelta una trampa, "Soltar para mantenimiento" en esa trampa.
- La estación ya no pide "Armar" mientras la trampa se está armando sola
  (después de calibrar, al prenderla o después de soltarse): muestra
  "Armándose…", "En calibración" o "Suelta para mantenimiento", y la trampa
  avisa apenas cambia de estado en vez de esperar al reporte de cada 5 s.
  "Armar" solo aparece cuando la trampa está suelta y no se va a armar sola.
- Una trampa que rechaza "Armar" (sin calibrar, en calibración) ya no sale
  "Con fallo": dice por qué no se armó.
- Las trampas están en el menú de la izquierda, cada una con lo que está
  haciendo (armada, en pausa, suelta, sin señal, se cerró). Con más de 8, el
  menú muestra las que necesitan atención, las fijadas en este computador y un
  buscador "Ir a una trampa" (Ctrl K) por número, código, lugar o estado. En
  la página de cada trampa, flechas a la anterior y a la siguiente. Inicio
  ordena las trampas por número, las que necesitan atención primero o por
  lugar. En el celular el menú se abre con "Menú".
- Pantalla Listas: una tabla de individuos por trampas donde cada casilla se
  marca o se quita con un toque, con la columna "Todas". Por trampa: ver solo
  su lista, copiarla a otra, reemplazarla con los seleccionados o vaciarla.
  Con varios seleccionados: agregar a, mover solo a, quitar de, quitar de
  todas. "Quitar todos de todas las trampas" deja todas las listas vacías.
  Todo pide confirmación cuando quita muchos y se puede deshacer.
- "Vaciar la lista" también en la pestaña Lista de interés de cada trampa.
- Individuos busca a quién recapturar: "Sin capturar desde" una fecha (con
  atajos de 3 meses, 6 meses y 1 año), "Nunca recapturado", y en los
  comederos "Visto en los últimos N días", "No visto desde" y "Nunca visto",
  con atajos de un clic. "Asignar a las trampas donde se vieron" marca a cada
  uno en las trampas cuya antena lo leyó en esos días. Cada individuo dice
  cuándo y en qué trampa se vio por última vez.
- Ubicación de cada trampa con historial, en Configuración: lugar,
  coordenadas (se pegan de Google Maps) y altitud opcional. "Corregir" arregla
  la ubicación actual; "Mover la trampa" abre una nueva desde una fecha. Las
  exportaciones de lecturas y visitas traen lugar, latitud, longitud y
  altitud de donde estaba la trampa ese día. El lugar que ya tenía cada
  trampa queda como su primera ubicación.
- Una trampa con firmware anterior al 7 de diciembre admite listas de hasta
  130 tags: la estación no deja pasar de ahí en esa trampa y dice por qué, en
  vez de quedarse enviándole una lista que la trampa rechaza.
- Pausa, pausa automática y cierre necesitan el firmware del 7 de diciembre
  o más nuevo; una trampa nueva o recién actualizada empieza en pausa. Una
  trampa con firmware viejo aparece como "Firmware anterior" y no se pausa;
  la pausa automática dice cuántas trampas no la tienen.
- Actualizar el firmware desde la estación (Estación › Firmware, o
  Configuración de cada trampa): se conecta la trampa por USB a este
  computador, la estación la reconoce sola (qué trampa es y qué firmware
  tiene) y le instala el firmware más nuevo. La memoria de la trampa
  (calibración, lista de interés, modo de captura) no se toca: se copia a un
  respaldo antes de escribir y se comprueba byte por byte después; un
  firmware que la movería no se instala. La gateway se actualiza igual, desde
  la misma pantalla: la estación suelta su puerto mientras tanto.
- El firmware se busca en GitHub (los releases de feeder-node-firmware, con
  versión propia) y queda guardado en la carpeta de la estación, así que
  sirve sin internet; también se puede dar un .zip a mano. Un firmware que
  necesita una estación más nueva no se ofrece: se avisa.
- El firmware de trampa nunca se instala en la gateway, ni el de gateway en
  una trampa. Cada placa conectada dice qué es: por su firmware (desde esta
  versión), porque la estación ya la actualizó como gateway, o porque su
  memoria tiene datos de trampa. Una placa que no dice nada pide
  confirmación. La estación también recuerda el puerto USB de la gateway
  aunque se caiga la conexión, y si no sabe cuál es, no reconoce ninguna
  placa sola: reconocer reinicia la placa un momento.
- La lista de interés ya no se queda en "Enviando a la trampa…": cada lista
  nueva lleva un número que la trampa no ha visto, y si la trampa sigue
  reportando sin confirmarla, se reenvía con otro número, nunca antes de 60 s
  desde el primer envío (antes cambiaba cada 5 s y gastaba aire de radio). Se
  reintenta al menos cada 30 s.
- Enviar una lista ya no cancela un Armar ni deja la trampa suelta después de
  "Disparar (prueba)": la lista espera y sale cuando la trampa confirma.
- Aviso de captura con sonido: una campana suena en la estación cada 6 s hasta
  que respondes la captura, con notificación del sistema y "¡Captura!" en el
  título de la pestaña. Se activa una vez con "Sonido de captura" en el menú
  (el navegador exige un clic) y queda recordado en ese computador.
- Individuos muestra primero un resumen de los que coinciden con los filtros:
  cifras, gráficas por especie, sexo, edad, localidad, proyecto y mes de la
  última captura, y cómo quedaría cada trampa al marcarlos. Un clic en una
  barra filtra por ella. La lista de individuos, las lecturas desconocidas y
  el formulario para agregar se abren solo cuando se piden.
- Visitas muestra primero cifras (visitas, individuos, lecturas, duración
  mediana, lecturas desconocidas, hora dudosa) y gráficas por hora del día, por
  día, por especie, por trampa y los individuos con más visitas, calculadas
  sobre todo el periodo. La tabla visita por visita se abre cuando se pide.
  Nuevo periodo: últimos 30 días.
- La página de cada individuo junta todos los tags que ha llevado y muestra:
  cuándo fue marcado, su última captura, cuántas recapturas tiene, la primera
  y la última vez que una trampa lo leyó, la variación de cada medida entre
  capturas (primera, última, cambio, rango, mediana, desviación estándar, CV y
  una gráfica) resaltando los valores que se alejan de su mediana más que un
  umbral que se ajusta, y cada captura con todo su registro: medidas, muda,
  horas, método, quién lo marcó y lo midió, muestra y fotos.
- La importación de la base del CICG guarda ahora todas las columnas de cada
  captura. Hay que volver a importar el Excel una vez para traer las medidas.
- En Visitas, el individuo de cada visita abre su página (también en la
  pestaña Visitas de cada trampa).
- Individuos ordena su resumen por relevancia: especie, tiempo sin recapturar,
  proyecto, localidad, y sexo y edad. "Tiempo sin recapturar" (menos de 3
  meses, 3 a 6, 6 a 12, 1 a 2 años, más de 2) reemplaza la gráfica por mes y
  también es un filtro. Las barras van de mayor a menor, con "Desconocido" y
  "Sin especie" al final. Cómo quedarían las listas de las trampas se ve junto
  al botón de marcar.
- Visitas muestra tres cifras (visitas, individuos, lecturas desconocidas) y
  una nota con las lecturas, la duración y la hora sin confirmar; las gráficas
  van por hora, por especie y los individuos con más visitas; "por día" solo
  con periodos de 7 días o más.
- Un individuo es su código CICG: los tags que ha llevado (el que lleva y los
  que perdió) cuentan como un solo individuo. Individuos muestra una fila por
  colibrí y cuenta colibríes; los filtros de proyecto, localidad y fechas miran
  todas sus capturas, con cualquier tag. Su página se abre por código
  (`#/individuo/CICG_184`) y marcarlo de interés siempre marca el tag que lleva
  ahora. Visitas, Capturas, Bitácora y el aviso de captura lo nombran por su
  código; una lectura de un tag perdido dice "tag perdido de CICG_…".
- Las exportaciones de lecturas y visitas traen `codigo_cicg` y `tag_en_uso`.
- La importación avisa cuando un código tiene dos tags en uso a la vez; la
  estación los marca los dos.
- Página Estación (abajo en el menú): gateway, sonido de captura y
  notificaciones, datos (importar la base del CICG, exportar, respaldo
  completo), reloj y qué hacer si no está confirmado, versión con "Buscar
  actualizaciones", y el umbral de las medidas.
- El menú lleva arriba el control de las trampas: "Pausar todas" actúa al
  instante y "Reanudar todas" pregunta antes. El sonido de captura es un
  interruptor y el estado de la gateway y de las trampas se ve abajo.
- Botones con una sola regla: botón para hacer algo, enlace para ir a otra
  página; un solo botón verde por pantalla; rojo solo para soltar una trampa o
  quitar individuos. Pestañas en cada trampa, selector de periodo y de eventos,
  ruta "Inicio › Trampa" en vez de "Volver a…". El resultado de cada acción
  aparece abajo de la pantalla, y marcar o quitar se puede deshacer.
- La configuración de una trampa deja cambiar su tipo (con pestillo o solo
  lector) y volver a prepararla. La lista de interés de una trampa muestra cada
  colibrí una vez, con su estado, "Quitar" y un buscador para agregar.
- En Inicio, el nombre de cada trampa abre su página.
- Sexo y edad de la base del CICG se muestran en español.
- En Windows, la estación comprueba su reloj contra un servidor de hora antes
  de pasárselo a las trampas.
