#!/usr/bin/env python3
"""Backup de carpetas, un .tar SIN compresión por carpeta, con restauración y programación.

Uso:  python3 backup_carpetas.py
"""
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

try:
    import readline  # permite autocompletar rutas con TAB
    import glob

    def _completar(texto, estado):
        # completa solo la última ruta de la línea
        corte = max(texto.rfind(" /"), texto.rfind(" ~")) + 1
        previo, actual = texto[:corte], texto[corte:]
        opciones = glob.glob(glob.escape(os.path.expanduser(actual)) + "*")
        opciones = [previo + o + ("/" if os.path.isdir(o) else "") for o in opciones]
        return opciones[estado] if estado < len(opciones) else None

    readline.set_completer_delims("\n")
    readline.set_completer(_completar)
    readline.parse_and_bind("tab: complete")
except ImportError:
    pass

SCRIPT = Path(__file__).resolve()
CONFIG = SCRIPT.with_suffix(".json")  # junto al .py
PREFIJO = "backup_"


# ---------------------------------------------------------------- configuración
def abreviar(ruta):
    """/home/usuario/Fotos -> ~/Fotos, para que sirva tras reinstalar con otro usuario."""
    casa = str(Path.home())
    if ruta == casa or ruta.startswith(casa + os.sep):
        return "~" + ruta[len(casa):]
    return ruta


def expandir(ruta):
    if ruta == "~" or ruta.startswith("~" + os.sep):
        return str(Path.home()) + ruta[1:]
    return ruta


def cargar():
    cfg = {"activas": [], "quitadas": [], "destino": "~/Backups", "mantener": 1}
    if CONFIG.exists():
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            sys.exit(f"El archivo de configuración está dañado: {CONFIG}")
    cfg.pop("conservar", None)  # ajuste de versiones anteriores
    for clave in ("activas", "quitadas"):
        cfg[clave] = [expandir(c) for c in cfg[clave]]
    cfg["destino"] = expandir(cfg["destino"])
    # copia ejecutada desde la carpeta de backups (p. ej. el disco se montó en otra ruta)
    if not os.path.isdir(cfg["destino"]) and any(SCRIPT.parent.glob(f"{PREFIJO}*.tar")):
        cfg["destino"] = str(SCRIPT.parent)
    return cfg


