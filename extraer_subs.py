#!/usr/bin/env python3
"""Extrae las pistas de subtítulos de videos con mkvextract o ffmpeg.

Funciona en Windows y Linux. Requiere Python 3.8+ y al menos una de estas
herramientas: FFmpeg (ffmpeg + ffprobe) o MKVToolNix (mkvmerge + mkvextract).

Uso:
    python extraer_subs.py
    python extraer_subs.py "/ruta/a/la/carpeta"
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

EXT_VIDEO = {".mkv", ".mp4", ".m4v", ".mov", ".webm", ".avi", ".ts", ".m2ts",
             ".mts", ".mpg", ".mpeg", ".vob", ".ogm", ".ogv", ".wmv", ".flv"}
EXT_MATROSKA = {".mkv", ".webm", ".mks"}
CARPETA_SALIDA = "subtitulos"

# Códecs de texto (los únicos que se pueden convertir a SRT sin OCR)
CODECS_TEXTO = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}

# codec_id de Matroska (mkvmerge) -> nombre de códec de ffmpeg
CODECS_MKV = {
    "S_TEXT/UTF8": "subrip", "S_TEXT/ASCII": "subrip",
    "S_TEXT/ASS": "ass", "S_ASS": "ass",
    "S_TEXT/SSA": "ssa", "S_SSA": "ssa",
    "S_TEXT/WEBVTT": "webvtt",
    "S_HDMV/PGS": "hdmv_pgs_subtitle", "S_HDMV/TEXTST": "textst",
    "S_VOBSUB": "dvd_subtitle", "S_DVBSUB": "dvb_subtitle",
    "S_TEXT/USF": "usf", "S_KATE": "kate",
}

# Extensión de salida al extraer en formato original
EXTENSIONES = {
    "subrip": "srt", "ass": "ass", "ssa": "ssa", "webvtt": "vtt",
    "mov_text": "srt", "text": "srt",  # estos se convierten a SRT
    "hdmv_pgs_subtitle": "sup",
}
# Extensiones propias de mkvextract para códecs que ffmpeg guarda como .mks
EXTENSIONES_MKVEXTRACT = {"dvd_subtitle": "sub", "textst": "textst",
                          "usf": "usf", "kate": "ogg"}
FORMATOS_FFMPEG = {"srt": "srt", "ass": "ass", "ssa": "ass", "vtt": "webvtt",
                   "sup": "sup", "mks": "matroska"}

IDIOMAS = {  # variantes -> código corto
    "spa": "es", "esp": "es", "español": "es", "espanol": "es",
    "eng": "en", "ingles": "en", "inglés": "en",
    "fre": "fr", "fra": "fr", "ger": "de", "deu": "de", "ita": "it",
    "por": "pt", "jpn": "ja", "chi": "zh", "zho": "zh", "kor": "ko",
    "rus": "ru", "ara": "ar", "dut": "nl", "nld": "nl", "pol": "pl",
    "tur": "tr", "swe": "sv", "nor": "no", "dan": "da", "fin": "fi",
    "gre": "el", "ell": "el", "heb": "he", "hin": "hi", "tha": "th",
    "vie": "vi", "ind": "id", "cze": "cs", "ces": "cs", "hun": "hu",
    "rum": "ro", "ron": "ro", "ukr": "uk", "cat": "ca", "baq": "eu",
    "eus": "eu", "glg": "gl", "may": "ms", "msa": "ms",
}


# ───────────────────────── Herramientas externas ─────────────────────────

def buscar_programa(nombre: str) -> str | None:
    """Busca un ejecutable en el PATH, junto al script y en rutas de Windows."""
    ruta = shutil.which(nombre)
    if ruta:
        return ruta
    base = Path(__file__).resolve().parent
    carpetas = [base, base / "bin"]
    if os.name == "nt":
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.environ.get(var):
                carpetas.append(Path(os.environ[var]) / "MKVToolNix")
                carpetas.append(Path(os.environ[var]) / "ffmpeg" / "bin")
        carpetas.append(Path("C:/ffmpeg/bin"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            carpetas.append(Path(local) / "Microsoft" / "WinGet" / "Links")
    exe = nombre + (".exe" if os.name == "nt" else "")
    for carpeta in carpetas:
        if (carpeta / exe).is_file():
            return str(carpeta / exe)
    return None


def ejecutar(cmd: list) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def ultimo_error(res: subprocess.CompletedProcess) -> str:
    lineas = (res.stderr.strip() or res.stdout.strip()).splitlines()
    return " | ".join(lineas[-3:]) if lineas else f"código {res.returncode}"


# ───────────────────────── Progreso ─────────────────────────

def formato_tiempo(segundos: float) -> str:
    m, s = divmod(int(segundos), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


class Barra:
    """Barra de progreso en una sola línea."""

    def __init__(self, etiqueta: str):
        self.etiqueta = etiqueta
        self.inicio = time.monotonic()
        self.fraccion = 0.0
        self.largo = 0
        self.visible = sys.stdout.isatty()
        self.mostrar(0.0)

    def mostrar(self, fraccion: float, final: bool = False) -> None:
        # Nunca retrocede, y solo llega a 100% cuando el proceso termina bien
        self.fraccion = max(self.fraccion, min(fraccion, 1.0 if final else 0.99))
        if not self.visible and not final:
            return
        pasado = time.monotonic() - self.inicio
        columnas = shutil.get_terminal_size().columns
        ancho = max(10, min(30, columnas - 50))
        llenos = int(ancho * self.fraccion)
        texto = (f"    {self.etiqueta} [{'█' * llenos}{'░' * (ancho - llenos)}]"
                 f" {int(self.fraccion * 100):3}%  {formato_tiempo(pasado)}")
        if not final and self.fraccion >= 0.03 and pasado >= 2:
            falta = pasado * (1 - self.fraccion) / self.fraccion
            texto += f"  faltan ~{formato_tiempo(falta)}"
        texto = texto[:max(20, columnas - 1)]
        relleno = " " * max(0, self.largo - len(texto))
        self.largo = len(texto)
        inicio_linea = "\r" if self.visible else ""
        print(inicio_linea + texto + relleno, end="\n" if final else "",
              flush=True)

    def terminar(self, correcto: bool) -> None:
        self.mostrar(1.0 if correcto else self.fraccion, final=True)


def ejecutar_con_progreso(cmd: list, leer_avance, etiqueta: str,
                          codigo_max: int = 0) -> subprocess.CompletedProcess:
    """Ejecuta un comando leyendo su avance línea a línea.

    leer_avance(linea) devuelve una fracción entre 0 y 1, o None.
    """
    barra = Barra(etiqueta)
    mensajes = []
    # stderr va a un archivo para que el proceso nunca se bloquee
    with tempfile.TemporaryFile() as errores:
        proceso = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=errores, text=True, encoding="utf-8", errors="replace")
        try:
            for linea in proceso.stdout:
                avance = leer_avance(linea.strip())
                if avance is not None:
                    barra.mostrar(avance)
                elif linea.startswith(("#GUI#error", "#GUI#warning")):
                    mensajes.append(linea.strip())
            proceso.wait()
        finally:
            if proceso.poll() is None:  # cancelado con Ctrl+C
                proceso.kill()
                proceso.wait()
            proceso.stdout.close()
        errores.seek(0)
        stderr = errores.read().decode("utf-8", errors="replace")
    barra.terminar(proceso.returncode <= codigo_max)
    return subprocess.CompletedProcess(cmd, proceso.returncode,
                                       "\n".join(mensajes), stderr)


def avance_mkvextract(linea: str) -> float | None:
    m = re.match(r"#GUI#progress (\d+)%", linea)
    return int(m.group(1)) / 100 if m else None


def lector_ffmpeg(duracion: float):
    def leer(linea: str) -> float | None:
        # out_time_ms también viene en microsegundos
        m = re.match(r"out_time_(?:us|ms)=(\d+)$", linea)
        return int(m.group(1)) / 1_000_000 / duracion if m and duracion else None
    return leer


def obtener_duracion(video: Path, tools: dict) -> float:
    """Duración en segundos (0 si no se puede saber)."""
    if "ffprobe" not in tools:
        return 0.0
    res = ejecutar([tools["ffprobe"], "-v", "error", "-show_entries",
                    "format=duration", "-of", "csv=p=0", str(video)])
    try:
        return max(0.0, float(res.stdout.strip()))
    except ValueError:
        return 0.0


# ───────────────────────── Análisis de videos ─────────────────────────

def codigo_idioma(texto: str | None) -> str:
    t = (texto or "").strip().lower().replace("_", "-").split("-")[0]
    t = IDIOMAS.get(t, t)
    return t if re.fullmatch(r"[a-z]{2,3}", t) else "und"


def listar_con_mkvmerge(video: Path, tools: dict) -> list:
    res = ejecutar([tools["mkvmerge"], "-J", str(video)])
    if res.returncode >= 2:
        raise RuntimeError(ultimo_error(res))
    datos = json.loads(res.stdout)
    if not datos.get("container", {}).get("supported", False):
        raise RuntimeError("mkvmerge no reconoce el archivo")
    pistas = []
    for t in datos.get("tracks", []):
        if t.get("type") != "subtitles":
            continue
        p = t.get("properties", {})
        codec_id = p.get("codec_id", "")
        codec = CODECS_MKV.get(codec_id)
        if codec is None:
            codec = "webvtt_webm" if codec_id.startswith("D_WEBVTT") else codec_id
        pistas.append({
            "orden": len(pistas),  # posición entre los subtítulos (0:s:N)
            "id_mkv": t["id"],
            "codec": codec,
            "idioma": codigo_idioma(p.get("language_ietf") or p.get("language")),
            "titulo": p.get("track_name", ""),
            "forzada": bool(p.get("forced_track")),
            "sordos": bool(p.get("flag_hearing_impaired")),
        })
    return pistas


def listar_con_ffprobe(video: Path, tools: dict) -> list:
    res = ejecutar([tools["ffprobe"], "-v", "error", "-select_streams", "s",
                    "-show_streams", "-of", "json", str(video)])
    if res.returncode != 0:
        raise RuntimeError(ultimo_error(res))
    pistas = []
    for s in json.loads(res.stdout).get("streams", []):
        etiquetas = {k.lower(): v for k, v in s.get("tags", {}).items()}
        disp = s.get("disposition", {})
        titulo = etiquetas.get("title", "")
        if not titulo:
            manejador = etiquetas.get("handler_name", "")
            if manejador not in ("SubtitleHandler", ""):
                titulo = manejador
        pistas.append({
            "orden": len(pistas),
            "id_mkv": None,
            "codec": s.get("codec_name", "desconocido"),
            "idioma": codigo_idioma(etiquetas.get("language")),
            "titulo": titulo,
            "forzada": bool(disp.get("forced")),
            "sordos": bool(disp.get("hearing_impaired")),
        })
    return pistas


def analizar(video: Path, tools: dict) -> list:
    """Devuelve las pistas de subtítulos, usando la mejor herramienta."""
    if "mkvmerge" in tools and video.suffix.lower() in EXT_MATROSKA:
        try:
            return listar_con_mkvmerge(video, tools)
        except (RuntimeError, ValueError):
            if "ffprobe" not in tools:
                raise
    if "ffprobe" in tools:
        return listar_con_ffprobe(video, tools)
    raise RuntimeError("se necesita FFmpeg para este formato")


# ───────────────────────── Extracción ─────────────────────────

def extension_salida(pista: dict, a_srt: bool, tools: dict) -> str:
    codec = pista["codec"]
    if a_srt and codec in CODECS_TEXTO and "ffmpeg" in tools:
        return "srt"
    if pista["id_mkv"] is not None and "mkvextract" in tools:
        if codec in EXTENSIONES_MKVEXTRACT:
            return EXTENSIONES_MKVEXTRACT[codec]
        if codec in ("mov_text", "text"):
            return "srt"
    if codec == "webvtt_webm":
        return "vtt"
    return EXTENSIONES.get(codec, "mks")


def nombrar_salidas(base: str, pistas: list, a_srt: bool, tools: dict) -> None:
    """Asigna nombre.idioma[.forced][.sdh][.N].ext sin repetir nombres."""
    usados = set()
    for p in pistas:
        p["ext"] = extension_salida(p, a_srt, tools)
        partes = [base, p["idioma"]]
        if p["forzada"]:
            partes.append("forced")
        if p["sordos"]:
            partes.append("sdh")
        nombre = ".".join(partes)
        final, n = f"{nombre}.{p['ext']}", 2
        while final.lower() in usados:
            final, n = f"{nombre}.{n}.{p['ext']}", n + 1
        usados.add(final.lower())
        p["archivo"] = final


def limpiar_srt(ruta: Path) -> None:
    """Quita etiquetas de estilo que quedan al convertir ASS/SSA a SRT."""
    texto = ruta.read_text(encoding="utf-8", errors="surrogateescape")
    texto = re.sub(r"</?font\b[^>]*>", "", texto, flags=re.IGNORECASE)
    texto = re.sub(r"\{\\[^}]*\}", "", texto)
    ruta.write_text(texto, encoding="utf-8", errors="surrogateescape",
                    newline="")


def comando_ffmpeg(video: Path, trabajos: list, tools: dict,
                   seguir_video: bool = False) -> list:
    cmd = [tools["ffmpeg"], "-hide_banner", "-nostdin", "-v", "error", "-y",
           "-nostats", "-progress", "pipe:1", "-i", str(video)]
    for pista, tmp in trabajos:
        ext = pista["ext"]
        codec = pista["codec"]
        if ext == "srt" and codec != "subrip":
            modo = "srt"      # convertir
        else:
            modo = "copy"     # copiar sin tocar
        cmd += ["-map", f"0:s:{pista['orden']}", "-c:s", modo,
                "-f", FORMATOS_FFMPEG.get(ext, "matroska"), str(tmp)]
    if seguir_video:
        # Salida descartada: los subtítulos son muy espaciados y el video
        # permite medir el avance de forma continua (no se recodifica)
        cmd += ["-map", "0:V:0?", "-c", "copy", "-f", "null", "-"]
    return cmd


def usa_mkvextract(pista: dict, tools: dict) -> bool:
    if pista["id_mkv"] is None or "mkvextract" not in tools:
        return False
    if pista["codec"] == "webvtt_webm":
        return False
    # Si hay que convertir a SRT, lo hace ffmpeg
    return not (pista["ext"] == "srt" and pista["codec"] != "subrip")


def extraer(video: Path, pistas: list, destino: Path, tools: dict) -> list:
    """Extrae las pistas. Devuelve una lista de (pista, error o None)."""
    destino.mkdir(parents=True, exist_ok=True)
    resultados = []
    # Se trabaja en una carpeta temporal para no dejar archivos a medias
    with tempfile.TemporaryDirectory(prefix=".subs_tmp_", dir=destino) as d:
        tmpdir = Path(d)
        trabajos = [(p, tmpdir / f"t{p['orden']}.{p['ext']}") for p in pistas]
        errores = {}

        con_mkv = [t for t in trabajos if usa_mkvextract(t[0], tools)]
        con_ff = [t for t in trabajos if t not in con_mkv]

        if con_mkv:
            args = [f"{p['id_mkv']}:{tmp}" for p, tmp in con_mkv]
            res = ejecutar_con_progreso(
                [tools["mkvextract"], "--gui-mode", str(video), "tracks"] + args,
                avance_mkvextract, "mkvextract", codigo_max=1)
            if res.returncode >= 2:  # 1 = solo advertencias
                for p, tmp in con_mkv:
                    errores[p["orden"]] = ultimo_error(res)
                    # Segundo intento con ffmpeg si está disponible
                    if "ffmpeg" in tools and p["ext"] in FORMATOS_FFMPEG:
                        con_ff.append((p, tmp))

        if con_ff:
            if "ffmpeg" not in tools:
                for p, _ in con_ff:
                    errores[p["orden"]] = "se necesita ffmpeg para esta pista"
            else:
                # Una sola pasada para todas (mucho más rápido)
                leer = lector_ffmpeg(obtener_duracion(video, tools))
                res = ejecutar_con_progreso(
                    comando_ffmpeg(video, con_ff, tools, seguir_video=True),
                    leer, "ffmpeg    ")
                if res.returncode == 0:
                    for p, _ in con_ff:
                        errores.pop(p["orden"], None)
                else:  # si algo falla, una por una para aislar el problema
                    for trabajo in con_ff:
                        res = ejecutar_con_progreso(
                            comando_ffmpeg(video, [trabajo], tools), leer,
                            f"pista #{trabajo[0]['orden'] + 1}  ")
                        orden = trabajo[0]["orden"]
                        if res.returncode == 0:
                            errores.pop(orden, None)
                        else:
                            errores[orden] = ultimo_error(res)

        for p, tmp in trabajos:
            error = errores.get(p["orden"])
            # VobSub genera dos archivos: .idx y .sub
            creados = [f for f in tmpdir.iterdir() if f.stem == tmp.stem]
            if not error and (not creados or
                              all(f.stat().st_size == 0 for f in creados)):
                error = "la pista está vacía o no se generó el archivo"
            if not error:
                try:
                    if p["ext"] == "srt" and p["codec"] != "subrip":
                        limpiar_srt(tmp)
                    base = Path(p["archivo"]).stem
                    for f in creados:
                        os.replace(f, destino / (base + f.suffix))
                except OSError as e:
                    error = str(e)
            resultados.append((p, error))
    return resultados


# ───────────────────────── Interfaz ─────────────────────────

def limpiar_ruta(texto: str) -> Path:
    """Admite comillas y rutas arrastradas a la terminal."""
    t = texto.strip()
    if t.startswith("& "):  # PowerShell al arrastrar
        t = t[2:].strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        t = t[1:-1]
        t = t.replace("'\\''", "'")
    elif os.name != "nt" and not os.path.exists(os.path.expanduser(t)):
        t = re.sub(r"\\(.)", r"\1", t)  # espacios escapados con \
    return Path(os.path.expandvars(os.path.expanduser(t))).resolve()


def preguntar_opcion(pregunta: str, opciones: list, defecto: int = 1) -> int:
    print(f"\n{pregunta}")
    for i, op in enumerate(opciones, 1):
        print(f"  {i}) {op}")
    while True:
        r = input(f"Opción [{defecto}]: ").strip()
        if not r:
            return defecto
        if r.isdecimal() and 1 <= int(r) <= len(opciones):
            return int(r)
        print("Opción no válida.")


def si_no(pregunta: str, defecto: bool = False) -> bool:
    marca = "S/n" if defecto else "s/N"
    while True:
        r = input(f"{pregunta} [{marca}]: ").strip().lower()
        if not r:
            return defecto
        if r in ("s", "si", "sí", "y", "n", "no"):
            return r[0] in "sy"
        print("Responde s o n.")


def pedir_ruta(inicial: str | None) -> Path:
    while True:
        texto = inicial or input(
            "\nCarpeta donde están los videos (o ruta de un video): ")
        inicial = None
        if not texto.strip():
            continue
        ruta = limpiar_ruta(texto)
        if ruta.is_dir() or ruta.is_file():
            return ruta
        print(f"No existe: {ruta}")


def buscar_videos(ruta: Path, recursivo: bool) -> list:
    if ruta.is_file():
        return [ruta]
    patron = ruta.rglob("*") if recursivo else ruta.glob("*")
    return sorted(
        (f for f in patron
         if f.suffix.lower() in EXT_VIDEO and f.is_file()
         and CARPETA_SALIDA not in f.relative_to(ruta).parts[:-1]),
        key=lambda f: str(f).lower())


def procesar(ruta: Path, tools: dict) -> None:
    recursivo = False
    if ruta.is_dir() and any(c.is_dir() and c.name != CARPETA_SALIDA
                             for c in ruta.iterdir()):
        recursivo = si_no("¿Buscar también en las subcarpetas?")

    videos = buscar_videos(ruta, recursivo)
    if not videos:
        print("No se encontraron videos.")
        return

    raiz = ruta if ruta.is_dir() else ruta.parent
    print(f"\nAnalizando {len(videos)} video(s)...")
    con_subs, idiomas = [], Counter()
    for video in videos:
        nombre = video.relative_to(raiz)
        try:
            pistas = analizar(video, tools)
        except (RuntimeError, ValueError, OSError) as e:
            print(f"\n✗ {nombre}\n    No se pudo analizar: {e}")
            continue
        if not pistas:
            print(f"\n- {nombre}\n    (sin pistas de subtítulos internas)")
            continue
        print(f"\n● {nombre}")
        for p in pistas:
            marcas = (" [forzada]" if p["forzada"] else "") + \
                     (" [sordos]" if p["sordos"] else "") + \
                     ("" if p["codec"] in CODECS_TEXTO else " [no es SRT/texto]")
            titulo = f" - {p['titulo']}" if p["titulo"] else ""
            print(f"    #{p['orden'] + 1}  {p['idioma']:<4} "
                  f"{p['codec']}{titulo}{marcas}")
            idiomas[p["idioma"]] += 1
        con_subs.append((video, pistas))

    if not con_subs:
        print("\nNingún video tiene subtítulos para extraer.")
        return

    print("\nIdiomas encontrados: " +
          ", ".join(f"{i} ({n})" for i, n in sorted(idiomas.items())))
    while True:
        r = input("¿Qué idiomas extraer? (ej: es,en | Enter = todos | "
                  "q = cancelar): ").strip().lower()
        if r == "q":
            return
        pedidos = {codigo_idioma(x) for x in re.split(r"[,\s;]+", r) if x}
        if r in ("", "todos", "*"):
            pedidos = set(idiomas)
        if pedidos & set(idiomas):
            break
        print("Ninguna pista coincide con esos idiomas.")

    a_srt = False
    if "ffmpeg" in tools:
        a_srt = preguntar_opcion("Formato de salida:", [
            "Original (sin modificar)",
            "Convertir a SRT las pistas de texto (ASS, VTT, etc.)",
        ]) == 2

    en_carpeta = preguntar_opcion("¿Dónde guardar los subtítulos?", [
        "Junto a cada video (los reproductores los cargan solos)",
        f"En una carpeta '{CARPETA_SALIDA}'",
    ]) == 2

    # Si hay pelicula.mkv y pelicula.mp4, se incluye la extensión en el nombre
    repetidos = Counter((v.parent, v.stem.lower()) for v in videos)
    plan = []
    for video, pistas in con_subs:
        base = video.name if repetidos[(video.parent, video.stem.lower())] > 1 \
            else video.stem
        nombrar_salidas(base, pistas, a_srt, tools)
        destino = video.parent
        if en_carpeta:
            destino = raiz / CARPETA_SALIDA / video.parent.relative_to(raiz)
        elegidas = [p for p in pistas if p["idioma"] in pedidos]
        if elegidas:
            plan.append((video, elegidas, destino))

    existentes = sum((d / p["archivo"]).exists()
                     for _, ps, d in plan for p in ps)
    sobrescribir = False
    if existentes:
        sobrescribir = si_no(
            f"\nYa existen {existentes} archivo(s). ¿Sobrescribirlos?")

    ok = omitidos = 0
    fallos = []
    # El avance total se calcula según el tamaño de cada video
    tamanos = [v.stat().st_size for v, _, _ in plan]
    total, hecho = sum(tamanos) or 1, 0
    inicio = time.monotonic()
    for i, (video, pistas, destino) in enumerate(plan, 1):
        print(f"\n[{i}/{len(plan)}] {video.name}   "
              f"(total: {hecho * 100 // total}%)")
        hecho += tamanos[i - 1]
        pendientes = []
        for p in pistas:
            if not sobrescribir and (destino / p["archivo"]).exists():
                print(f"    = ya existe: {p['archivo']}")
                omitidos += 1
            else:
                pendientes.append(p)
        if not pendientes:
            continue
        try:
            resultados = extraer(video, pendientes, destino, tools)
        except OSError as e:
            resultados = [(p, str(e)) for p in pendientes]
        for p, error in resultados:
            if error:
                print(f"    ✗ pista #{p['orden'] + 1}: {error}")
                fallos.append(f"{video} (pista #{p['orden'] + 1}): {error}")
            else:
                print(f"    ✓ {p['archivo']}")
                ok += 1

    print("\n" + "═" * 50)
    print(f"Extraídos: {ok}   Omitidos: {omitidos}   Errores: {len(fallos)}")
    print(f"Tiempo total: {formato_tiempo(time.monotonic() - inicio)}")
    if en_carpeta and (ok or omitidos):
        print(f"Carpeta de salida: {raiz / CARPETA_SALIDA}")
    for f in fallos:
        print(f"  - {f}")


def main() -> int:
    # Evita errores con caracteres raros en consolas de Windows
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(errors="replace")

    print("═" * 50 + "\n  EXTRACTOR DE SUBTÍTULOS\n" + "═" * 50)

    tools = {}
    for nombre in ("ffmpeg", "ffprobe", "mkvmerge", "mkvextract"):
        ruta = buscar_programa(nombre)
        if ruta:
            tools[nombre] = ruta
    # Cada par debe estar completo para poder usarse
    for a, b in (("ffmpeg", "ffprobe"), ("mkvmerge", "mkvextract")):
        if a not in tools or b not in tools:
            tools.pop(a, None)
            tools.pop(b, None)

    if not tools:
        print("\nNo se encontró FFmpeg ni MKVToolNix. Instala al menos uno:\n"
              "  Windows:       winget install Gyan.FFmpeg\n"
              "                 winget install MoritzBunkus.MKVToolNix\n"
              "  Arch:          sudo pacman -S ffmpeg mkvtoolnix-cli\n"
              "  Debian/Ubuntu: sudo apt install ffmpeg mkvtoolnix")
        return 1

    print("FFmpeg:     " + ("sí" if "ffmpeg" in tools else
          "no (solo se procesarán archivos MKV/WebM/MKS)"))
    print("MKVToolNix: " + ("sí" if "mkvextract" in tools else
          "no (se usará FFmpeg para todo)"))
    if "ffmpeg" not in tools:
        global EXT_VIDEO
        EXT_VIDEO = {".mkv", ".webm"}

    inicial = sys.argv[1] if len(sys.argv) > 1 else None
    while True:
        ruta = pedir_ruta(inicial)
        try:
            procesar(ruta, tools)
        except OSError as e:  # permisos, disco desconectado, etc.
            print(f"\nError: {e}")
        inicial = None
        if not si_no("\n¿Procesar otra carpeta?"):
            return 0


if __name__ == "__main__":
    try:
        codigo = main()
    except (KeyboardInterrupt, EOFError):
        print("\nCancelado.")
        codigo = 130
    except OSError as e:
        print(f"\nError: {e}")
        codigo = 1
    # En Windows, al abrir con doble clic, que la ventana no se cierre sola
    if os.name == "nt" and sys.stdin.isatty():
        try:
            input("\nPresiona Enter para salir...")
        except (KeyboardInterrupt, EOFError):
            pass
    sys.exit(codigo)
