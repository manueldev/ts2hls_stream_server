import hashlib
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

HOST = "0.0.0.0"
PORT = 8080
INACTIVITY_SECONDS = 180
CLEANUP_INTERVAL = 30
STREAMS = {}
STREAMS_LOCK = threading.Lock()


def normalize_path(path):
    path = unquote(path)
    if path.startswith("/") and len(path) > 1 and path[2:3] == ":":
        # Handle /D:/style paths from URL-encoded Windows folder paths
        path = path[1:]
    return os.path.abspath(os.path.expanduser(path))


def canonical_source(source):
    parsed = urlparse(source)
    if not parsed.scheme:
        raise ValueError("source debe ser una URL válida con esquema http o https")
    normalized = parsed.geturl()
    return normalized


def stream_id_for_source(source):
    hashed = hashlib.sha1(source.encode("utf-8")).hexdigest()
    return hashed[:16]


class StreamContext:
    def __init__(self, source, output_dir, stream_id):
        self.source = source
        self.output_dir = output_dir
        self.stream_id = stream_id
        self.stream_dir = os.path.join(output_dir, stream_id)
        self.manifest_path = os.path.join(self.stream_dir, "stream.m3u8")
        self.process = None
        self.last_accessed = time.time()
        self.ready_event = threading.Event()
        self.lock = threading.Lock()
        self.ffmpeg_error = None
        self.stderr_lines = []

    def touch(self):
        self.last_accessed = time.time()

    def stop(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                print(f"[STREAM] Deteniendo ffmpeg para source={self.source}")
                try:
                    self.process.terminate()
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    print("[STREAM] ffmpeg no respondió, matando proceso")
                    self.process.kill()
                except Exception as exc:
                    print(f"[STREAM] Error al detener ffmpeg: {exc}")
            self.process = None

    def cleanup_files(self):
        if os.path.isdir(self.stream_dir):
            try:
                print(f"[STREAM] Limpiando archivos en {self.stream_dir}")
                shutil.rmtree(self.stream_dir)
            except Exception as exc:
                print(f"[STREAM] Error limpiando archivos: {exc}")

    def _probe_streams(self):
        if hasattr(self, "probed_streams") and self.probed_streams is not None:
            return self.probed_streams
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=index,codec_name,codec_type",
            "-of",
            "json",
            self.source,
        ]
        print(f"[STREAM] Ejecutando ffprobe único para source={self.source}")
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.stream_dir,
        )
        if result.returncode != 0:
            print(f"[STREAM] ffprobe falló: {result.stderr.strip()}")
            self.probed_streams = []
            return []
        try:
            data = json.loads(result.stdout)
            self.probed_streams = data.get("streams", [])
        except Exception as exc:
            print(f"[STREAM] Error parseando ffprobe: {exc}")
            self.probed_streams = []
        return self.probed_streams

    def _select_audio_stream_index(self):
        streams = self._probe_streams()
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        if not audio_streams:
            print("[STREAM] No se encontraron tracks de audio; usando el primer track por defecto")
            return 0
        first = audio_streams[0]
        codec = first.get("codec_name", "").lower()
        if codec == "ac4":
            if len(audio_streams) > 1:
                selected = audio_streams[1].get("index", 0)
                print(f"[STREAM] Primer track de audio es AC4, usando track {selected} en su lugar")
                return selected
            print("[STREAM] Primer track de audio es AC4 pero no hay otro audio; usando el primer track")
        return first.get("index", 0)

    def _is_video_hevc(self):
        streams = self._probe_streams()
        video_streams = [s for s in streams if s.get("codec_type") == "video"]
        if not video_streams:
            return False
        codec = video_streams[0].get("codec_name", "").lower()
        print(f"[STREAM] Codec de video detectado: {codec}")
        return codec == "hevc"

    def ensure_ready(self):
        if self.ready_event.is_set():
            return
        with self.lock:
            if self.ready_event.is_set():
                return
            if not os.path.isdir(self.stream_dir):
                os.makedirs(self.stream_dir, exist_ok=True)
            media_playlist_name = "stream_0.m3u8"
            audio_index = self._select_audio_stream_index()
            is_hevc = self._is_video_hevc()
            command = [
                "ffmpeg",
                "-loglevel",
                "warning",
                "-hide_banner",
                "-probesize",
                "5M",
                "-analyzeduration",
                "7M",
                "-i",
                self.source,
                "-map",
                "0:v:0",
                "-map",
                f"0:a:{audio_index}",
                "-c:v",
                "copy",
                "-c:a",
                "copy",
            ]
            if is_hevc:
                command.extend(["-tag:v", "hvc1"])
            command.extend([
                "-f",
                "hls",
                "-hls_time",
                "4",
                "-hls_list_size",
                "5",
                "-hls_flags",
                "delete_segments+append_list",
                "-master_pl_name",
                "stream.m3u8",
                "-var_stream_map",
                "v:0,a:0",
                "-hls_segment_filename",
                "stream_%v_%d.ts",
                media_playlist_name,
            ])
            print(f"[STREAM] Iniciando ffmpeg para source={self.source}")
            print(f"[STREAM] Comando: {' '.join(command)}")
            self.process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.stream_dir,
                text=True,
                bufsize=1,
            )
            thread = threading.Thread(target=self._monitor_ffmpeg, daemon=True)
            thread.start()
            self._wait_for_manifest()

    def _monitor_ffmpeg(self):
        if not self.process:
            return
        for line in self.process.stderr:
            text = line.rstrip()
            print(f"[ffmpeg] {text}")
            if "Conversion failed!" in text:
                with self.lock:
                    self.ffmpeg_error = text
            self.stderr_lines.append(text)
            if len(self.stderr_lines) > 20:
                self.stderr_lines.pop(0)
        exit_code = self.process.poll()
        if exit_code is not None and exit_code != 0:
            with self.lock:
                if self.ffmpeg_error is None:
                    self.ffmpeg_error = f"ffmpeg terminó con código {exit_code}"
            print(f"[STREAM] ffmpeg terminó con código {exit_code} para source={self.source}")

    def _wait_for_manifest(self):
        timeout = 30
        deadline = time.time() + timeout
        while time.time() < deadline:
            if os.path.isfile(self.manifest_path) and os.path.getsize(self.manifest_path) > 0:
                print(f"[STREAM] Manifest listo para source={self.source}")
                self.ready_event.set()
                return
            if self.process and self.process.poll() is not None:
                if self.ffmpeg_error:
                    print(f"[STREAM] ffmpeg falló antes de generar manifest para source={self.source}")
                self.ready_event.set()
                return
            time.sleep(0.5)
        print(f"[STREAM] Timeout esperando manifest para source={self.source}")
        self.ready_event.set()

    def get_manifest_text(self):
        with open(self.manifest_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        return self._rewrite_manifest(text)

    def _rewrite_manifest(self, text):
        rewritten = []
        for line in text.splitlines():
            if line and not line.startswith("#"):
                segment_name = os.path.basename(line)
                rewritten.append(f"/hls/{self.stream_id}/{quote(segment_name)}")
            else:
                rewritten.append(line)
        return "\n".join(rewritten) + "\n"

    def get_segment_path(self, segment_name):
        path = os.path.join(self.stream_dir, segment_name)
        if not os.path.isfile(path):
            return None
        return path


class HlsRequestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/stream.m3u8":
            self.handle_stream()
        elif parsed.path.startswith("/hls/"):
            self.handle_segment(parsed.path)
        else:
            self.send_error(404, "Ruta no encontrada")

    def handle_stream(self):
        query = parse_qs(urlparse(self.path).query)
        source = query.get("source", [None])[0]
        output_dir = query.get("output_dir", [None])[0]
        if not source or not output_dir:
            self.send_error(400, "Faltan parámetros 'source' o 'output_dir'")
            return
        try:
            source = canonical_source(source)
            output_dir = normalize_path(output_dir)
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        if not os.path.isdir(output_dir):
            try:
                os.makedirs(output_dir, exist_ok=True)
            except Exception as exc:
                self.send_error(500, f"No se puede crear output_dir: {exc}")
                return
        stream_id = stream_id_for_source(source)
        with STREAMS_LOCK:
            context = STREAMS.get(stream_id)
            if context is None:
                context = StreamContext(source, output_dir, stream_id)
                STREAMS[stream_id] = context
                print(f"[SERVER] Nuevo stream creado id={stream_id} source={source}")
            else:
                print(f"[SERVER] Reutilizando stream existente id={stream_id} source={source}")
        context.touch()
        try:
            context.ensure_ready()
        except Exception as exc:
            self.send_error(500, f"Error iniciando ffmpeg: {exc}")
            return
        if context.ffmpeg_error:
            self.send_error(500, f"ffmpeg error: {context.ffmpeg_error}")
            return
        if not os.path.isfile(context.manifest_path):
            self.send_error(502, "Manifest HLS no disponible")
            return
        try:
            manifest_text = context.get_manifest_text()
        except Exception as exc:
            self.send_error(500, f"Error leyendo manifest: {exc}")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(manifest_text.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(manifest_text.encode("utf-8"))
        print(f"[SERVER] Servido manifest para stream id={stream_id}")

    def handle_segment(self, path):
        parts = path.lstrip("/").split("/", 2)
        if len(parts) < 3:
            self.send_error(404, "Segmento no válido")
            return
        _, stream_id, segment_name = parts
        segment_name = unquote(segment_name)
        with STREAMS_LOCK:
            context = STREAMS.get(stream_id)
        if context is None:
            self.send_error(404, "Stream no encontrado")
            return
        context.touch()
        segment_path = context.get_segment_path(segment_name)
        if not segment_path:
            self.send_error(404, "Segmento no encontrado")
            return
        try:
            with open(segment_path, "rb") as f:
                data = f.read()
        except Exception as exc:
            self.send_error(500, f"Error leyendo segmento: {exc}")
            return
        self.send_response(200)
        content_type = "application/vnd.apple.mpegurl" if segment_name.endswith(".m3u8") else "video/MP2T"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        print(f"[SERVER] Servido archivo {segment_name} para stream id={stream_id}")

    def log_message(self, format, *args):
        return


def cleanup_worker():
    while True:
        time.sleep(CLEANUP_INTERVAL)
        now = time.time()
        removed = []
        with STREAMS_LOCK:
            for stream_id, context in list(STREAMS.items()):
                if now - context.last_accessed > INACTIVITY_SECONDS:
                    removed.append(stream_id)
                    print(f"[CLEANUP] Stream id={stream_id} inactivo, deteniendo")
                    context.stop()
                    context.cleanup_files()
                    del STREAMS[stream_id]
        if removed:
            print(f"[CLEANUP] Streams eliminados: {removed}")


def run_server():
    cleanup_thread = threading.Thread(target=cleanup_worker, daemon=True)
    cleanup_thread.start()
    with socketserver.ThreadingTCPServer((HOST, PORT), HlsRequestHandler) as server:
        server.allow_reuse_address = True
        print(f"[SERVER] Iniciado en http://{HOST}:{PORT}")
        print("[SERVER] Endpoint: /stream.m3u8?source=<url>&output_dir=<path>")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("[SERVER] Interrumpido por el usuario")
        finally:
            with STREAMS_LOCK:
                for context in STREAMS.values():
                    context.stop()
                    context.cleanup_files()
            print("[SERVER] Servidor detenido")


if __name__ == "__main__":
    run_server()