def guardar(cfg):
    datos = dict(cfg, destino=abreviar(cfg["destino"]))
    for clave in ("activas", "quitadas"):
        datos[clave] = [abreviar(c) for c in cfg[clave]]
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(datos, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(CONFIG)


# ---------------------------------------------------------------- utilidades
def tamano(n):
    for u in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TiB"


class Progreso:
    """Barra de progreso por bytes. No dibuja nada si la salida no es una terminal."""

    def __init__(self, titulo, total):
        self.titulo, self.total, self.hecho = titulo, max(total, 1), 0
        self.inicio = self.ultimo = time.monotonic()
        self.visible = sys.stdout.isatty()

    def avanzar(self, n):
        self.hecho += n
        if time.monotonic() - self.ultimo >= 0.1:
            self.dibujar()

    def dibujar(self):
        if not self.visible:
            return
        self.ultimo = time.monotonic()
        parte = min(self.hecho / self.total, 1)
        velocidad = self.hecho / max(self.ultimo - self.inicio, 0.001)
        ancho = max(10, min(30, shutil.get_terminal_size().columns - 50))
        lleno = int(ancho * parte)
        linea = (f"{self.titulo} [{'█' * lleno}{'░' * (ancho - lleno)}] {parte:4.0%} "
                 f"{tamano(min(self.hecho, self.total))}  {tamano(velocidad)}/s")
        print("\r\033[K" + linea[:shutil.get_terminal_size().columns - 1], end="", flush=True)

    def terminar(self):
        self.hecho = self.total
        self.dibujar()
        if self.visible:
            print()


class Contador:
    """Envuelve un archivo y avisa al progreso de cada lectura."""

    def __init__(self, archivo, progreso):
        self.archivo, self.progreso = archivo, progreso

    def read(self, n=-1):
        datos = self.archivo.read(n)
        if self.progreso:
            self.progreso.avanzar(len(datos))
        return datos

    def __getattr__(self, nombre):
        return getattr(self.archivo, nombre)


class TarConProgreso(tarfile.TarFile):
    progreso = None

    def addfile(self, tarinfo, fileobj=None):
        if fileobj is not None:
            fileobj = Contador(fileobj, self.progreso)
        super().addfile(tarinfo, fileobj)


def dentro_de(ruta, base):
    return ruta == base or base in ruta.parents


def elegir(opciones, titulo, permitir_todas=True):
    """Devuelve los índices elegidos. Acepta '1,3', '2-4' o 't' (todas)."""
    if not opciones:
        print("No hay nada que mostrar.")
        return []
    print(f"\n{titulo}")
    for i, texto in enumerate(opciones, 1):
        print(f"  {i}) {texto}")
    extra = ", t = todas" if permitir_todas else ""
    resp = input(f"Elige (ej. 1,3 o 2-4{extra}; Enter cancela): ").strip().lower()
    if not resp:
        return []
    if resp == "t" and permitir_todas:
        return list(range(len(opciones)))
    elegidos = set()
    try:
        for parte in resp.split(","):
            a, _, b = parte.partition("-")
            elegidos.update(range(int(a) - 1, int(b or a)))
    except ValueError:
        print("Entrada no válida.")
        return []
    return sorted(i for i in elegidos if 0 <= i < len(opciones))


def confirmar(pregunta):
    return input(f"{pregunta} [s/N]: ").strip().lower() in ("s", "si", "sí")


# ---------------------------------------------------------------- ubicaciones
def listar(cfg):
    print("\nCarpetas ACTIVAS:")
    for c in cfg["activas"]:
        print(f"  • {c}" + ("" if os.path.isdir(c) else "   (¡no existe!)"))
    if not cfg["activas"]:
        print("  (ninguna)")
    print("Carpetas QUITADAS:")
    for c in cfg["quitadas"]:
        print(f"  • {c}")
    if not cfg["quitadas"]:
        print("  (ninguna)")
    print(f"Destino de los backups: {cfg['destino']}")
    print(f"Backups a mantener: {cfg['mantener'] or 'todos'}")
    print(f"Archivo de configuración: {CONFIG}")


def dentro_del_destino(ruta, destino):
    # si el destino es la home misma, sus subcarpetas sí se pueden respaldar
    return ruta == destino or (destino != Path.home().resolve() and dentro_de(ruta, destino))


def elegir_destino(cfg):
    resp = input(f"¿Dónde guardar los backups? [Enter = {cfg['destino']}]: ").strip().strip("'\"")
    if not resp:
        return True
    ruta = Path(os.path.expandvars(resp)).expanduser().resolve()
    if any(dentro_del_destino(Path(c), ruta) for c in cfg["activas"]):
        print("Esa es (o contiene) una carpeta que respaldas; elige otra.")
        return False
    try:
        ruta.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"No se puede usar esa carpeta: {e}")
        return False
    if not os.access(ruta, os.W_OK):
        print("No tienes permiso para escribir ahí.")
        return False
    cfg["destino"] = str(ruta)
    guardar(cfg)
    print(f"Los backups se guardarán en: {ruta}")
    return True


def agregar_ruta(cfg, texto):
    texto = texto.strip().strip("'\"")  # por si se arrastra la carpeta a la terminal
    if not texto:
        return
    ruta = Path(os.path.expandvars(texto)).expanduser().resolve()
    if not ruta.is_dir():
        print(f"No es una carpeta: {ruta}")
        return
    if ruta == Path("/"):
        print("No se puede agregar / completo.")
        return
    if dentro_del_destino(ruta, Path(cfg["destino"]).resolve()):
        print("Esa carpeta está dentro del destino de los backups.")
        return
    for otra in map(Path, cfg["activas"]):
        if dentro_de(ruta, otra) or dentro_de(otra, ruta):
            print(f"Se solapa con una carpeta ya agregada: {otra}")
            return
    cfg["activas"].append(str(ruta))
    if str(ruta) in cfg["quitadas"]:
        cfg["quitadas"].remove(str(ruta))
    guardar(cfg)
    print(f"Agregada: {ruta}")


