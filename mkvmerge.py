import os
import shutil
import subprocess
import sys
import platform
import time

system_info = platform.system()

if system_info == 'Windows':
    mkvmerge = "C:\\Program Files\\MKVToolNix\\mkvmerge.exe"
else:
    mkvmerge = "/usr/bin/mkvmerge"

# Extensiones soportadas
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".flv", ".wmv"}
SUBTITLE_EXTS = {".ass", ".srt", ".ssa", ".vtt", ".sub", ".sup"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wav", ".wma", ".ac3", ".eac3", ".dts", ".mka", ".truehd"}

# Configuración de idioma
SUBTITLE_LANGUAGE = "spa"
SUBTITLE_TRACK_NAME = "Spanish"
AUDIO_LANGUAGE = "spa"
AUDIO_TRACK_NAME = "Spanish"

BAR_WIDTH = 25

# Subtítulos de texto (.sup es binario; .sub puede ser texto o VobSub binario)
TEXT_SUBTITLE_EXTS = {".ass", ".srt", ".ssa", ".vtt", ".sub"}
# Codificación que se asume cuando el subtítulo no es UTF-8
FALLBACK_CHARSET = "WINDOWS-1252"


def create_output_directory(directory):
    output_dir = os.path.join(directory, "Output")
    os.makedirs(output_dir, exist_ok=True)
    return output_dir


def find_companion_files(directory, base_name, extensions):
    """Devuelve lista de archivos con la extensión dada que coincidan con el nombre base."""
    result = []
    for ext in extensions:
        path = os.path.join(directory, base_name + ext)
        if os.path.isfile(path):
            result.append((path, ext))
    # Si hay varios, priorizar .ass > .srt > .ssa para subtítulos... pero mejor incluir todos
    return result


def detect_charset(path, ext):
    """Devuelve la codificación que hay que indicarle a mkvmerge, o None si no hace falta."""
    if ext not in TEXT_SUBTITLE_EXTS:
        return None

    with open(path, "rb") as f:
        data = f.read()

    # Con BOM (UTF-8/16/32) mkvmerge lo reconoce solo
    if data.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return None

    # Un byte nulo indica un archivo binario (VobSub), no texto
    if ext == ".sub" and b"\x00" in data:
        return None

    try:
        data.decode("utf-8")
        return "UTF-8"
    except UnicodeDecodeError:
        return FALLBACK_CHARSET


def build_mkvmerge_command(output_file, input_file, subtitle_files, audio_files):
    # --gui-mode hace que el progreso salga en líneas fijas, sin traducir
    cmd = [mkvmerge, "--gui-mode", "--output-charset", "UTF-8", "-o", output_file, input_file]

    for sub_path, ext in subtitle_files:
        charset = detect_charset(sub_path, ext)
        if charset:
            print(f"  Codificación de {os.path.basename(sub_path)}: {charset}")
            cmd += ["--sub-charset", f"0:{charset}"]
        cmd += ["--language", f"0:{SUBTITLE_LANGUAGE}", "--track-name", f"0:{SUBTITLE_TRACK_NAME}", sub_path]

    for aud_path, _ in audio_files:
        cmd += ["--language", f"0:{AUDIO_LANGUAGE}", "--track-name", f"0:{AUDIO_TRACK_NAME}", aud_path]

    return cmd


def format_time(seconds):
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def show_progress(percent, index, total, start_time):
    """Dibuja en una sola línea el progreso del archivo actual y el total."""
    filled = BAR_WIDTH * percent // 100
    bar = "█" * filled + "░" * (BAR_WIDTH - filled)
    total_percent = ((index - 1) * 100 + percent) // total
    elapsed = format_time(time.monotonic() - start_time)

    line = f"  [{bar}] {percent:3d}% | Total: {total_percent:3d}% ({index}/{total}) | {elapsed}"

    # Recortar para que no salte de línea en terminales estrechas
    width = shutil.get_terminal_size().columns - 1
    print(f"\r{line[:width]:<{width}}", end="", flush=True)


def run_mkvmerge(cmd, index, total, start_time):
    """Ejecuta mkvmerge mostrando el progreso. Devuelve (código, mensajes)."""
    messages = []
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    show_progress(0, index, total, start_time)

    with process:
        for line in process.stdout:
            line = line.strip()
            if line.startswith("#GUI#progress"):
                value = line.split()[-1].rstrip("%")
                if value.isdigit():
                    show_progress(int(value), index, total, start_time)
            elif line.startswith("#GUI#warning"):
                messages.append("Aviso: " + line[len("#GUI#warning"):].strip())
            elif line.startswith("#GUI#error"):
                messages.append("Error: " + line[len("#GUI#error"):].strip())

    print()  # cerrar la línea de la barra
    return process.returncode, messages


def process_files(directory, output_dir):
    files = sorted(f for f in os.listdir(directory) if os.path.splitext(f)[1].lower() in VIDEO_EXTS)

    if not files:
        print("No se encontraron archivos de video.")
        return

    # Primero se arma la lista de trabajo para saber el total real
    jobs = []
    for file in files:
        base_name = os.path.splitext(file)[0]
        subtitle_files = find_companion_files(directory, base_name, SUBTITLE_EXTS)
        audio_files = find_companion_files(directory, base_name, AUDIO_EXTS)

        if not subtitle_files and not audio_files:
            print(f"[SKIP] {file} - no tiene subtítulos ni pistas de audio asociadas")
            continue

        jobs.append((file, base_name, subtitle_files, audio_files))

    if not jobs:
        print("\nNo hay nada que procesar.")
        return

    total = len(jobs)
    start_time = time.monotonic()
    ok = warnings = errors = 0

    for index, (file, base_name, subtitle_files, audio_files) in enumerate(jobs, start=1):
        input_file = os.path.join(directory, file)
        output_file = os.path.join(output_dir, base_name + ".mkv")

        print(f"\n[PROCESANDO {index}/{total}] {file}")
        if subtitle_files:
            print(f"  Subtítulos: {', '.join(os.path.basename(p) for p,_ in subtitle_files)}")
        if audio_files:
            print(f"  Audio: {', '.join(os.path.basename(p) for p,_ in audio_files)}")

        cmd = build_mkvmerge_command(output_file, input_file, subtitle_files, audio_files)

        try:
            returncode, messages = run_mkvmerge(cmd, index, total, start_time)
        except FileNotFoundError:
            print(f"  [ERROR] No se encontró mkvmerge en: {mkvmerge}")
            return
        except Exception as e:
            print(f"\n  [ERROR] {e}")
            errors += 1
            continue

        if returncode == 0:
            ok += 1
            print(f"  [OK] -> {output_file}")
        elif returncode == 1:
            # mkvmerge devuelve 1 cuando hay warnings pero el muxing se completó
            warnings += 1
            print(f"  [OK con warnings] -> {output_file}")
        else:
            errors += 1
            print(f"  [ERROR] mkvmerge falló (código {returncode})")

        for message in messages:
            print(f"    {message}")

    print(f"\nResumen: {ok} OK, {warnings} con warnings, {errors} con error")
    print(f"Tiempo total: {format_time(time.monotonic() - start_time)}")


if __name__ == "__main__":
    input_directory = input("Introduzca el path: ").strip().strip('"').strip("'")

    if not os.path.isdir(input_directory):
        print(f"Error: '{input_directory}' no es un directorio válido.")
        sys.exit(1)

    output_dir = create_output_directory(input_directory)
    process_files(input_directory, output_dir)

    print("\n============================ :)")
    input("Hecho. Presiona Enter para salir.")
