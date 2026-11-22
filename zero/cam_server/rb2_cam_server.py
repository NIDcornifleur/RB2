#!/usr/bin/env python3
from flask import Flask, Response, jsonify, send_file, request
from picamera2 import Picamera2
from picamera2.encoders import MJPEGEncoder
from picamera2.outputs import FileOutput
import io
import os
import shutil
import subprocess
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except Exception:
    Image = None
    ImageDraw = None
    ImageFont = None
    PIL_AVAILABLE = False

app = Flask(__name__)

CAPTURE_ROOT = Path("/home/rj/rb2_captures")
PHOTO_DIR = CAPTURE_ROOT / "photos"
VIDEO_DIR = CAPTURE_ROOT / "videos"

PHOTO_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_DIR.mkdir(parents=True, exist_ok=True)

# Surimpression horodatage caméra.
# Format demandé : 7 juin 2026 08:06:10
OVERLAY_ENABLED = True
OVERLAY_FONT_SIZE = 22
OVERLAY_TOP_MARGIN = 8
OVERLAY_JPEG_QUALITY = 86

MOIS_FR = [
    "",
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]

VIDEO_FPS = 15
VIDEO_LOCK = threading.Lock()
VIDEO_STATE = {
    "recording": False,
    "path": "",
    "started_at": None,
    "stopped_at": None,
    "frames": 0,
    "error": None,
    "format": "",
}


def rb2_datetime_overlay_text():
    """
    Retourne l'heure locale du Zero 2 W au format :
    7 juin 2026 08:06:10
    """
    now = datetime.now()
    mois = MOIS_FR[now.month] if 1 <= now.month <= 12 else f"{now.month:02d}"
    return f"{now.day} {mois} {now.year} {now:%H:%M:%S}"


def rb2_load_overlay_font():
    if not PIL_AVAILABLE:
        return None

    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]

    for path in candidates:
        try:
            if Path(path).exists():
                return ImageFont.truetype(path, OVERLAY_FONT_SIZE)
        except Exception:
            pass

    try:
        return ImageFont.load_default()
    except Exception:
        return None


OVERLAY_FONT = rb2_load_overlay_font()


def rb2_overlay_timestamp_on_jpeg(jpeg_bytes):
    """
    Ajoute la date/heure en haut au centre de l'image JPEG.
    En cas d'erreur, retourne l'image originale pour ne jamais casser le flux.
    """
    if not OVERLAY_ENABLED or not PIL_AVAILABLE or not jpeg_bytes:
        return jpeg_bytes

    try:
        image = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
        draw = ImageDraw.Draw(image)

        text = rb2_datetime_overlay_text()
        font = OVERLAY_FONT

        # Calcul de la largeur/hauteur du texte.
        try:
            bbox = draw.textbbox((0, 0), text, font=font, stroke_width=2)
            text_w = bbox[2] - bbox[0]
            text_h = bbox[3] - bbox[1]
        except Exception:
            text_w, text_h = draw.textsize(text, font=font)

        x = max(0, int((image.width - text_w) / 2))
        y = int(OVERLAY_TOP_MARGIN)

        # Petite ombre/contour noir pour lecture en éclairage difficile.
        draw.text(
            (x, y),
            text,
            font=font,
            fill=(255, 255, 255),
            stroke_width=2,
            stroke_fill=(0, 0, 0),
        )

        out = io.BytesIO()
        image.save(out, format="JPEG", quality=OVERLAY_JPEG_QUALITY, optimize=False)
        return out.getvalue()

    except Exception:
        return jpeg_bytes



class StreamingOutput(io.BufferedIOBase):
    def __init__(self):
        self.frame = None
        self.condition = threading.Condition()
        self.frame_count = 0
        self.last_frame_time = 0.0

    def write(self, buf):
        raw_frame = bytes(buf)
        frame = rb2_overlay_timestamp_on_jpeg(raw_frame)

        with self.condition:
            self.frame = frame
            self.frame_count += 1
            self.last_frame_time = time.time()
            self.condition.notify_all()

        # FileOutput attend le nombre d'octets reçus, pas la taille modifiée.
        return len(buf)

    def get_frame(self, timeout=2.0):
        deadline = time.time() + timeout
        with self.condition:
            while self.frame is None and time.time() < deadline:
                self.condition.wait(timeout=0.2)
            return self.frame


output = StreamingOutput()
picam2 = Picamera2()

config = picam2.create_video_configuration(
    main={"size": (1280, 720)},
    controls={
        "AfMode": 2,
        "FrameRate": VIDEO_FPS
    }
)

picam2.configure(config)


def timestamp_name(prefix, suffix):
    return f"{prefix}_{datetime.now().strftime('%Y%m%d-%H%M%S')}{suffix}"