def separar_rutas(linea):
    """Varias rutas en una línea, con o sin comillas, separadas por espacios."""
    if os.path.isdir(os.path.expanduser(linea)):  # una sola ruta, aunque tenga espacios
        return [linea]
    try:
        return shlex.split(linea)
    except ValueError:  # comillas sin cerrar
        return [linea]


def agregar(cfg):
    print("Arrastra o pega una o varias carpetas separadas por espacios (TAB autocompleta).\n"
          "Línea vacía para terminar.")
    while True:
        linea = input("Carpeta: ").strip()
        if not linea:
            break
        for ruta in separar_rutas(linea):
            agregar_ruta(cfg, ruta)


def quitar(cfg):
    for i in reversed(elegir(cfg["activas"], "¿Qué carpetas quitar?")):
        ruta = cfg["activas"].pop(i)
        if ruta not in cfg["quitadas"]:
            cfg["quitadas"].append(ruta)
        print(f"Quitada (tus archivos no se tocan): {ruta}")
    guardar(cfg)


def recuperar(cfg):
    elegidas = [cfg["quitadas"][i] for i in elegir(cfg["quitadas"], "¿Qué carpetas volver a agregar?")]
    for ruta in elegidas:
        agregar_ruta(cfg, ruta)


def ajustes(cfg):
    elegir_destino(cfg)
    n = input(f"Cuántos backups mantener por carpeta (1 = reemplazar, 0 = todos) [{cfg['mantener']}]: ").strip()
    if n.isdigit():
        cfg["mantener"] = int(n)
    guardar(cfg)


# ---------------------------------------------------------------- backup
def sha256(ruta):
    h = hashlib.sha256()
    progreso = Progreso("Verificando", os.path.getsize(ruta))
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloque)
            progreso.avanzar(len(bloque))
    progreso.terminar()
    return h.hexdigest()


def fecha_de(archivo):
    return archivo.name[-23:-4]  # AAAA-MM-DD_HH-MM-SS


def backups(cfg):
    """Todos los .tar del destino, del más antiguo al más reciente."""
    return sorted(Path(cfg["destino"]).glob(f"{PREFIJO}*.tar"), key=fecha_de)


def carpetas_de(archivo):
    """Carpetas que contiene un backup (lista vacía si no se puede leer)."""
    try:
        with tarfile.open(archivo, "r:") as tar:
            return [expandir(c) for c in json.load(tar.extractfile(tar.next()))["carpetas"]]
    except (OSError, KeyError, ValueError, TypeError, AttributeError, tarfile.TarError):
        return []


def indice_backups(cfg):
    """{carpeta: [(archivo, posición dentro del tar), ...]} con el más reciente primero."""
    indice = {}
    for archivo in reversed(backups(cfg)):
        for i, carpeta in enumerate(carpetas_de(archivo)):
            indice.setdefault(carpeta, []).append((archivo, i))
    return indice


def leer_info(archivo):
    try:
        return json.loads(Path(f"{archivo}.info").read_text())
    except (OSError, ValueError):
        return {}


def escribir_info(archivo, info):
    Path(f"{archivo}.info").write_text(json.dumps(info))


def borrar(archivo):
    archivo.unlink()
    for ext in (".sha256", ".info"):
        Path(f"{archivo}{ext}").unlink(missing_ok=True)
    print(f"Borrado backup antiguo: {archivo.name}")


