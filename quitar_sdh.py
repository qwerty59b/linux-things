#!/usr/bin/env python3
"""Quita las anotaciones SDH de los subtítulos (.srt/.vtt) de una carpeta y sus subcarpetas.

Uso:  python quitar_sdh.py [carpeta]
Los originales no se tocan: el resultado va a la subcarpeta "sin_sdh".
"""
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

QUITAR_CANCIONES = True   # False: conserva la letra y solo quita los símbolos ♪
SALIDA = "sin_sdh"
MAY = "A-ZÁÉÍÓÚÜÑ"

CORCHETES = re.compile(r"\[[^\[\]]*\]|\([^()]*\)|（[^（）]*）")
HABLANTE = re.compile(
    rf"^((?:<[^>]+>|\{{[^}}]*\}}|\s|-)*)[{MAY}][{MAY}0-9 .'#]{{0,28}}:(?!\d)\s*"
)
ETIQUETAS = re.compile(r"<[^>]+>|\{[^}]*\}")
NOTAS = re.compile(r"[♪♫♬]+")


def limpiar_texto(lineas):
    # Se une todo porque un [sonido] puede ocupar dos líneas
    texto = CORCHETES.sub("", "\n".join(lineas))
    limpias = []
    for linea in texto.split("\n"):
        if NOTAS.search(linea):
            if QUITAR_CANCIONES:
                linea = ""
            else:
                linea = NOTAS.sub("", linea)
        linea = HABLANTE.sub(r"\1", linea)
        linea = re.sub(r" {2,}", " ", linea).strip()
        visible = ETIQUETAS.sub("", linea)
        if re.search(r"\w|\?|!|\.\.\.|…", visible):
            limpias.append(linea)
        elif limpias:
            # conserva un </i> que cerraba una línea anterior
            limpias[-1] += "".join(re.findall(r"</[^>]+>", linea))
    # Repone etiquetas de apertura o cierre perdidas
    unido = "\n".join(limpias)
    for t in ("i", "b", "u"):
        abre, cierra = unido.count(f"<{t}>"), unido.count(f"</{t}>")
        if unido and abre > cierra:
            unido += f"</{t}>" * (abre - cierra)
        elif unido and cierra > abre:
            unido = f"<{t}>" * (cierra - abre) + unido
    limpias = unido.split("\n") if unido else []
    # Si queda una sola intervención, sobra el guion de diálogo
    if len(lineas) > 1 and sum(l.startswith("-") for l in limpias) == 1:
        limpias = [re.sub(r"^-\s*", "", l) for l in limpias]
    return limpias


def leer(ruta):
    datos = ruta.read_bytes()
    if datos.startswith((b"\xff\xfe", b"\xfe\xff")):
        return datos.decode("utf-16")
    try:
        return datos.decode("utf-8-sig")
    except UnicodeDecodeError:
        return datos.decode("cp1252", errors="replace")


def procesar(origen, destino):
    es_srt = origen.suffix.lower() == ".srt"
    contenido = leer(origen).replace("\r\n", "\n").replace("\r", "\n")
    salida, numero, borrados = [], 0, 0
    for bloque in re.split(r"\n[ \t]*\n", contenido.strip()):
        lineas = bloque.split("\n")
        i = next((n for n, l in enumerate(lineas) if "-->" in l), None)
        if i is None:              # cabecera VTT, notas, etc.
            salida.append(bloque)
            continue
        texto = limpiar_texto(lineas[i + 1:])
        if not texto:
            borrados += 1
            continue
        numero += 1
        cabecera = [str(numero), lineas[i]] if es_srt else lineas[:i + 1]
        salida.append("\n".join(cabecera + texto))
    destino.write_text("\n\n".join(salida) + "\n", encoding="utf-8")
    return borrados


def limpiar_ruta(texto):
    """Acepta rutas pegadas o arrastradas: con comillas, espacios escapados o file://"""
    t = texto.strip()
    if t.startswith("& "):                      # arrastrar en PowerShell
        t = t[2:].strip()
    if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'":
        comilla, t = t[0], t[1:-1]
        if comilla == "'":
            t = t.replace("'\\''", "'" if os.name != "nt" else "'\\''").replace("''", "'")
    elif os.name != "nt":
        t = re.sub(r"\\(.)", r"\1", t)
    if t.startswith("file://"):
        t = url2pathname(urlparse(t).path)
    return Path(t).expanduser()


def barra(hechos, total):
    ancho = 30
    llenos = ancho * hechos // total
    # ASCII para que se vea bien también en la consola de Windows
    print(f"\r[{'#' * llenos}{'-' * (ancho - llenos)}] {hechos} de {total} "
          f"({100 * hechos // total}%)", end="", flush=True)


def procesar_carpeta(ruta):
    if ruta.is_file():                          # también vale un solo archivo
        base, candidatos = ruta.parent, [ruta]
    elif ruta.is_dir():
        base, candidatos = ruta, ruta.rglob("*")
    else:
        print(f"No existe: {ruta}")
        return
    archivos = sorted(
        p for p in candidatos
        if p.is_file() and p.suffix.lower() in (".srt", ".vtt")
        and SALIDA not in p.relative_to(base).parts
    )
    if not archivos:
        print("No hay archivos .srt ni .vtt ahí.")
        return
    destino = base / SALIDA
    total = 0
    errores = []
    print(f"Hay {len(archivos)} subtítulos.")
    barra(0, len(archivos))
    for n, archivo in enumerate(archivos, 1):
        nombre = archivo.relative_to(base)
        try:
            (destino / nombre).parent.mkdir(parents=True, exist_ok=True)
            total += procesar(archivo, destino / nombre)
        except Exception as e:
            errores.append(f"{nombre}: {e}")
        barra(n, len(archivos))
    print()
    for error in errores:
        print(f"ERROR en {error}")
    print(f"\nListo: {len(archivos) - len(errores)} archivos, {total} bloques eliminados, "
          f"{len(errores)} errores.\nResultado en: {destino}")


def main():
    if len(sys.argv) > 1:
        procesar_carpeta(Path(sys.argv[1]).expanduser())
        return
    try:
        while True:
            texto = input("\nArrastra o pega la carpeta (Enter para salir): ")
            if not texto.strip():
                break
            procesar_carpeta(limpiar_ruta(texto))
    except (KeyboardInterrupt, EOFError):
        print()


if __name__ == "__main__":
    main()