def video_worker(path):
    """
    Enregistre la vidéo à partir du flux JPEG déjà produit pour le MJPEG.
    Ainsi, on ne tente pas d'ouvrir une deuxième caméra CSI.
    """
    frames = 0
    error = None
    ffmpeg = shutil.which("ffmpeg")

    with VIDEO_LOCK:
        VIDEO_STATE["frames"] = 0
        VIDEO_STATE["error"] = None

    proc = None
    out_file = None

    try:
        if ffmpeg:
            # Entrée : suite d'images JPEG sur stdin.
            # Sortie : MP4 H.264 ultrafast, adapté au Zero 2 W.
            proc = subprocess.Popen(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-f", "image2pipe",
                    "-vcodec", "mjpeg",
                    "-r", str(VIDEO_FPS),
                    "-i", "-",
                    "-an",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-tune", "zerolatency",
                    "-pix_fmt", "yuv420p",
                    str(path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            with VIDEO_LOCK:
                VIDEO_STATE["format"] = "mp4"
        else:
            # Fallback : fichier MJPEG brut si ffmpeg n'est pas disponible.
            # Ce n'est pas l'idéal, mais ça permet de ne pas perdre l'inspection.
            path = path.with_suffix(".mjpg")
            out_file = open(path, "wb")
            with VIDEO_LOCK:
                VIDEO_STATE["path"] = str(path)
                VIDEO_STATE["format"] = "mjpg"

        last_written_frame_count = -1
        min_interval = 1.0 / float(VIDEO_FPS)
        next_time = time.time()

        while True:
            with VIDEO_LOCK:
                if not VIDEO_STATE["recording"]:
                    break

            with output.condition:
                output.condition.wait(timeout=1.0)
                frame = output.frame
                current_count = output.frame_count

            if frame is None:
                continue

            # Éviter d'écrire deux fois exactement la même image.
            if current_count == last_written_frame_count:
                continue
            last_written_frame_count = current_count

            now = time.time()
            if now < next_time:
                time.sleep(max(0.0, next_time - now))
            next_time = time.time() + min_interval

            if proc is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(frame)
                    proc.stdin.flush()
                except BrokenPipeError:
                    error = "ffmpeg: pipe brisée"
                    break
            elif out_file is not None:
                out_file.write(frame)

            frames += 1
            with VIDEO_LOCK:
                VIDEO_STATE["frames"] = frames

    except Exception as e:
        error = str(e)

    finally:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass

            try:
                stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            except Exception:
                stderr = ""

            try:
                proc.wait(timeout=8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

            if proc.returncode not in (0, None) and not error:
                error = stderr.strip() or f"ffmpeg returncode {proc.returncode}"

        if out_file is not None:
            try:
                out_file.close()
            except Exception:
                pass

        with VIDEO_LOCK:
            VIDEO_STATE["recording"] = False
            VIDEO_STATE["stopped_at"] = time.time()
            VIDEO_STATE["error"] = error


@app.route("/")
def index():
    return """
    <html>
      <head>
        <title>RB2 Zero Cam</title>
      </head>
      <body style="background:#111;color:#eee;font-family:Arial;">
        <h2>RB2 Zero 2 W Camera</h2>
        <p>Flux MJPEG : <a href="/stream.mjpg">/stream.mjpg</a></p>
        <p>Status : <a href="/status">/status</a></p>
        <p>Photo : <a href="/photo">/photo</a></p>
        <p>Vidéo status : <a href="/video_status">/video_status</a></p>
        <img src="/stream.mjpg" style="max-width:100%; background:#000;">
      </body>
    </html>
    """


@app.route("/status")
def status():
    age = time.time() - output.last_frame_time if output.last_frame_time else None
    with VIDEO_LOCK:
        video = dict(VIDEO_STATE)
    return jsonify({
        "ok": output.frame is not None,
        "frames": output.frame_count,
        "last_frame_age_s": age,
        "overlay": {
            "enabled": OVERLAY_ENABLED,
            "pil_available": PIL_AVAILABLE,
            "format": "jour mois année HH:MM:SS",
            "example": rb2_datetime_overlay_text(),
            "position": "haut centre",
        },
        "video": video,
    })


@app.route("/stream.mjpg")
def stream():
    def generate():
        while True:
            with output.condition:
                output.condition.wait(timeout=2.0)
                frame = output.frame

            if frame is None:
                continue

            yield (
                b"--FRAME\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n" +
                frame + b"\r\n"
            )

    return Response(generate(), mimetype="multipart/x-mixed-replace; boundary=FRAME")


@app.route("/photo", methods=["GET", "POST"])
def photo():
    frame = output.get_frame(timeout=3.0)

    if frame is None:
        return jsonify({
            "ok": False,
            "error": "Aucune image disponible"
        }), 503

    path = PHOTO_DIR / timestamp_name("rb2_photo", ".jpg")
    path.write_bytes(frame)

    return jsonify({
        "ok": True,
        "path": str(path),
        "filename": path.name,
        "bytes": len(frame)
    })


@app.route("/photo_latest")
def photo_latest():
    photos = sorted(PHOTO_DIR.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not photos:
        return jsonify({"ok": False, "error": "Aucune photo"}), 404
    return send_file(str(photos[0]), mimetype="image/jpeg", as_attachment=True)


@app.route("/video_status")
def video_status():
    with VIDEO_LOCK:
        state = dict(VIDEO_STATE)
    return jsonify({
        "ok": True,
        **state
    })


@app.route("/video_start", methods=["POST", "GET"])
def video_start():
    with VIDEO_LOCK:
        if VIDEO_STATE["recording"]:
            return jsonify({
                "ok": True,
                "recording": True,
                "already_recording": True,
                "path": VIDEO_STATE["path"],
                "frames": VIDEO_STATE["frames"],
                "error": VIDEO_STATE["error"],
            })

        path = VIDEO_DIR / timestamp_name("rb2_video", ".mp4")

        VIDEO_STATE["recording"] = True
        VIDEO_STATE["path"] = str(path)
        VIDEO_STATE["started_at"] = time.time()
        VIDEO_STATE["stopped_at"] = None
        VIDEO_STATE["frames"] = 0
        VIDEO_STATE["error"] = None
        VIDEO_STATE["format"] = "mp4" if shutil.which("ffmpeg") else "mjpg"

    t = threading.Thread(target=video_worker, args=(path,), daemon=True)
    t.start()

    return jsonify({
        "ok": True,
        "recording": True,
        "path": str(path),
        "format": VIDEO_STATE["format"]
    })


@app.route("/video_stop", methods=["POST", "GET"])
def video_stop():
    with VIDEO_LOCK:
        if not VIDEO_STATE["recording"]:
            return jsonify({
                "ok": True,
                "recording": False,
                "already_stopped": True,
                "path": VIDEO_STATE["path"],
                "frames": VIDEO_STATE["frames"],
                "error": VIDEO_STATE["error"],
            })

        VIDEO_STATE["recording"] = False
        path = VIDEO_STATE["path"]

    # Laisser le thread fermer le fichier / ffmpeg.
    time.sleep(0.8)

    with VIDEO_LOCK:
        state = dict(VIDEO_STATE)

    return jsonify({
        "ok": True,
        "recording": state["recording"],
        "path": path,
        "frames": state["frames"],
        "error": state["error"],
        "format": state["format"],
    })


@app.route("/video_toggle", methods=["POST", "GET"])
def video_toggle():
    with VIDEO_LOCK:
        recording = VIDEO_STATE["recording"]

    if recording:
        return video_stop()
    return video_start()


def safe_capture_file(kind, filename):
    kind = str(kind or "").strip()
    filename = str(filename or "").strip()

    if kind == "photos":
        base = PHOTO_DIR
        allowed = {".jpg", ".jpeg"}
    elif kind == "videos":
        base = VIDEO_DIR
        allowed = {".mp4", ".mjpg", ".avi", ".mov"}
    else:
        raise ValueError("Type invalide")

    # Aucun chemin relatif, aucun sous-dossier : nom de fichier seulement.
    name = Path(filename).name
    if not name or name != filename:
        raise ValueError("Nom de fichier invalide")

    path = (base / name).resolve()
    if base.resolve() not in path.parents:
        raise ValueError("Chemin refusé")

    if not path.exists() or not path.is_file():
        raise FileNotFoundError(name)

    if path.suffix.lower() not in allowed:
        raise ValueError("Extension refusée")

    return path


def capture_item(path):
    st = path.stat()
    return {
        "filename": path.name,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "mtime_text": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.route("/captures/list")
def captures_list():
    photos = sorted(PHOTO_DIR.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)
    videos = []
    for pat in ("*.mp4", "*.mjpg", "*.avi", "*.mov"):
        videos.extend(VIDEO_DIR.glob(pat))
    videos = sorted(videos, key=lambda p: p.stat().st_mtime, reverse=True)

    return jsonify({
        "ok": True,
        "photo_dir": str(PHOTO_DIR),
        "video_dir": str(VIDEO_DIR),
        "photos": [capture_item(p) for p in photos],
        "videos": [capture_item(p) for p in videos],
    })


@app.route("/captures/file/<kind>/<path:filename>")
def captures_file(kind, filename):
    try:
        path = safe_capture_file(kind, filename)
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "Fichier introuvable"}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    return send_file(str(path), as_attachment=True, download_name=path.name)


class _ZipStreamBuffer:
    """Destination « fichier » non repositionnable pour zipfile : on récupère
    les octets au fur et à mesure pour les envoyer pendant la construction."""

    def __init__(self):
        self.chunks = []
        self.pos = 0

    def write(self, data):
        self.chunks.append(bytes(data))
        self.pos += len(data)
        return len(data)

    def tell(self):
        return self.pos

    def flush(self):
        pass

    def drain(self):
        out = b"".join(self.chunks)
        self.chunks = []
        return out


@app.route("/captures/zip", methods=["POST"])
def captures_zip():
    data = request.get_json(silent=True) or {}
    files = data.get("files", [])

    if not isinstance(files, list) or not files:
        return jsonify({"ok": False, "error": "Aucun fichier demandé"}), 400

    # Ménage : zips laissés sur la carte SD par l'ancienne version.
    for old in CAPTURE_ROOT.glob("rb2_captures_*.zip"):
        try:
            old.unlink()
        except Exception:
            pass

    selected = []
    for item in files:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind", ""))
        filename = str(item.get("filename", ""))
        try:
            path = safe_capture_file(kind, filename)
        except Exception:
            continue
        arc_dir = "photos" if kind == "photos" else "videos"
        selected.append((path, f"{arc_dir}/{path.name}"))

    if not selected:
        return jsonify({"ok": False, "error": "Aucun fichier valide dans la sélection"}), 400

    zip_name = f"rb2_captures_{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"

    def generate():
        # Zip construit EN FLUX, sans fichier temporaire : l'envoi commence
        # tout de suite. ZIP_STORED : jpg/mp4 sont déjà compressés (DEFLATE
        # ne gagnait rien et prenait ~4 min de CPU sur le Zero).
        buf = _ZipStreamBuffer()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
            for path, arcname in selected:
                try:
                    zinfo = zipfile.ZipInfo.from_file(str(path), arcname=arcname)
                    zinfo.compress_type = zipfile.ZIP_STORED
                    with open(path, "rb") as src, z.open(zinfo, "w", force_zip64=True) as dst:
                        while True:
                            chunk = src.read(256 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                            out = buf.drain()
                            if out:
                                yield out
                except Exception:
                    continue
                out = buf.drain()
                if out:
                    yield out
        out = buf.drain()
        if out:
            yield out

    resp = Response(generate(), mimetype="application/zip")
    resp.headers["Content-Disposition"] = f'attachment; filename="{zip_name}"'
    return resp


@app.route("/captures/delete", methods=["POST"])
def captures_delete():
    """
    Supprime uniquement les fichiers explicitement cochés dans la page RÉCUP.
    Réutilise safe_capture_file() pour refuser tout chemin ou extension suspecte.
    """
    data = request.get_json(silent=True) or {}
    files = data.get("files", [])

    if not isinstance(files, list) or not files:
        return jsonify({"ok": False, "error": "Aucun fichier demandé"}), 400

    deleted = []
    errors = []

    with VIDEO_LOCK:
        active_video_path = VIDEO_STATE.get("path") if VIDEO_STATE.get("recording") else ""

    for item in files:
        if not isinstance(item, dict):
            errors.append({"item": str(item), "error": "Entrée invalide"})
            continue

        kind = str(item.get("kind", ""))
        filename = str(item.get("filename", ""))

        try:
            path = safe_capture_file(kind, filename)

            # Ne jamais supprimer le fichier vidéo actuellement en cours d'écriture.
            if active_video_path and path.resolve() == Path(active_video_path).resolve():
                errors.append({"kind": kind, "filename": filename, "error": "Vidéo en cours d'enregistrement"})
                continue

            size = path.stat().st_size
            path.unlink()
            deleted.append({
                "kind": kind,
                "filename": filename,
                "size": size,
            })

        except FileNotFoundError:
            errors.append({"kind": kind, "filename": filename, "error": "Fichier introuvable"})
        except Exception as e:
            errors.append({"kind": kind, "filename": filename, "error": str(e)})

    return jsonify({
        "ok": True,
        "deleted_count": len(deleted),
        "error_count": len(errors),
        "deleted": deleted,
        "errors": errors,
    })


if __name__ == "__main__":
    picam2.start_recording(MJPEGEncoder(), FileOutput(output))
    try:
        app.run(host="0.0.0.0", port=8080, threaded=True)
    finally:
        with VIDEO_LOCK:
            VIDEO_STATE["recording"] = False
        try:
            picam2.stop_recording()
        except Exception:
            pass