def analizar(ruta, excluir):
    """Tamaño y 'firma' de una carpeta. Si la firma no cambia, no hubo cambios."""
    total, firma = 0, hashlib.sha256()
    for raiz, dirs, archivos in os.walk(ruta):
        dirs[:] = sorted(d for d in dirs if Path(raiz, d) != excluir)
        for nombre in dirs + sorted(archivos):
            completo = os.path.join(raiz, nombre)
            try:
                st = os.lstat(completo)
            except OSError:
                continue
            es_dir = nombre in dirs
            if not es_dir:
                total += st.st_size
            datos = f"{completo}\0{st.st_mode}\0{0 if es_dir else st.st_size}\0{st.st_mtime_ns}\n"
            firma.update(datos.encode("utf-8", "surrogateescape"))
    return total, firma.hexdigest()


def anadir(tar, origen, nombre, excluir, omitidos):
    """Añade una entrada y, si es carpeta, todo su contenido."""
    if Path(origen) == excluir:
        return
    hijos = []
    try:
        es_dir = os.path.isdir(origen) and not os.path.islink(origen)
        if es_dir:
            hijos = sorted(os.listdir(origen))
        tar.add(origen, arcname=nombre, recursive=False)
    except (PermissionError, FileNotFoundError) as e:
        omitidos.append(f"{origen}: {e.strerror}")
        return
    for h in hijos:
        anadir(tar, os.path.join(origen, h), f"{nombre}/{h}", excluir, omitidos)


def nombre_tar(carpeta):
    """Nombre legible y único: hay carpetas distintas que se llaman igual."""
    base = re.sub(r"[^\w.-]+", "-", Path(carpeta).name).strip(".-") or "carpeta"
    clave = hashlib.sha256(abreviar(carpeta).encode("utf-8", "surrogateescape")).hexdigest()[:6]
    return f"{PREFIJO}{base[:60]}-{clave}_{time.strftime('%Y-%m-%d_%H-%M-%S')}.tar"


def respaldar(cfg, carpeta, destino, anteriores):
    """Crea el .tar de una carpeta. Devuelve 'ok', 'igual', 'aviso' o 'error'."""
    print(f"\n» {carpeta}")
    total, firma = analizar(carpeta, destino)
    info_previa = leer_info(anteriores[0][0]) if anteriores else {}
    if info_previa.get("firma") == firma and info_previa.get("completo"):
        print("  Sin cambios desde el último backup; no se repite.")
        return "igual"

    libre = shutil.disk_usage(destino).free
    if total > libre:
        propios = [a for a, _ in anteriores if len(carpetas_de(a)) == 1]
        cabe = total <= libre + sum(a.stat().st_size for a in propios)
        print(f"  No hay espacio: pesa {tamano(total)} y quedan {tamano(libre)}.")
        if not (propios and cabe and sys.stdin.isatty()):
            return "error"
        print("  Cabe si borro ANTES sus backups anteriores. Si el nuevo falla, te quedas sin ellos.")
        if not confirmar("  ¿Borrarlos ahora?"):
            return "error"
        for a in propios:
            borrar(a)
        anteriores = [x for x in anteriores if x[0] not in propios]

    final = destino / nombre_tar(carpeta)
    while final.exists():
        time.sleep(1)
        final = destino / nombre_tar(carpeta)
    parcial = final.with_suffix(".tar.part")
    omitidos = []
    try:
        progreso = Progreso("  Guardando", total)
        with TarConProgreso.open(parcial, "w", format=tarfile.PAX_FORMAT) as tar:  # "w" = sin compresión
            datos = json.dumps({"carpetas": [abreviar(carpeta)]}).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mtime = len(datos), int(time.time())
            tar.addfile(info, io.BytesIO(datos))
            tar.progreso = progreso
            anadir(tar, carpeta, "datos/0", destino, omitidos)
            progreso.terminar()
        parcial.replace(final)
        Path(f"{final}.sha256").write_text(f"{sha256(final)}  {final.name}\n")
    except BaseException as e:
        parcial.unlink(missing_ok=True)
        if isinstance(e, KeyboardInterrupt):
            raise
        print(f"\n  ERROR, backup cancelado: {e}")
        return "error"

    # "seguro" = sirve para reemplazar a los anteriores
    mayor = max((leer_info(a).get("bytes", 0) for a, _ in anteriores), default=0)
    encogido = total < mayor / 2
    escribir_info(final, {"firma": firma, "bytes": total, "completo": not omitidos,
                          "seguro": not omitidos and not encogido})
    print(f"  Creado: {final.name} ({tamano(final.stat().st_size)})")
    if omitidos:
        print(f"  ¡Atención! {len(omitidos)} elementos NO se pudieron leer:")
        for o in omitidos[:10]:
            print(f"    - {o}")
    if encogido:
        print(f"  ¡Atención! Ahora pesa menos de la mitad que antes ({tamano(total)} / {tamano(mayor)}).")
    return "aviso" if omitidos or encogido else "ok"


def reemplazar_antiguos(cfg, carpetas):
    """Borra un .tar solo si cada carpeta que contiene ya tiene suficientes backups más nuevos y seguros."""
    mantener = cfg["mantener"]
    if mantener <= 0:
        return
    indice = indice_backups(cfg)
    for carpeta in carpetas:
        lista = indice.get(carpeta, [])
        if len(lista) <= mantener:
            continue
        nuevo = lista[0][0]
        info = leer_info(nuevo)
        if info and not info.get("seguro"):
            print(f"\nEl último backup de {carpeta} tiene avisos (incompleto o mucho más pequeño).")
            if sys.stdin.isatty() and confirmar("¿Darlo por bueno y borrar los anteriores?"):
                info["seguro"] = True
                escribir_info(nuevo, info)
            else:
                print("Se conservan los anteriores.")

    def sobra(archivo):
        dentro = carpetas_de(archivo)
        return bool(dentro) and all(
            sum(1 for a, _ in indice[c] if fecha_de(a) > fecha_de(archivo)
                and leer_info(a).get("seguro")) >= mantener
            for c in dentro)

    for archivo in [a for a in backups(cfg) if sobra(a)]:
        borrar(archivo)


def copiar_programa(cfg, destino):
    """Deja el script y su .json junto a los backups, por si se reinstala el sistema."""
    if SCRIPT.parent == destino:
        return
    try:
        guardar(cfg)
        for archivo in (SCRIPT, CONFIG):
            shutil.copyfile(archivo, destino / archivo.name)
    except OSError as e:
        print(f"Aviso: no se pudo copiar el script al destino: {e}")


def hacer_backup(cfg, carpetas=None):
    """Sin 'carpetas' respalda todas las activas. Devuelve True si todo salió bien."""
    carpetas = cfg["activas"] if carpetas is None else carpetas
    if not carpetas:
        print("No hay carpetas para respaldar.")
        return False
    destino = Path(cfg["destino"]).resolve()
    destino.mkdir(parents=True, exist_ok=True)

    with open(destino / ".backup.lock", "w") as cerrojo:
        try:
            fcntl.flock(cerrojo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Ya hay un backup en marcha.")
            return False
        indice = indice_backups(cfg)
        cuenta = {"ok": 0, "igual": 0, "aviso": 0, "error": 0}
        for carpeta in carpetas:
            if not os.path.isdir(carpeta):
                print(f"\n» {carpeta}\n  No existe; se omite (sus backups se conservan).")
                cuenta["error"] += 1
                continue
            try:
                cuenta[respaldar(cfg, carpeta, destino, indice.get(carpeta, []))] += 1
            except (OSError, tarfile.TarError) as e:
                print(f"  ERROR: {e}")
                cuenta["error"] += 1
        reemplazar_antiguos(cfg, carpetas)
        copiar_programa(cfg, destino)
    resumen = (f"{cuenta['ok']} creados, {cuenta['igual']} sin cambios, "
               f"{cuenta['aviso']} con avisos, {cuenta['error']} con error")
    print(f"\nResumen: {resumen}")
    cfg["_resumen"] = resumen
    return not (cuenta["aviso"] or cuenta["error"])


def crear(cfg):
    sel = elegir(cfg["activas"], "¿Qué carpetas respaldar?")
    if sel and elegir_destino(cfg):
        hacer_backup(cfg, [cfg["activas"][i] for i in sel])


# ---------------------------------------------------------------- programación
UNIDADES = Path.home() / ".config" / "systemd" / "user"
NOMBRE = "backup-carpetas"


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args]).returncode == 0


def pedir_numero(texto, minimo, maximo, defecto):
    resp = input(f"{texto} [{defecto}]: ").strip() or str(defecto)
    if resp.isdigit() and minimo <= int(resp) <= maximo:
        return int(resp)
    print(f"Debe ser un número entre {minimo} y {maximo}.")
    return None


def pedir_hora():
    resp = input("¿A qué hora? (HH:MM) [20:00]: ").strip() or "20:00"
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", resp)
    if m:
        return f"{int(m[1]):02d}:{m[2]}:00"
    print("Hora no válida.")
    return None


def calendario():
    """Pregunta la frecuencia y devuelve la expresión OnCalendar de systemd."""
    print("\n  1) Cada X horas\n  2) Diario\n  3) Semanal\n  4) Mensual")
    op = input("Frecuencia: ").strip()
    if op == "1":
        n = pedir_numero("¿Cada cuántas horas? (1-23)", 1, 23, 6)
        return n and f"*-*-* 0/{n}:00:00"
    if op not in ("2", "3", "4"):
        return None
    prefijo = "*-*-*"
    if op == "3":
        dias = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        n = pedir_numero("Día (1 = lunes ... 7 = domingo)", 1, 7, 7)
        if not n:
            return None
        prefijo = f"{dias[n - 1]} *-*-*"
    if op == "4":
        n = pedir_numero("Día del mes (1-28)", 1, 28, 1)
        if not n:
            return None
        prefijo = f"*-*-{n:02d}"
    hora = pedir_hora()
    return hora and f"{prefijo} {hora}"


def entrecomillar(texto):
    texto = texto.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{texto}"'


def programar(cfg):
    if not shutil.which("systemctl"):
        print("Este sistema no usa systemd; no puedo programarlo.")
        return
    timer = UNIDADES / f"{NOMBRE}.timer"
    print("\n  1) Activar o cambiar la programación\n  2) Ver estado y próxima ejecución"
          "\n  3) Ver registro de los últimos backups\n  4) Desactivar")
    op = input("Opción: ").strip()
    if op == "1":
        cuando = calendario()
        if not cuando:
            return
        UNIDADES.mkdir(parents=True, exist_ok=True)
        (UNIDADES / f"{NOMBRE}.service").write_text(
            "[Unit]\nDescription=Backup de carpetas\n\n[Service]\nType=oneshot\nNice=10\n"
            "IOSchedulingClass=idle\n"
            f"ExecStart={entrecomillar(sys.executable)} {entrecomillar(str(SCRIPT))} --auto\n")
        timer.write_text(
            f"[Unit]\nDescription=Programación del backup de carpetas\n\n[Timer]\nOnCalendar={cuando}\n"
            "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")
        if (systemctl("daemon-reload") and systemctl("enable", f"{NOMBRE}.timer")
                and systemctl("restart", f"{NOMBRE}.timer")):
            print(f"Programado: {cuando}")
            print("Si el equipo está apagado a esa hora, se hace al volver a iniciar sesión.")
        else:
            print("No se pudo activar el temporizador.")
    elif op == "2":
        systemctl("list-timers", "--all", f"{NOMBRE}.timer", "--no-pager")
    elif op == "3":
        subprocess.run(["journalctl", "--user", "-u", f"{NOMBRE}.service", "-n", "40", "--no-pager"])
    elif op == "4":
        systemctl("disable", "--now", f"{NOMBRE}.timer")
        timer.unlink(missing_ok=True)
        (UNIDADES / f"{NOMBRE}.service").unlink(missing_ok=True)
        systemctl("daemon-reload")
        print("Programación desactivada.")


def notificar(texto, urgente=False):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-u", "critical" if urgente else "normal",
                        "Backup de carpetas", texto])


def automatico(cfg):
    """Lo ejecuta el temporizador de systemd."""
    # no crear el destino: si es un disco sin montar, acabaría en el disco del sistema
    if not os.path.isdir(cfg["destino"]):
        notificar(f"No se encuentra el destino: {cfg['destino']}", urgente=True)
        print(f"No se encuentra el destino: {cfg['destino']}")
        return False
    ok = hacer_backup(cfg)
    notificar(cfg.get("_resumen", "No se pudo hacer el backup"), urgente=not ok)
    return ok


# ---------------------------------------------------------------- restauración
def elegir_backup(cfg):
    lista = backups(cfg)[::-1]
    textos = [f"{b.name}  ({tamano(b.stat().st_size)})" for b in lista]
    return [lista[i] for i in elegir(textos, "¿Qué backups verificar?")]


def comprobar(archivo):
    suma = Path(f"{archivo}.sha256")
    print(f"\n{archivo.name}")
    if not suma.exists():
        print("  No hay archivo .sha256 para comprobarlo.")
        return False
    ok = suma.read_text().split()[0] == sha256(archivo)
    print("  Correcto." if ok else "  ¡DAÑADO! La suma no coincide.")
    return ok


def verificar(cfg):
    for archivo in elegir_backup(cfg):
        comprobar(archivo)


def miembros(tar, indice, nombre, destino):
    base = f"datos/{indice}"

    def renombrar(ruta):
        return nombre + ruta[len(base):]

    for m in tar.getmembers():
        if m.name != base and not m.name.startswith(base + "/"):
            continue
        cambios = {"name": renombrar(m.name)}
        if m.islnk():
            cambios["linkname"] = renombrar(m.linkname)
        nuevo = m.replace(**cambios, deep=False)
        final = destino / nuevo.name
        # reemplazar lo que haya (también archivos de solo lectura, p. ej. .git)
        if nuevo.name != nombre and ".." not in Path(nuevo.name).parts \
                and dentro_de(final.parent.resolve(), destino.resolve()):
            if final.is_symlink() or (final.exists() and not final.is_dir()):
                final.unlink()
            elif final.is_dir() and not m.isdir():
                # hay una carpeta donde va un archivo: se aparta, no se borra
                final.rename(final.with_name(f"{final.name}.antes-{time.strftime('%Y%m%d-%H%M%S')}"))
        elif nuevo.name == nombre and final.is_file():
            final.unlink()
        yield nuevo


def restaurar_una(archivo, i, original):
    with open(archivo, "rb") as crudo, tarfile.open(fileobj=Contador(crudo, None), mode="r:") as tar:
        if not original.is_absolute() or original == Path("/"):
            raise ValueError("ruta no válida en el manifiesto")
        original = original.resolve()  # si ahora es un enlace, se restaura en su destino real
        base = f"datos/{i}"
        total = sum(m.size for m in tar.getmembers()
                    if m.name == base or m.name.startswith(base + "/"))
        original.parent.mkdir(parents=True, exist_ok=True)
        tar.fileobj.progreso = progreso = Progreso("  Extrayendo", total)
        tar.extractall(original.parent, members=miembros(tar, i, original.name, original.parent),
                       filter="tar")
        progreso.terminar()


def elegir_origen(cfg):
    """Pregunta de dónde restaurar. Devuelve la carpeta con los .tar, o None."""
    guardada = Path(cfg["destino"])
    cuantos = len(backups(cfg))
    estado = f"{cuantos} backups" if cuantos else ("sin backups" if guardada.is_dir() else "no existe")
    print(f"\n¿Dónde están los backups?\n  1) Ubicación guardada: {guardada}  ({estado})"
          "\n  2) Otra ubicación (escribir o arrastrar la carpeta)")
    op = input("Opción (Enter cancela): ").strip()
    if op == "1":
        if not cuantos:
            print("Ahí no hay backups; vuelve a entrar y usa la opción 2.")
            return None
        return guardada
    if op != "2":
        return None
    texto = input("Carpeta de los backups: ").strip().strip("'\"")
    if not texto:
        return None
    ruta = Path(os.path.expandvars(texto)).expanduser().resolve()
    if ruta.is_file():  # arrastraron un .tar: se usa su carpeta
        ruta = ruta.parent
    if not any(ruta.glob(f"{PREFIJO}*.tar")):
        print(f"No hay backups en: {ruta}")
        return None
    if not any(dentro_del_destino(Path(c), ruta) for c in cfg["activas"]):
        cfg["destino"] = str(ruta)
        guardar(cfg)
        print(f"Nueva ubicación guardada: {ruta}")
    return ruta


def restaurar(cfg):
    origen = elegir_origen(cfg)
    if not origen:
        return
    indice = indice_backups(dict(cfg, destino=str(origen)))
    carpetas = sorted(indice)
    if not carpetas:
        print("Esos .tar no fueron creados por este script.")
        return
    textos = [f"{c}  (último: {fecha_de(indice[c][0][0]).replace('_', ' ')})" for c in carpetas]
    sel = elegir(textos, "¿Qué carpetas restaurar? (reemplaza los archivos existentes)")
    if not sel:
        return
    elegidas = [(c, indice[c][0]) for c in (carpetas[i] for i in sel)]
    carpeta, _ = elegidas[0]
    if len(elegidas) == 1 and len(indice[carpeta]) > 1:
        v = elegir([a.name for a, _ in indice[carpeta]], "¿Qué versión? (la 1 es la más reciente)",
                   permitir_todas=False)
        if not v:
            return
        elegidas = [(carpeta, indice[carpeta][v[0]])]
    for carpeta, (archivo, i) in elegidas:
        print(f"\n» {carpeta}")
        try:
            # un .tar dañado nunca debe pisar tus archivos
            if Path(f"{archivo}.sha256").exists() and not comprobar(archivo):
                continue
            restaurar_una(archivo, i, Path(carpeta))
            print("  Hecho.")
            # recupera la lista si se perdió el .json (respeta las que quitaste)
            if carpeta not in cfg["activas"] and carpeta not in cfg["quitadas"]:
                agregar_ruta(cfg, carpeta)
        except (OSError, ValueError, tarfile.TarError) as e:
            print(f"\n  ERROR: {e}")


# ---------------------------------------------------------------- menú
def main():
    cfg = cargar()
    if "--auto" in sys.argv:  # uso interno del temporizador
        sys.exit(0 if automatico(cfg) else 1)

    acciones = {
        "1": ("Ver carpetas y ajustes", listar),
        "2": ("Agregar carpetas", agregar),
        "3": ("Quitar carpetas", quitar),
        "4": ("Recuperar carpetas quitadas", recuperar),
        "5": ("Crear backup", crear),
        "6": ("Restaurar backup", restaurar),
        "7": ("Verificar backups", verificar),
        "8": ("Elegir carpeta de backups / cuántos mantener", ajustes),
        "9": ("Programar backups automáticos", programar),
    }
    while True:
        print("\n===== BACKUP DE CARPETAS =====")
        for k, (texto, _) in acciones.items():
            print(f"  {k}) {texto}")
        print("  0) Salir")
        op = input("Opción: ").strip()
        if op == "0":
            break
        if op in acciones:
            try:
                acciones[op][1](cfg)
            except (OSError, tarfile.TarError) as e:
                print(f"ERROR: {e}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nSaliendo.")
