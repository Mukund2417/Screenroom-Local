"""Offline movie library and range-capable streaming server (Python 3.13)."""
from __future__ import annotations

import argparse
import hashlib
import io
import logging
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import warnings
import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pillow_heif
import pillow_jxl  # Registers JPEG XL with Pillow.
from PIL import Image, ImageOps
from flask import Flask, Response, abort, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

LOG = logging.getLogger("movie_server")
APP_VERSION = "1.0.0"
FORMATS = {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".webm": "video/webm"}
PHOTO_FORMATS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".jpe": "image/jpeg", ".jfif": "image/jpeg", ".apng": "image/png",
                 ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif",
                 ".bmp": "image/bmp"}
RAW_EXTENSIONS = {".3fr", ".arw", ".bay", ".cap", ".cr2", ".cr3", ".crw", ".dcr", ".dng",
                  ".erf", ".fff", ".iiq", ".k25", ".kc2", ".kdc", ".mdc", ".mef", ".mos",
                  ".mrw", ".nef", ".nrw", ".orf", ".pef", ".raf", ".raw", ".rw2", ".rwl",
                  ".sr2", ".srf", ".srw", ".x3f"}
CONVERTED_PHOTO_EXTENSIONS = RAW_EXTENSIONS | {
    ".heic", ".heif", ".hif", ".jxl", ".tif", ".tiff", ".jp2", ".j2k", ".jpf", ".jpx",
    ".tga", ".icb", ".vda", ".vst", ".pcx", ".pbm", ".pgm", ".ppm", ".pnm", ".ico", ".cur", ".icns",
    ".qoi", ".psd", ".dds", ".sgi", ".rgb", ".rgba", ".bw", ".xbm", ".xpm", ".fits", ".mpo",
}
PHOTO_EXTENSIONS = set(PHOTO_FORMATS) | CONVERTED_PHOTO_EXTENSIONS
SAFE_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "AVIF", "BMP", "DIB", "HEIF", "JXL",
                      "TIFF", "JPEG2000", "TGA", "PCX", "PPM", "ICO", "CUR", "ICNS",
                      "QOI", "PSD", "DDS", "SGI", "XBM", "XPM", "FITS", "MPO")
MAX_PHOTO_PIXELS = 150_000_000
pillow_heif.register_heif_opener()
Image.init()
TEXT_SUBTITLES = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
CREATE_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
HEX_KEY = re.compile(r"^[a-f0-9]{64}$")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def display_title(path: Path) -> tuple[str, str]:
    name = re.sub(r"^(?:\[[^\]]+\]|\([^)]+\))[ ._-]*", "", path.stem).strip()
    year_match = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", name)
    year = year_match.group(1) if year_match else ""
    if year_match:
        name = name[:year_match.start()]
    else:
        name = re.split(r"[\s._-]+(?:2160p|1080p|720p|480p|bluray|web.?dl|x264|x265)\b",
                        name, maxsplit=1, flags=re.I)[0]
    name = re.sub(r"[._]+", " ", name).strip(" -_")
    words = name.split()
    small = {"of", "the", "and", "in", "a", "an", "to", "for", "on"}
    name = " ".join(w.lower() if i and w.lower() in small else
                    (w[:1].upper() + w[1:] if w.islower() else w)
                    for i, w in enumerate(words))
    return name or path.stem, year


@dataclass(frozen=True)
class Movie:
    id: str
    path: Path
    title: str
    year: str
    size: int
    mtime_ns: int
    fingerprint: str

    def public(self) -> dict:
        return {"id": self.id, "title": self.title, "year": self.year,
                "format": self.path.suffix[1:].upper(), "size": self.size}


@dataclass(frozen=True)
class Photo:
    id: str
    path: Path
    size: int
    mtime_ns: int
    fingerprint: str

    def public(self) -> dict:
        return {"id": self.id, "title": self.path.stem,
                "format": self.path.suffix[1:].upper(), "size": self.size}


def find_ffmpeg() -> str | None:
    configured = os.environ.get("FFMPEG_BINARY")
    if configured:
        return str(Path(configured).resolve()) if Path(configured).is_file() else None
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError, OSError):
        return None


class MovieService:
    def __init__(self, root: Path, data: Path, ffmpeg: str | None):
        self.root = root.resolve()
        self.data = data.resolve()
        self.ffmpeg = ffmpeg
        self.cache = self.data / "cache"
        self.prepared = self.cache / "prepared"
        self.posters = self.cache / "posters"
        self.photo_thumbnails = self.cache / "photo-thumbnails"
        self.photo_previews = self.cache / "photo-previews"
        self.subtitles = self.cache / "subtitles"
        for folder in (self.prepared, self.posters, self.photo_thumbnails, self.photo_previews, self.subtitles):
            folder.mkdir(parents=True, exist_ok=True)
        self.scan_lock = threading.Lock()
        self.movies: dict[str, Movie] = {}
        self.photos: dict[str, Photo] = {}
        self.scanned = 0.0
        self.probe_lock = threading.Lock()
        self.probes: dict[str, dict] = {}
        self.job_lock = threading.RLock()
        self.jobs: dict[str, dict] = {}
        self.processes: set[subprocess.Popen] = set()
        self.closing = False
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="movie-prepare")
        self.image_slots = threading.BoundedSemaphore(2)
        self.poster_lock = threading.Lock()
        self.poster_locks: dict[str, threading.Lock] = {}
        self.photo_slots = threading.BoundedSemaphore(1)

    def scan(self, force: bool = False) -> dict[str, Movie]:
        with self.scan_lock:
            if not force and time.monotonic() - self.scanned < 2:
                return self.movies
            found, photos = {}, {}
            stack = [self.root]
            while stack:
                folder = stack.pop()
                try:
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            if entry.name.startswith(".") or entry.name == "__pycache__":
                                continue
                            p = Path(entry.path)
                            try:
                                if entry.is_symlink() or p.is_junction():
                                    continue
                                resolved = p.resolve(strict=True)
                                if not resolved.is_relative_to(self.root) or resolved.is_relative_to(self.data):
                                    continue
                                if entry.is_dir(follow_symlinks=False):
                                    stack.append(resolved)
                                    continue
                                suffix = p.suffix.lower()
                                if suffix not in FORMATS and suffix not in PHOTO_EXTENSIONS:
                                    continue
                                info = entry.stat(follow_symlinks=False)
                                if not stat.S_ISREG(info.st_mode):
                                    continue
                                relative = resolved.relative_to(self.root).as_posix()
                                key = relative.casefold() if os.name == "nt" else relative
                                fingerprint = digest(f"{key}\0{info.st_size}\0{info.st_mtime_ns}")
                                if suffix in PHOTO_EXTENSIONS:
                                    photo_id = digest("photo\0" + key)[:24]
                                    photos[photo_id] = Photo(photo_id, resolved, info.st_size,
                                                             info.st_mtime_ns, fingerprint)
                                else:
                                    movie_id = digest(key)[:24]
                                    title, year = display_title(p)
                                    found[movie_id] = Movie(movie_id, resolved, title, year,
                                                            info.st_size, info.st_mtime_ns, fingerprint)
                            except (OSError, ValueError):
                                continue
                except OSError:
                    LOG.warning("Could not scan a library directory")
            self.movies = found
            self.photos = photos
            self.scanned = time.monotonic()
            return found

    def get(self, movie_id: str) -> Movie:
        if not re.fullmatch(r"[a-f0-9]{24}", movie_id):
            abort(404)
        movie = self.scan().get(movie_id) or self.scan(force=True).get(movie_id)
        if not movie:
            abort(404)
        try:
            path = movie.path.resolve(strict=True)
            info = path.stat()
            if (path != movie.path or not path.is_relative_to(self.root)
                    or path.is_relative_to(self.data) or path.suffix.lower() not in FORMATS
                    or not stat.S_ISREG(info.st_mode)):
                abort(404)
            if info.st_size != movie.size or info.st_mtime_ns != movie.mtime_ns:
                movie = self.scan(force=True).get(movie_id)
                if not movie:
                    abort(404)
        except (OSError, ValueError):
            abort(404)
        return movie

    def get_photo(self, photo_id: str) -> Photo:
        if not re.fullmatch(r"[a-f0-9]{24}", photo_id):
            abort(404)
        self.scan()
        photo = self.photos.get(photo_id)
        if not photo:
            self.scan(force=True)
            photo = self.photos.get(photo_id)
        if not photo:
            abort(404)
        try:
            path = photo.path.resolve(strict=True)
            info = path.stat()
            if (path != photo.path or not path.is_relative_to(self.root)
                    or path.is_relative_to(self.data) or path.suffix.lower() not in PHOTO_EXTENSIONS
                    or not stat.S_ISREG(info.st_mode)):
                abort(404)
            if info.st_size != photo.size or info.st_mtime_ns != photo.mtime_ns:
                self.scan(force=True)
                photo = self.photos.get(photo_id)
                if not photo:
                    abort(404)
        except (OSError, ValueError):
            abort(404)
        return photo

    def open_photo(self, photo: Photo, thumbnail: bool) -> Image.Image:
        """Decode a raster image without invoking external programs or reading network resources."""
        limit = 480 if thumbnail else 5120
        suffix = photo.path.suffix.lower()
        if suffix in RAW_EXTENSIONS:
            import rawpy
            try:
                with rawpy.imread(str(photo.path)) as raw:
                    pixels = raw.sizes.width * raw.sizes.height
                    if pixels > MAX_PHOTO_PIXELS:
                        raise ValueError("Camera image exceeds the pixel limit")
                    image = None
                    if thumbnail:
                        try:
                            thumb = raw.extract_thumb()
                            if thumb.format == rawpy.ThumbFormat.JPEG:
                                with Image.open(io.BytesIO(thumb.data), formats=("JPEG",)) as source:
                                    orientation = source.getexif().get(274)
                                    image = ImageOps.exif_transpose(source)
                            else:
                                orientation = None
                                image = Image.fromarray(thumb.data)
                            if not orientation:
                                flip = {3: Image.Transpose.ROTATE_180, 5: Image.Transpose.ROTATE_90,
                                        6: Image.Transpose.ROTATE_270}.get(raw.sizes.flip)
                                if flip is not None:
                                    image = image.transpose(flip)
                        except (rawpy.LibRawError, OSError, ValueError):
                            image = None
                    if image is None:
                        array = raw.postprocess(half_size=thumbnail or pixels > 40_000_000,
                                                use_camera_wb=True, output_bps=8)
                        image = Image.fromarray(array)
            except rawpy.LibRawError as error:
                raise ValueError("This camera RAW file is not supported by LibRaw") from error
        else:
            formats = tuple(f for f in SAFE_IMAGE_FORMATS if f in Image.OPEN) + ("HEIF",)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(photo.path, formats=formats) as source:
                    if source.width * source.height > MAX_PHOTO_PIXELS:
                        raise ValueError("Image exceeds the pixel limit")
                    source.thumbnail((limit, limit), Image.Resampling.LANCZOS, reducing_gap=3.0)
                    image = ImageOps.exif_transpose(source)
        if image.width * image.height > MAX_PHOTO_PIXELS:
            raise ValueError("Image exceeds the pixel limit")
        image.thumbnail((limit, limit), Image.Resampling.LANCZOS, reducing_gap=3.0)
        if image.mode.startswith("I;16") or image.mode in ("I", "F"):
            integer = image.convert("I")
            low, high = integer.getextrema()
            if high > 255 and high > low:
                integer = integer.point(lambda value: (value - low) * (255.0 / (high - low)))
            image = integer.convert("L")
        return image

    def render_photo(self, photo: Photo, thumbnail: bool = False) -> Path | None:
        folder = self.photo_thumbnails if thumbnail else self.photo_previews
        key = digest(f"photo-render-v2:{photo.fingerprint}:{thumbnail}")
        with self.poster_lock:
            lock = self.poster_locks.setdefault("photo-render:" + key, threading.Lock())
        with lock:
            for extension in ((".jpg",) if thumbnail else (".jpg", ".png")):
                output = folder / (key + extension)
                if output.is_file() and not output.is_symlink():
                    return output
            if not self.photo_slots.acquire(timeout=60):
                abort(503)
            temporary = None
            image = None
            try:
                image = self.open_photo(photo, thumbnail)
                alpha = "A" in image.getbands() or "transparency" in image.info
                extension = ".png" if alpha and not thumbnail else ".jpg"
                output = folder / (key + extension)
                if alpha:
                    rgba = image.convert("RGBA")
                    if thumbnail:
                        background = Image.new("RGBA", rgba.size, (20, 21, 30, 255))
                        image = Image.alpha_composite(background, rgba).convert("RGB")
                    else:
                        image = rgba
                else:
                    image = image.convert("RGB")
                fd, temporary = tempfile.mkstemp(prefix="photo-", suffix=extension, dir=folder)
                os.close(fd)
                if extension == ".png":
                    image.save(temporary, format="PNG", optimize=False)
                else:
                    image.save(temporary, format="JPEG", quality=88 if thumbnail else 95,
                               optimize=True)
                os.replace(temporary, output)
                temporary = None
                return output
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                LOG.debug("Could not render photo", exc_info=True)
                return None
            finally:
                self.photo_slots.release()
                if temporary:
                    Path(temporary).unlink(missing_ok=True)

    def probe(self, movie: Movie) -> dict:
        empty = {"duration": 0.0, "video": None, "audio": [], "subtitles": []}
        if not self.ffmpeg:
            return empty
        with self.probe_lock:
            if movie.fingerprint in self.probes:
                return self.probes[movie.fingerprint]
            try:
                result = subprocess.run(
                    [self.ffmpeg, "-nostdin", "-hide_banner", "-protocol_whitelist", "file,pipe",
                     "-i", str(movie.path)], capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=30, creationflags=CREATE_FLAGS)
            except (OSError, subprocess.TimeoutExpired):
                LOG.warning("Could not inspect a movie")
                return empty
            text = result.stderr
            duration = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
            seconds = (int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])) if duration else 0.0
            info = {"duration": seconds, "video": None, "audio": [], "subtitles": []}
            pattern = r"Stream #0:(\d+)(?:\[[^\]]+\])?(?:\(([^)]+)\))?:\s*(Video|Audio|Subtitle):\s*([^\s,]+)([^\r\n]*)"
            for match in re.finditer(pattern, text):
                index, language, kind, codec, details = match.groups()
                stream = {"index": int(index), "language": language or "und",
                          "codec": codec.lower(), "default": "(default)" in details}
                if kind == "Video" and "(attached pic)" not in details and info["video"] is None:
                    stream["browserCopy"] = codec.lower() == "h264" and bool(re.search(r"\byuvj?420p\b", details))
                    info["video"] = stream
                elif kind == "Audio":
                    info["audio"].append(stream)
                elif kind == "Subtitle" and codec.lower() in TEXT_SUBTITLES:
                    info["subtitles"].append(stream)
            self.probes[movie.fingerprint] = info
            return info

    def prepare(self, movie: Movie, mode: str, audio_index: int | None) -> tuple[dict, int]:
        if not self.ffmpeg:
            return {"error": "FFmpeg is unavailable. Install the server dependencies."}, 503
        if mode not in ("auto", "compatible"):
            return {"error": "Invalid preparation mode."}, 400
        info = self.probe(movie)
        if not info["video"]:
            return {"error": "Could not read a video stream from this file."}, 422
        audio = info["audio"]
        if audio_index is None and audio:
            audio_index = next((a["index"] for a in audio if a["default"]), audio[0]["index"])
        if audio_index is not None and not any(a["index"] == audio_index for a in audio):
            return {"error": "Invalid audio track."}, 400
        key = digest(f"prepare-v2:{movie.fingerprint}:{mode}:{audio_index}")
        output = self.prepared / (key + ".mp4")
        with self.job_lock:
            if self.closing:
                return {"error": "Server is shutting down."}, 503
            if output.is_file() and not output.is_symlink():
                return {"key": key, "status": "ready", "progress": 100,
                        "url": f"/media/prepared/{key}"}, 200
            if key in self.jobs and self.jobs[key]["status"] in ("queued", "running"):
                return self.public_job(key), 202
            if sum(j["status"] in ("queued", "running") for j in self.jobs.values()) >= 4:
                return {"error": "The preparation queue is full. Try again later."}, 503
            self.jobs[key] = {"status": "queued", "progress": 0}
            self.executor.submit(self._run_prepare, key, movie, info, mode, audio_index, output)
            return self.public_job(key), 202

    def public_job(self, key: str) -> dict:
        with self.job_lock:
            job = self.jobs.get(key)
            if not job:
                path = self.prepared / (key + ".mp4")
                if path.is_file() and not path.is_symlink():
                    return {"key": key, "status": "ready", "progress": 100,
                            "url": f"/media/prepared/{key}"}
                abort(404)
            result = {"key": key, **job}
            if job["status"] == "ready":
                result["url"] = f"/media/prepared/{key}"
            return result

    def _run_prepare(self, key, movie, info, mode, audio_index, output):
        temporary = None
        proc = None
        try:
            with self.job_lock:
                self.jobs[key]["status"] = "running"
                if self.closing:
                    raise RuntimeError("Server stopping")
            fd, temporary = tempfile.mkstemp(prefix="prepare-", suffix=".mp4", dir=self.prepared)
            os.close(fd)
            video = info["video"]
            copy_video = mode == "auto" and video["browserCopy"]
            selected_audio = next((a for a in info["audio"] if a["index"] == audio_index), None)
            cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   "-protocol_whitelist", "file,pipe", "-i", str(movie.path),
                   "-map", f"0:{video['index']}"]
            if selected_audio:
                cmd += ["-map", f"0:{audio_index}"]
            cmd += ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"]
            if copy_video:
                cmd += ["-c:v", "copy"]
            else:
                cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-pix_fmt", "yuv420p", "-threads", "2"]
            if selected_audio:
                if selected_audio["codec"] == "aac" and mode == "auto":
                    cmd += ["-c:a", "copy"]
                else:
                    cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
            cmd += ["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", temporary]
            with tempfile.TemporaryFile() as errors:
                with self.job_lock:
                    if self.closing:
                        raise RuntimeError("Server stopping")
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors, text=True,
                                            encoding="utf-8", errors="replace", creationflags=CREATE_FLAGS)
                    self.processes.add(proc)
                assert proc.stdout is not None
                for line in proc.stdout:
                    if line.startswith("out_time_us=") and info["duration"] > 0:
                        try:
                            progress = min(99, max(0, int(int(line.split("=", 1)[1]) / 1_000_000
                                                           / info["duration"] * 100)))
                            with self.job_lock:
                                self.jobs[key]["progress"] = progress
                        except ValueError:
                            pass
                code = proc.wait()
                if code:
                    errors.seek(0)
                    LOG.error("FFmpeg preparation failed: %s", errors.read(2000).decode("utf-8", "replace"))
                    raise RuntimeError("FFmpeg failed")
            if not Path(temporary).stat().st_size:
                raise RuntimeError("Empty output")
            os.replace(temporary, output)
            temporary = None
            with self.job_lock:
                self.jobs[key] = {"status": "ready", "progress": 100}
        except (OSError, RuntimeError, subprocess.SubprocessError):
            LOG.exception("Movie preparation failed")
            with self.job_lock:
                self.jobs[key] = {"status": "error", "progress": 0,
                                  "error": "Preparation failed. Check the server log or try compatibility mode."}
        finally:
            if proc:
                if proc.stdout:
                    proc.stdout.close()
                with self.job_lock:
                    self.processes.discard(proc)
            if temporary:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass

    def poster(self, movie: Movie) -> Path | None:
        with self.poster_lock:
            lock = self.poster_locks.setdefault(movie.fingerprint, threading.Lock())
        with lock:
            return self._make_poster(movie)

    def _make_poster(self, movie: Movie) -> Path | None:
        if not self.ffmpeg:
            return None
        output = self.posters / (digest("poster-v2:" + movie.fingerprint) + ".jpg")
        if output.is_file() and not output.is_symlink():
            return output
        if not self.image_slots.acquire(timeout=2):
            return None
        temporary = None
        try:
            if output.is_file() and not output.is_symlink():
                return output
            info = self.probe(movie)
            if not info["video"]:
                return None
            fd, temporary = tempfile.mkstemp(prefix="poster-", suffix=".jpg", dir=self.posters)
            os.close(fd)
            position = self._choose_poster_frame(movie, info)
            for seek in (position, 0):
                result = subprocess.run(
                    [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                     "-protocol_whitelist", "file,pipe", "-ss", str(seek), "-i", str(movie.path),
                     "-map", f"0:{info['video']['index']}", "-frames:v", "1",
                     "-vf", "scale=960:-2", "-q:v", "3", temporary],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=35,
                    creationflags=CREATE_FLAGS)
                if result.returncode == 0 and Path(temporary).stat().st_size > 0:
                    os.replace(temporary, output)
                    temporary = None
                    return output
        except (OSError, subprocess.TimeoutExpired):
            LOG.debug("Poster generation failed", exc_info=True)
        finally:
            self.image_slots.release()
            if temporary:
                Path(temporary).unlink(missing_ok=True)
        return None

    def _choose_poster_frame(self, movie: Movie, info: dict) -> float:
        """Sample small frames and avoid near-black opening credits."""
        duration = info["duration"]
        if duration < 2:
            return 0
        best_score, best_time = -1.0, duration * .2
        for fraction in (.12, .28, .48, .68, .84):
            position = duration * fraction
            try:
                result = subprocess.run(
                    [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                     "-protocol_whitelist", "file,pipe", "-ss", str(position), "-i", str(movie.path),
                     "-map", f"0:{info['video']['index']}", "-frames:v", "1",
                     "-vf", "scale=64:36,format=gray", "-threads", "1",
                     "-f", "rawvideo", "pipe:1"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
                    creationflags=CREATE_FLAGS)
                pixels = result.stdout
                if result.returncode or len(pixels) != 64 * 36:
                    continue
                mean = sum(pixels) / len(pixels)
                variance = sum((p - mean) ** 2 for p in pixels) / len(pixels)
                edges = sum(abs(pixels[i] - pixels[i - 1])
                            for i in range(1, len(pixels)) if i % 64) / len(pixels)
                exposure = max(0, min(1, mean / 55, (255 - mean) / 55))
                score = (math.sqrt(variance) * .7 + edges * .3) * exposure
                if score > best_score:
                    best_score, best_time = score, position
            except (OSError, subprocess.TimeoutExpired):
                continue
        return best_time

    def subtitle(self, movie: Movie, index: int) -> Path:
        info = self.probe(movie)
        if not self.ffmpeg or not any(s["index"] == index for s in info["subtitles"]):
            abort(404)
        key = digest(f"vtt-v1:{movie.fingerprint}:{index}")
        output = self.subtitles / (key + ".vtt")
        if output.is_file() and not output.is_symlink():
            return output
        if not self.image_slots.acquire(timeout=2):
            abort(503)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix="subtitle-", suffix=".vtt", dir=self.subtitles)
            os.close(fd)
            result = subprocess.run(
                [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-protocol_whitelist", "file,pipe", "-i", str(movie.path),
                 "-map", f"0:{index}", "-c:s", "webvtt", "-f", "webvtt", temporary],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
                creationflags=CREATE_FLAGS)
            if result.returncode or not Path(temporary).stat().st_size:
                abort(422)
            os.replace(temporary, output)
            temporary = None
            return output
        except (OSError, subprocess.TimeoutExpired):
            abort(503)
        finally:
            self.image_slots.release()
            if temporary:
                Path(temporary).unlink(missing_ok=True)

    def close(self):
        with self.job_lock:
            self.closing = True
            for proc in list(self.processes):
                if proc.poll() is None:
                    proc.terminate()
        self.executor.shutdown(wait=True, cancel_futures=True)


def create_app(movie_root: Path | None = None, data_dir: Path | None = None,
               ffmpeg: str | None = None) -> Flask:
    root = Path(movie_root or os.environ.get("MOVIE_ROOT") or Path(__file__).resolve().parent).resolve()
    data = Path(data_dir or os.environ.get("STREAMER_DATA") or root / ".streamer").resolve()
    if not root.is_dir():
        raise ValueError("The movie folder does not exist")
    service = MovieService(root, data, find_ffmpeg() if ffmpeg is None else (ffmpeg or None))
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 8192
    app.extensions["movie_service"] = service

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        response = error.get_response()
        if request.path.startswith("/api/"):
            response.data = app.json.dumps({"error": error.description})
            response.content_type = "application/json"
        return response

    def ranged_file(path: Path, mimetype: str, etag: str):
        response = send_file(path, mimetype=mimetype, conditional=True, etag=etag, max_age=0)
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["Cache-Control"] = "private, no-cache"
        return response

    @app.get("/")
    def index():
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/health")
    def health():
        return jsonify(service="local-movie-server", status="ok", version=APP_VERSION, ffmpeg=bool(service.ffmpeg),
                       pid=os.getpid())

    @app.get("/api/library")
    def library():
        movies = sorted(service.scan().values(), key=lambda m: m.title.casefold())
        photos = sorted(service.photos.values(), key=lambda p: p.path.stem.casefold())
        return jsonify(movies=[m.public() for m in movies], photos=[p.public() for p in photos],
                       ffmpeg=bool(service.ffmpeg))

    @app.get("/api/movie/<movie_id>/info")
    def movie_info(movie_id):
        movie = service.get(movie_id)
        info = service.probe(movie)
        return jsonify(**movie.public(), duration=info["duration"], audio=info["audio"],
                       subtitles=info["subtitles"], ffmpeg=bool(service.ffmpeg))

    @app.get("/media/<movie_id>")
    def media(movie_id):
        movie = service.get(movie_id)
        return ranged_file(movie.path, FORMATS[movie.path.suffix.lower()], movie.fingerprint)

    @app.get("/photo/<photo_id>")
    def photo_file(photo_id):
        photo = service.get_photo(photo_id)
        mimetype = PHOTO_FORMATS.get(photo.path.suffix.lower())
        if mimetype:
            return ranged_file(photo.path, mimetype, photo.fingerprint)
        preview = service.render_photo(photo)
        if not preview:
            abort(422)
        return ranged_file(preview, "image/png" if preview.suffix == ".png" else "image/jpeg",
                           digest("photo-preview-v2:" + photo.fingerprint))

    @app.get("/photo/thumb/<photo_id>")
    def photo_thumb(photo_id):
        photo = service.get_photo(photo_id)
        thumbnail = service.render_photo(photo, thumbnail=True)
        if not thumbnail:
            mimetype = PHOTO_FORMATS.get(photo.path.suffix.lower())
            if mimetype:
                return ranged_file(photo.path, mimetype, photo.fingerprint)
            abort(422)
        response = send_file(thumbnail, mimetype="image/jpeg", conditional=True,
                             etag=digest("photo-thumb-v2:" + photo.fingerprint), max_age=0)
        response.headers["Cache-Control"] = "private, no-cache"
        return response

    @app.post("/api/movie/<movie_id>/prepare")
    def prepare(movie_id):
        if not request.is_json or request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(403)
        origin = request.headers.get("Origin")
        if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
            abort(403)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400)
        audio = data.get("audio")
        if audio is not None and (type(audio) is not int or audio < 0):
            abort(400)
        result, code = service.prepare(service.get(movie_id), data.get("mode", "auto"), audio)
        return jsonify(result), code

    @app.get("/api/jobs/<key>")
    def job(key):
        if not HEX_KEY.fullmatch(key):
            abort(404)
        return jsonify(service.public_job(key))

    @app.get("/media/prepared/<key>")
    def prepared(key):
        if not HEX_KEY.fullmatch(key):
            abort(404)
        path = service.prepared / (key + ".mp4")
        if not path.is_file() or path.is_symlink():
            abort(404)
        return ranged_file(path, "video/mp4", key)

    @app.get("/poster/<movie_id>")
    def poster(movie_id):
        movie = service.get(movie_id)
        path = service.poster(movie)
        if not path:
            abort(404)
        return send_file(path, mimetype="image/jpeg", conditional=True,
                         etag=digest("poster-v2:" + movie.fingerprint), max_age=3600)

    @app.get("/subtitles/<movie_id>/<int:index>.vtt")
    def subtitle(movie_id, index):
        path = service.subtitle(service.get(movie_id), index)
        return send_file(path, mimetype="text/vtt", conditional=True, max_age=86400)

    return app


def local_addresses() -> list[str]:
    addresses = {"127.0.0.1"}
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            addresses.add(item[4][0])
    except OSError:
        pass
    return sorted(addresses, key=lambda a: (a != "127.0.0.1", a))


def main():
    from waitress import create_server
    parser = argparse.ArgumentParser(description="Offline movie streaming server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=6789)
    control = parser.add_mutually_exclusive_group()
    control.add_argument("--status", action="store_true")
    control.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    root = Path(os.environ.get("MOVIE_ROOT") or Path(__file__).resolve().parent).resolve()
    data = Path(os.environ.get("STREAMER_DATA") or root / ".streamer").resolve()
    pid_file, stop_file = data / "server.pid", data / "stop.request"
    if args.status or args.stop:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/api/health", timeout=3) as response:
                health = json.load(response)
            if health.get("service") != "local-movie-server":
                raise ValueError("Another service is using the port")
            if args.status:
                print(f"Movie server is running on port {args.port}.")
                return
            pid = pid_file.read_text(encoding="ascii").strip()
            if pid != str(health["pid"]):
                raise ValueError("Server process does not match the local PID file")
            stop_file.write_text(pid, encoding="ascii")
            for _ in range(60):
                if not pid_file.exists():
                    print("Movie server stopped.")
                    return
                time.sleep(.25)
            raise TimeoutError("Server is still stopping")
        except (OSError, ValueError, KeyError, urllib.error.URLError) as error:
            print(f"Movie server control failed: {error}", flush=True)
            raise SystemExit(1) from error
    app = create_app()
    service = app.extensions["movie_service"]
    server = None
    thread = None
    stopped = threading.Event()
    try:
        server = create_server(app, host=args.host, port=args.port, threads=8,
                               max_request_body_size=8192, expose_tracebacks=False)
        stop_file.unlink(missing_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="ascii")
        print(f"Movie server listening on {args.host}:{args.port}", flush=True)
        for address in local_addresses():
            print(f"  http://{address}:{args.port}", flush=True)
        print("Keep this window open. Press Ctrl+C to stop.", flush=True)
        def run_server():
            try:
                server.run()
            finally:
                stopped.set()
        thread = threading.Thread(target=run_server, name="waitress-server", daemon=True)
        thread.start()
        while not stopped.wait(.5):
            try:
                if stop_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                    break
            except FileNotFoundError:
                pass
    except KeyboardInterrupt:
        print("\nStopping movie server.", flush=True)
    finally:
        if server:
            server.close()
        service.close()
        if server:
            server.task_dispatcher.shutdown()
        if thread:
            thread.join(timeout=2)
        try:
            if pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
                stop_file.unlink(missing_ok=True)
        except OSError:
            pass


# Embedded offline interface.
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#101116">
<title>Screenroom · Local movies</title>
<style>
:root{color-scheme:dark;--bg:#101116;--surface:#191b23;--raised:#22242e;--line:#30323e;--text:#f3f2f8;--muted:#a1a2b2;--accent:#b5a5ff;--accent-strong:#9983ff;--radius:18px;font-family:Inter,"Segoe UI",system-ui,-apple-system,sans-serif;-webkit-font-smoothing:antialiased}
*{box-sizing:border-box}
body{margin:0;min-width:320px;background:radial-gradient(ellipse at 78% -25%,#242039 0,transparent 45%),var(--bg);color:var(--text);min-height:100vh}
button,input,select{font:inherit}
button{cursor:pointer;color:inherit}
button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
button:disabled{opacity:.5;cursor:wait}
[hidden]{display:none!important}
.icon{display:inline-block;width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none;vertical-align:middle}
.topbar{height:72px;display:flex;align-items:center;justify-content:space-between;padding:0 clamp(20px,5vw,80px);border-bottom:1px solid var(--line);background:rgba(16,17,22,.8)}
.brand{display:flex;align-items:center;gap:11px;border:0;background:none;padding:0;font-weight:720;font-size:23px;letter-spacing:-1.2px}
.brand-mark{width:37px;height:37px;display:grid;place-items:center;border-radius:12px;background:linear-gradient(140deg,#c2b2ff,#8d75f8);color:#181127;box-shadow:0 4px 18px #8b6aff30}
.brand-mark svg{width:23px;height:23px;stroke-width:2}
.top-actions,.row,.meta,.player-actions{display:flex;align-items:center}
.top-actions{gap:14px}
.local-badge{display:flex;align-items:center;gap:8px;color:#c2c4d0;font-size:13px;font-weight:550}
.live-dot{width:8px;height:8px;border-radius:50%;background:#62d9a3;box-shadow:0 0 0 4px #62d9a319}
.icon-btn{display:inline-grid;place-items:center;width:42px;height:42px;border:1px solid var(--line);background:var(--surface);border-radius:12px}
.icon-btn:hover,.subtle:hover{background:var(--raised);border-color:#494b5d}
.wrap{width:min(1440px,100%);margin:0 auto;padding:clamp(26px,4vw,58px) clamp(20px,5vw,80px) 64px}
.intro{display:flex;align-items:flex-end;justify-content:space-between;gap:22px;margin-bottom:27px}
.eyebrow{font-size:11px;font-weight:700;letter-spacing:.16em;text-transform:uppercase;color:var(--accent)}
h1,h2,p{margin:0}
h1{font-size:clamp(32px,4.2vw,58px);line-height:1.08;letter-spacing:-.055em;font-weight:700}
.intro p,.muted{color:var(--muted)}
.intro p{margin-top:8px;font-size:15px}
.search{display:flex;align-items:center;gap:11px;border:1px solid var(--line);background:var(--surface);border-radius:14px;min-height:48px;padding:0 15px;width:min(340px,100%);color:var(--muted)}
.search:focus-within{border-color:var(--accent)}
.search input{color:var(--text);background:none;border:0;outline:none;min-width:0;width:100%;font-size:15px}
.search input:focus-visible{outline:none}
.search .icon{width:19px;height:19px}
.feature{position:relative;isolation:isolate;overflow:hidden;min-height:clamp(250px,30vw,400px);border:1px solid var(--line);border-radius:var(--radius);background:linear-gradient(120deg,#29223f,#222c42 65%,#41314e);display:flex;align-items:flex-end}
.feature-image{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:center 43%;z-index:-2}
.feature:after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,rgba(15,15,24,.96) 0%,rgba(15,15,24,.83) 28%,rgba(15,15,24,.36) 58%,rgba(15,15,24,.05) 100%),linear-gradient(0deg,#10111666,transparent 60%);z-index:-1}
.feature-content{padding:clamp(22px,3.5vw,50px);max-width:650px}
.feature h2{font-size:clamp(29px,4.4vw,62px);line-height:1.07;letter-spacing:-.055em;margin:9px 0 11px}
.meta{gap:10px;color:#c4c3d1;font-size:13px;font-weight:550;flex-wrap:wrap}
.meta span+span:before{content:"·";margin-right:10px;color:#9997aa}
.primary,.subtle{display:inline-flex;align-items:center;justify-content:center;gap:9px;border-radius:12px;font-weight:650;min-height:46px;padding:0 18px}
.primary{border:0;background:var(--accent);color:#171123}
.primary:hover{background:#c9bdff}
.subtle{border:1px solid var(--line);background:var(--surface)}
.feature .primary{margin-top:20px}
.section-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:34px 0 17px}
.section-head h2{font-size:23px;letter-spacing:-.045em}
.count{color:var(--muted);font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(255px,100%),1fr));gap:22px}
.movie-card{display:block;text-align:left;background:transparent;border:0;padding:0;min-width:0;border-radius:15px}
.thumb{position:relative;overflow:hidden;aspect-ratio:16/9;border-radius:15px;border:1px solid var(--line);background:linear-gradient(135deg,#39304c,#222b42 60%,#4d3852)}
.thumb img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .25s}
.movie-card:hover .thumb img{transform:scale(1.04)}
.thumb:after{content:"";position:absolute;inset:0;background:linear-gradient(0deg,#10111680,transparent 42%);pointer-events:none}
.card-placeholder{position:absolute;inset:0;display:grid;place-items:center;color:#c5b6ff70}
.card-placeholder .icon{width:44px;height:44px}
.thumb img[hidden]{display:none}
.card-play{position:absolute;inset:0;display:grid;place-items:center;z-index:1;opacity:0;transition:opacity .15s}
.card-play span,.big-play{display:grid;place-items:center;border-radius:50%;background:#171723bd;border:1px solid #ffffff50;color:white}
.card-play span{width:46px;height:46px}
.movie-card:hover .card-play,.movie-card:focus-visible .card-play{opacity:1}
.format{position:absolute;z-index:1;bottom:9px;right:9px;border:1px solid #ffffff30;background:#181824ba;padding:3px 7px;border-radius:6px;font-size:10px;font-weight:750;letter-spacing:.05em}
.card-progress{position:absolute;z-index:2;bottom:0;left:0;height:3px;background:var(--accent)}
.card-title{font-size:16px;font-weight:650;letter-spacing:-.025em;margin:11px 0 4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card-meta{font-size:13px;color:var(--muted)}
.empty{padding:44px 20px;text-align:center;border:1px dashed var(--line);border-radius:var(--radius);color:var(--muted);line-height:1.6}
.empty h2{color:var(--text);font-size:20px;margin-bottom:5px}
.back{display:inline-flex;align-items:center;gap:8px;background:none;border:0;padding:0;color:var(--muted);font-weight:600;font-size:14px;margin-bottom:22px}
.back:hover{color:var(--text)}
.watch-heading{margin-bottom:22px}
.watch-heading h1{font-size:clamp(28px,3.5vw,46px);margin-bottom:7px}
.player{position:relative;isolation:isolate;background:#050507;border:1px solid var(--line);border-radius:var(--radius);overflow:hidden;aspect-ratio:16/9;width:100%}
.player{-webkit-tap-highlight-color:transparent}
.player video{width:100%;height:100%;display:block;object-fit:contain}
.player:fullscreen,.player:-webkit-full-screen{width:100%;height:100%;max-width:none;aspect-ratio:auto;border:0;border-radius:0}
.player:fullscreen video,.player:-webkit-full-screen video{height:100%;width:100%}
.tap-layer{position:absolute;inset:0;z-index:1;touch-action:manipulation;cursor:pointer;-webkit-user-select:none;user-select:none}
.player-shade{position:absolute;inset:0;z-index:2;pointer-events:none;background:linear-gradient(0deg,#000a,transparent 30%,transparent 78%,#0005);opacity:1;transition:opacity .2s}
.player-tools{position:absolute;bottom:0;left:0;right:0;z-index:4;padding:12px clamp(12px,2.2vw,30px) max(14px,env(safe-area-inset-bottom));transition:opacity .2s}
.player.is-hidden .player-tools,.player.is-hidden .player-shade{opacity:0;pointer-events:none}
.seek{appearance:none;-webkit-appearance:none;display:block;width:100%;height:6px;border-radius:9px;margin:4px 0 10px;background:linear-gradient(to right,var(--accent) var(--progress,0%),#ffffff42 var(--progress,0%));cursor:pointer;touch-action:pan-y}
.seek::-webkit-slider-thumb{appearance:none;width:14px;height:14px;border:0;border-radius:50%;background:var(--accent)}
.seek::-moz-range-thumb{width:14px;height:14px;border:0;border-radius:50%;background:var(--accent)}
.player-actions{gap:8px}
.control{width:42px;height:42px;border:0;background:transparent;color:white;border-radius:10px;display:grid;place-items:center;padding:0}
.control:hover{background:#ffffff25}
.time-label{font-size:13px;font-variant-numeric:tabular-nums;color:#e6e4ec;white-space:nowrap}
.spacer{flex:1}
.volume{width:84px;height:5px;accent-color:var(--accent);cursor:pointer}
.big-play{position:absolute;z-index:3;left:50%;top:50%;transform:translate(-50%,-50%);width:clamp(58px,8vw,82px);height:clamp(58px,8vw,82px);backdrop-filter:blur(10px);cursor:pointer}
.big-play .icon{width:32px;height:32px;fill:currentColor;stroke:none;margin-left:4px}
.skip-indicator{position:absolute;z-index:3;top:50%;transform:translateY(-50%);display:grid;place-items:center;gap:4px;width:110px;height:110px;border-radius:50%;background:#171723b8;border:1px solid #ffffff38;pointer-events:none;font-weight:700;color:#fff;opacity:0}
.skip-indicator.left{left:9%}.skip-indicator.right{right:9%}
.skip-indicator.animate{animation:skip .65s ease-out}
.skip-indicator .icon{width:29px;height:29px}
@keyframes skip{0%{opacity:0;scale:.75}20%{opacity:1;scale:1}80%{opacity:1}100%{opacity:0;scale:1.08}}
.player-settings{position:absolute;z-index:6;bottom:72px;right:16px;width:min(290px,calc(100% - 32px));max-height:calc(100% - 90px);overflow:auto;background:#20212b;border:1px solid #474859;border-radius:15px;padding:16px;box-shadow:0 12px 45px #0008}
.panel-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:9px}
.panel-head strong{font-size:16px}
.setting{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:11px 0;font-size:14px;color:#d9d8e4}
select{border:1px solid #414353;background:#171821;color:var(--text);padding:8px;border-radius:9px;max-width:150px}
.player-settings .subtle{width:100%;margin-top:9px;min-height:39px;font-size:13px}
.message{position:absolute;inset:0;z-index:5;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:11px;padding:20px;text-align:center;background:#101116e8;color:var(--text)}
.message p{color:var(--muted);font-size:14px;max-width:450px}
.message progress{width:min(270px,80%);height:9px;accent-color:var(--accent)}
.spinner{width:25px;height:25px;border:2px solid #ffffff30;border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.watch-info{margin-top:16px;color:var(--muted);font-size:13px;line-height:1.55}
dialog{width:min(410px,calc(100% - 32px));border:1px solid var(--line);border-radius:20px;background:var(--surface);color:var(--text);padding:22px;box-shadow:0 18px 70px #0008}
dialog::backdrop{background:#080810a6;backdrop-filter:blur(4px)}
dialog h2{font-size:22px;letter-spacing:-.04em}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:12;background:#252632;border:1px solid var(--line);padding:10px 16px;border-radius:11px;font-size:14px;box-shadow:0 6px 24px #0006;max-width:90%;text-align:center}
.library-modes{display:flex;gap:5px;width:max-content;padding:4px;border:1px solid var(--line);border-radius:13px;background:var(--surface);margin-bottom:22px}
.library-mode{border:0;background:none;color:var(--muted);border-radius:9px;padding:9px 17px;font-size:14px;font-weight:650}
.library-mode[aria-pressed=true]{background:var(--raised);color:var(--text);box-shadow:inset 0 0 0 1px #4a4265}
.photo-viewer{width:min(1100px,calc(100vw - 24px));max-width:none;max-height:calc(100dvh - 24px);padding:16px}
.photo-viewer .panel-head{gap:12px}
.photo-viewer h2{font-size:18px;overflow-wrap:anywhere}
.photo-stage{height:min(70vh,740px);display:grid;place-items:center;background:#090a10;border-radius:12px;overflow:hidden;touch-action:pan-y;-webkit-tap-highlight-color:transparent}
.photo-stage img{width:100%;height:100%;object-fit:contain;min-height:0;grid-area:1/1}
.photo-stage p{grid-area:1/1;color:var(--muted)}
.photo-nav{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:12px}
.photo-nav button:disabled{cursor:default}
@media(max-width:720px){.topbar{height:62px}.brand{font-size:20px}.brand-mark{width:34px;height:34px}.local-badge{font-size:0;gap:0}.intro{align-items:stretch;flex-direction:column;gap:16px}.search{width:100%}.wrap{padding-top:26px}.feature{min-height:240px}.feature:after{background:linear-gradient(90deg,#101116e8,#10111666 75%,#10111633)}.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.card-title{font-size:14px}.section-head{margin-top:25px}.volume{width:60px}.control{width:37px;height:37px}.player{border-radius:12px}.player-tools{padding:8px 10px 10px}.time-label{font-size:11px}.player-actions{gap:3px}}
@media(max-width:390px){.volume{display:none}.grid{grid-template-columns:1fr}.feature-content{padding:18px}.player-actions .control{width:32px}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation-duration:.01ms!important;transition-duration:.01ms!important}}
</style>
</head>
<body>
<header class="topbar">
  <button class="brand" id="home" aria-label="Screenroom library">
    <span class="brand-mark"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M7 4v16M17 4v16M3 9h4m-4 6h4m10-6h4m-4 6h4"/></svg></span>
    <span>Screenroom</span>
  </button>
  <div class="top-actions">
    <span class="local-badge" id="connection"><span class="live-dot"></span><span>Local server</span></span>
    <button class="icon-btn" id="global-settings" aria-label="Playback preferences" title="Playback preferences"></button>
  </div>
</header>
<main class="wrap" id="library-view">
  <nav class="library-modes" aria-label="Library type">
    <button class="library-mode" id="movies-tab" aria-pressed="true">Movies</button>
    <button class="library-mode" id="photos-tab" aria-pressed="false">Photos</button>
  </nav>
  <div class="intro">
    <div><div class="eyebrow">Your collection</div><h1 id="library-title">Movie library</h1><p id="library-description">Browse movies stored on this computer.</p></div>
    <label class="search"><span id="search-icon"></span><input id="search" type="search" placeholder="Search movies" aria-label="Search movies" autocomplete="off"></label>
  </div>
  <section class="feature" id="feature" hidden>
    <img class="feature-image" id="feature-image" alt="">
    <div class="feature-content">
      <div class="eyebrow">From your library</div><h2 id="feature-title"></h2>
      <div class="meta" id="feature-meta"></div>
      <button class="primary" id="feature-play"></button>
    </div>
  </section>
  <div class="section-head"><h2 id="section-title">All movies</h2><span class="count" id="count"></span></div>
  <div class="grid" id="grid"></div>
  <div class="empty" id="library-empty" hidden></div>
</main>
<main class="wrap" id="watch-view" hidden>
  <button class="back" id="back"></button>
  <div class="watch-heading"><h1 id="watch-title"></h1><div class="meta" id="watch-meta"></div></div>
  <div class="player" id="player">
    <video id="video" playsinline preload="metadata"></video>
    <div class="tap-layer" id="tap-layer" aria-label="Tap to show controls, double-tap to skip"></div>
    <div class="player-shade"></div>
    <button class="big-play" id="big-play" aria-label="Play video"></button>
    <div class="skip-indicator left" id="skip-left"></div>
    <div class="skip-indicator right" id="skip-right"></div>
    <div class="player-tools" id="player-tools">
      <input class="seek" id="seek" type="range" min="0" max="100" step=".1" value="0" aria-label="Seek position">
      <div class="player-actions">
        <button class="control" id="play" aria-label="Play"></button>
        <button class="control" id="mute" aria-label="Mute"></button>
        <input class="volume" id="volume" type="range" min="0" max="1" step=".01" value="1" aria-label="Volume">
        <span class="time-label" id="time-label">0:00 / 0:00</span>
        <span class="spacer"></span>
        <button class="control" id="settings" aria-label="Player settings"></button>
        <button class="control" id="fullscreen" aria-label="Enter fullscreen"></button>
      </div>
    </div>
    <div class="player-settings" id="player-settings" hidden>
      <div class="panel-head"><strong>Playback settings</strong><button class="control" id="close-settings" aria-label="Close settings"></button></div>
      <label class="setting">Speed <select id="speed"></select></label>
      <label class="setting">Skip duration <select id="skip"></select></label>
      <label class="setting">Volume <input id="settings-volume" type="range" min="0" max="1" step=".01"></label>
      <label class="setting" id="audio-row" hidden>Audio <select id="audio"></select></label>
      <label class="setting" id="sub-row" hidden>Subtitles <select id="subtitles"></select></label>
      <button class="subtle" id="compatibility" hidden>Prepare compatible playback</button>
    </div>
    <div class="message" id="player-message" hidden></div>
  </div>
  <p class="watch-info">Tap once for controls. Double-tap the left or right side to skip. Use the settings button to change the skip duration.</p>
</main>
<dialog class="photo-viewer" id="photo-viewer" aria-labelledby="photo-title">
  <div class="panel-head">
    <h2 id="photo-title"></h2>
    <button class="icon-btn" id="close-photo" aria-label="Close photo"></button>
  </div>
  <div class="photo-stage" id="photo-stage">
    <img id="photo-image" alt="" draggable="false">
    <p id="photo-error" hidden>Unable to decode this photo. Its format or camera model may be unsupported.</p>
  </div>
  <div class="photo-nav">
    <button class="subtle" id="previous-photo">Previous</button>
    <span class="count" id="photo-position" aria-live="polite"></span>
    <button class="subtle" id="next-photo">Next</button>
  </div>
</dialog>
<dialog id="preferences">
  <div class="panel-head"><h2>Playback preferences</h2><button class="icon-btn" id="close-preferences" aria-label="Close preferences"></button></div>
  <label class="setting">Skip duration <select id="pref-skip"></select></label>
  <label class="setting">Default speed <select id="pref-speed"></select></label>
  <label class="setting">Volume <input id="pref-volume" type="range" min="0" max="1" step=".01"></label>
  <p class="muted" style="font-size:13px;margin-top:15px">Preferences and playback positions are saved in this browser.</p>
</dialog>
<div class="toast" id="toast" role="status" hidden></div>
<script>
'use strict';
const $ = id => document.getElementById(id);
const icons = {
  search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4.5 4.5"/>',
  play:'<path d="m8 5 12 7-12 7z" fill="currentColor" stroke="none"/>',
  pause:'<path d="M8 5v14m8-14v14" stroke-width="3"/>',
  settings:'<path d="M4 7h9m4 0h3M4 17h3m4 0h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
  volume:'<path d="M4 9h4l5-4v14l-5-4H4zM16 9a4 4 0 0 1 0 6m2-9a8 8 0 0 1 0 12"/>',
  mute:'<path d="M4 9h4l5-4v14l-5-4H4zM17 9l5 6m0-6-5 6"/>',
  full:'<path d="M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5"/>',
  exit:'<path d="M4 9h5V4m11 5h-5V4M4 15h5v5m11-5h-5v5"/>',
  back:'<path d="m12 5-7 7 7 7m-7-7h15"/>',
  close:'<path d="m6 6 12 12M18 6 6 18"/>',
  left:'<path d="m12 6-6 6 6 6m6-12-6 6 6 6"/>',
  right:'<path d="m6 6 6 6-6 6m6-12 6 6-6 6"/>',
  film:'<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M7 4v16m10-16v16M3 9h4m-4 6h4m10-6h4m-4 6h4"/>',
  photo:'<rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="9" cy="9" r="2"/><path d="m4 17 5-5 3 3 4-5 5 7"/>'
};
function icon(name){return '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">'+icons[name]+'</svg>'}
function setIcon(id,name){$(id).innerHTML=icon(name)}
setIcon('search-icon','search');setIcon('global-settings','settings');setIcon('back','back');
if ($('back')) $('back').append(document.createTextNode('Library'));
setIcon('play','play');setIcon('big-play','play');setIcon('mute','volume');
setIcon('settings','settings');setIcon('fullscreen','full');setIcon('close-settings','close');setIcon('close-preferences','close');
const video=$('video'), player=$('player');
let movies=[], photos=[], libraryMode='movies', visiblePhotos=[], viewerPhotos=[], photoIndex=0;
let ffmpeg=false, active=null, info=null, token=0, pendingSeek=0, hideTimer, tapTimer, lastTap=0, lastSide='', toastTimer, lastSave=0, dragging=false, usingPrepared=false;
const defaults={skip:10,speed:1,volume:1};
function readStore(key,fallback){try{const v=localStorage.getItem(key);return v===null?fallback:JSON.parse(v)}catch{return fallback}}
function writeStore(key,value){try{localStorage.setItem(key,JSON.stringify(value))}catch{}}
function removeStore(key){try{localStorage.removeItem(key)}catch{}}
let prefs=Object.assign({},defaults,readStore('screenroom.prefs',{}));
if(![5,10,15,30].includes(Number(prefs.skip)))prefs.skip=10;
if(![.5,.75,1,1.25,1.5,2].includes(Number(prefs.speed)))prefs.speed=1;
prefs.volume=Math.max(0,Math.min(1,Number(prefs.volume)||0));
const skipOptions=[5,10,15,30], speedOptions=[.5,.75,1,1.25,1.5,2];
function options(el,values,selected,label){el.replaceChildren();for(const value of values){const o=document.createElement('option');o.value=String(value);o.textContent=label?label(value):String(value);el.append(o)}el.value=String(selected)}
function syncPrefs(){
  for(const id of ['skip','pref-skip'])options($(id),skipOptions,prefs.skip,v=>v+' seconds');
  for(const id of ['speed','pref-speed'])options($(id),speedOptions,prefs.speed,v=>v+'×');
  for(const id of ['pref-volume','volume','settings-volume'])$(id).value=prefs.volume;
  video.playbackRate=prefs.speed;video.volume=prefs.volume;
  updateVolumeIcon();
}
function savePrefs(){writeStore('screenroom.prefs',prefs);syncPrefs()}
for(const id of ['skip','pref-skip'])$(id).addEventListener('change',e=>{prefs.skip=Number(e.target.value);savePrefs()});
for(const id of ['speed','pref-speed'])$(id).addEventListener('change',e=>{prefs.speed=Number(e.target.value);savePrefs()});
for(const id of ['volume','pref-volume','settings-volume'])$(id).addEventListener('input',e=>{prefs.volume=Number(e.target.value);video.muted=false;savePrefs()});
function updateVolumeIcon(){setIcon('mute',video.muted||video.volume===0?'mute':'volume');$('mute').setAttribute('aria-label',video.muted||video.volume===0?'Unmute':'Mute')}
function toggleMute(){if(video.volume===0){prefs.volume=1;video.volume=1;video.muted=false;savePrefs()}else video.muted=!video.muted;updateVolumeIcon()}
$('mute').onclick=toggleMute;
function toast(text){$('toast').textContent=text;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,2600)}
async function api(url,options){const r=await fetch(url,options);let data;try{data=await r.json()}catch{throw Error('Server response was unavailable.')}if(!r.ok)throw Error(data.error||'Request failed.');return data}
function timeText(seconds){if(!Number.isFinite(seconds)||seconds<0)return '0:00';const n=Math.floor(seconds),h=Math.floor(n/3600),m=Math.floor(n%3600/60),s=String(n%60).padStart(2,'0');return (h?h+':'+String(m).padStart(2,'0'):m)+':'+s}
function sizeText(n){return n>=1e9?(n/1e9).toFixed(1)+' GB':Math.max(1,Math.round(n/1e6))+' MB'}
function progressFor(id){return readStore('screenroom.position.'+id,null)}
function resumeTime(id){const p=progressFor(id);return p&&Number(p.time)>5?Number(p.time):0}
function saveProgress(){
  if(!active||!Number.isFinite(video.duration)||!Number.isFinite(video.currentTime)||video.readyState<1)return;
  if(video.duration-video.currentTime<10||video.ended)removeStore('screenroom.position.'+active);
  else if(video.currentTime>1)writeStore('screenroom.position.'+active,{time:video.currentTime,duration:video.duration});
}
function metaParts(m){return [m.year,m.format,sizeText(m.size)].filter(Boolean)}
function fillMeta(el,parts){el.replaceChildren();for(const part of parts){const s=document.createElement('span');s.textContent=part;el.append(s)}}
function posterImage(img,id){img.hidden=false;img.src='/poster/'+id+'?v=2';img.onerror=()=>{img.hidden=true}}
function open(id){if(location.hash==='#watch/'+id)route();else location.hash='watch/'+id}
function setLibraryMode(mode){
  if(libraryMode===mode)return;
  libraryMode=mode;$('search').value='';
  const isPhoto=mode==='photos';
  $('movies-tab').setAttribute('aria-pressed',String(!isPhoto));
  $('photos-tab').setAttribute('aria-pressed',String(isPhoto));
  $('library-title').textContent=isPhoto?'Photo gallery':'Movie library';
  $('library-description').textContent=isPhoto?'Browse photos stored on this computer.':'Browse movies stored on this computer.';
  $('search').placeholder=isPhoto?'Search photos':'Search movies';
  $('search').setAttribute('aria-label',isPhoto?'Search photos':'Search movies');
  renderLibrary();
}
$('movies-tab').onclick=()=>setLibraryMode('movies');
$('photos-tab').onclick=()=>setLibraryMode('photos');
function renderPhotos(q){
  visiblePhotos=photos.filter(p=>(p.title+' '+p.format).toLowerCase().includes(q));
  $('feature').hidden=true;
  $('section-title').textContent=q?'Search results':'All photos';
  $('count').textContent=visiblePhotos.length+' '+(visiblePhotos.length===1?'photo':'photos');
  $('grid').replaceChildren();
  for(const p of visiblePhotos){
    const card=document.createElement('button');card.className='movie-card photo-card';
    card.setAttribute('aria-label','Open photo '+p.title);card.onclick=()=>openPhoto(p.id);
    const thumb=document.createElement('div');thumb.className='thumb';
    const placeholder=document.createElement('div');placeholder.className='card-placeholder';placeholder.innerHTML=icon('photo');thumb.append(placeholder);
    const img=document.createElement('img');img.alt='';img.loading='lazy';img.src='/photo/thumb/'+p.id;img.onerror=()=>{img.hidden=true};thumb.append(img);
    const title=document.createElement('div');title.className='card-title';title.textContent=p.title;
    const sub=document.createElement('div');sub.className='card-meta';sub.textContent=p.format+' · '+sizeText(p.size);
    card.append(thumb,title,sub);$('grid').append(card);
  }
  $('library-empty').hidden=visiblePhotos.length>0;
  if(!visiblePhotos.length){
    $('library-empty').replaceChildren();const h=document.createElement('h2');h.textContent=q?'No matching photos':'No photos found';
    const p=document.createElement('p');p.textContent=q?'Try another search.':'Add photos such as JPG, HEIC, TIFF, JPEG XL or camera RAW to the library folder.';
    $('library-empty').append(h,p);
  }
}
function openPhoto(id){
  viewerPhotos=visiblePhotos.slice();photoIndex=viewerPhotos.findIndex(p=>p.id===id);
  if(photoIndex<0)return;
  showPhoto();$('photo-viewer').showModal();
}
function showPhoto(){
  const p=viewerPhotos[photoIndex];if(!p)return;
  $('photo-title').textContent=p.title;$('photo-image').alt=p.title;
  $('photo-image').hidden=false;$('photo-error').hidden=true;$('photo-image').src='/photo/'+p.id;
  $('photo-position').textContent=(photoIndex+1)+' / '+viewerPhotos.length;
  $('previous-photo').disabled=photoIndex===0;$('next-photo').disabled=photoIndex===viewerPhotos.length-1;
}
function stepPhoto(delta){
  const next=photoIndex+delta;if(next<0||next>=viewerPhotos.length)return;
  photoIndex=next;showPhoto();
}
$('photo-image').onerror=()=>{if($('photo-viewer').open){$('photo-image').hidden=true;$('photo-error').hidden=false}};
$('previous-photo').onclick=()=>stepPhoto(-1);
$('next-photo').onclick=()=>stepPhoto(1);
$('close-photo').onclick=()=>$('photo-viewer').close();
$('photo-viewer').addEventListener('close',()=>{$('photo-image').removeAttribute('src');viewerPhotos=[]});
$('photo-viewer').addEventListener('keydown',e=>{
  if(e.key==='ArrowLeft'||e.key==='ArrowRight'){e.preventDefault();stepPhoto(e.key==='ArrowLeft'?-1:1)}
});
let photoTouch=null;
$('photo-stage').addEventListener('touchstart',e=>{photoTouch=e.touches.length===1?e.touches[0].clientX:null},{passive:true});
$('photo-stage').addEventListener('touchend',e=>{
  if(photoTouch!==null){const dx=e.changedTouches[0].clientX-photoTouch;if(Math.abs(dx)>45)stepPhoto(dx<0?1:-1)}
  photoTouch=null;
},{passive:true});
function renderLibrary(){
  const q=$('search').value.trim().toLowerCase();
  if(libraryMode==='photos'){renderPhotos(q);return}
  const filtered=movies.filter(m=>(m.title+' '+m.year+' '+m.format).toLowerCase().includes(q));
  $('feature').hidden=!!q||!movies.length;
  if(!q&&movies.length){
    const m=movies[0];$('feature-title').textContent=m.title;fillMeta($('feature-meta'),metaParts(m));
    if(ffmpeg)posterImage($('feature-image'),m.id);else $('feature-image').hidden=true;
    $('feature-play').innerHTML=icon('play')+'<span>'+(resumeTime(m.id)?'Resume movie':'Play movie')+'</span>';
    $('feature-play').onclick=()=>open(m.id);
  }
  $('section-title').textContent=q?'Search results':'All movies';
  $('count').textContent=filtered.length+' '+(filtered.length===1?'movie':'movies');
  $('grid').replaceChildren();
  for(const m of filtered){
    const card=document.createElement('button');card.className='movie-card';card.onclick=()=>open(m.id);
    const thumb=document.createElement('div');thumb.className='thumb';
    const placeholder=document.createElement('div');placeholder.className='card-placeholder';placeholder.innerHTML=icon('film');thumb.append(placeholder);
    if(ffmpeg){const image=document.createElement('img');image.alt='';image.loading='lazy';posterImage(image,m.id);thumb.append(image)}
    const badge=document.createElement('span');badge.className='format';badge.textContent=m.format;thumb.append(badge);
    const play=document.createElement('div');play.className='card-play';play.innerHTML='<span>'+icon('play')+'</span>';thumb.append(play);
    const p=progressFor(m.id);if(p&&p.duration>0){const bar=document.createElement('span');bar.className='card-progress';bar.style.width=Math.min(100,100*p.time/p.duration)+'%';thumb.append(bar)}
    const title=document.createElement('div');title.className='card-title';title.textContent=m.title;
    const sub=document.createElement('div');sub.className='card-meta';sub.textContent=[m.year,sizeText(m.size)].filter(Boolean).join(' · ');
    card.append(thumb,title,sub);$('grid').append(card);
  }
  $('library-empty').hidden=filtered.length>0;
  if(!filtered.length){$('library-empty').replaceChildren();const h=document.createElement('h2');h.textContent=q?'No matching movies':'No movies found';const p=document.createElement('p');p.textContent=q?'Try another search.':'Add MP4, MKV, or WebM files to the movie folder. The library refreshes automatically.';$('library-empty').append(h,p)}
}
async function loadLibrary(){
  try{const data=await api('/api/library');movies=data.movies;photos=data.photos||[];ffmpeg=data.ffmpeg;if(!$('photo-viewer').open)renderLibrary();$('connection').lastElementChild.textContent='Local server';$('connection').querySelector('.live-dot').style.background=''}
  catch{ $('library-empty').hidden=false;$('library-empty').textContent='Could not connect to the server. Retrying shortly.';$('connection').lastElementChild.textContent='Disconnected';$('connection').querySelector('.live-dot').style.background='#f17878'}
}
$('search').addEventListener('input',renderLibrary);
function showControls(){
  player.classList.remove('is-hidden');clearTimeout(hideTimer);
  if(!video.paused&&!$('player-settings').hidden)return;
  if(!video.paused)hideTimer=setTimeout(()=>{if($('player-settings').hidden)player.classList.add('is-hidden')},3000);
}
function toggleControls(){
  if(!$('player-settings').hidden){$('player-settings').hidden=true;showControls();return}
  if(player.classList.contains('is-hidden'))showControls();
  else if(!video.paused){clearTimeout(hideTimer);player.classList.add('is-hidden')}
  else showControls();
}
function updatePlaybackUI(){
  const paused=video.paused;setIcon('play',paused?'play':'pause');$('play').setAttribute('aria-label',paused?'Play':'Pause');
  $('big-play').hidden=!paused||!video.getAttribute('src')||!$('player-message').hidden;
  if(paused)showControls();else showControls();
}
function togglePlay(){if(!video.getAttribute('src'))return;if(video.paused){const p=video.play();if(p)p.catch(()=>{showControls()})}else video.pause()}
$('play').onclick=togglePlay;$('big-play').onclick=togglePlay;
video.addEventListener('play',updatePlaybackUI);video.addEventListener('pause',()=>{saveProgress();updatePlaybackUI()});
video.addEventListener('ended',()=>{saveProgress();updatePlaybackUI()});
function updateTime(){
  const duration=Number.isFinite(video.duration)?video.duration:0;
  if(!dragging){$('seek').max=duration||100;$('seek').value=video.currentTime||0;$('seek').style.setProperty('--progress',(duration?100*video.currentTime/duration:0)+'%')}
  $('time-label').textContent=timeText(video.currentTime)+' / '+timeText(duration);
  if(Date.now()-lastSave>3000){saveProgress();lastSave=Date.now()}
}
video.addEventListener('timeupdate',updateTime);
$('seek').addEventListener('input',()=>{dragging=true;const v=Number($('seek').value),d=Number($('seek').max);$('seek').style.setProperty('--progress',(100*v/d)+'%');$('time-label').textContent=timeText(v)+' / '+timeText(d)});
$('seek').addEventListener('change',()=>{if(Number.isFinite(video.duration))video.currentTime=Number($('seek').value);dragging=false;updateTime();showControls()});
function skipBy(direction){
  if(!Number.isFinite(video.duration))return;
  video.currentTime=Math.max(0,Math.min(video.duration,video.currentTime+direction*prefs.skip));
  const el=$(direction<0?'skip-left':'skip-right');el.innerHTML=icon(direction<0?'left':'right')+'<span>'+prefs.skip+'s</span>';
  el.classList.remove('animate');void el.offsetWidth;el.classList.add('animate');showControls();
}
$('tap-layer').addEventListener('click',e=>{
  const rect=player.getBoundingClientRect(),side=e.clientX-rect.left<rect.width/2?'left':'right',now=performance.now();
  if(tapTimer&&now-lastTap<320&&side===lastSide){clearTimeout(tapTimer);tapTimer=null;skipBy(side==='left'?-1:1);lastTap=0;return}
  if(tapTimer)clearTimeout(tapTimer);
  lastTap=now;lastSide=side;tapTimer=setTimeout(()=>{tapTimer=null;toggleControls()},320);
});
player.addEventListener('pointermove',e=>{if(e.pointerType==='mouse')showControls()});
player.addEventListener('pointerleave',e=>{if(e.pointerType==='mouse'&&!video.paused&&$('player-settings').hidden){clearTimeout(hideTimer);player.classList.add('is-hidden')}});
async function fullscreen(){
  try{
    if(document.fullscreenElement||document.webkitFullscreenElement){
      if(document.exitFullscreen)await document.exitFullscreen();else if(document.webkitExitFullscreen)document.webkitExitFullscreen();
      if(screen.orientation&&screen.orientation.unlock)screen.orientation.unlock();
    }else if(player.requestFullscreen||player.webkitRequestFullscreen){
      if(player.requestFullscreen)await player.requestFullscreen({navigationUI:'hide'});else player.webkitRequestFullscreen();
      try{if(screen.orientation&&screen.orientation.lock)await screen.orientation.lock('landscape')}catch{}
    }else if(video.webkitEnterFullscreen)video.webkitEnterFullscreen();
    else toast('Fullscreen is unavailable in this browser.');
  }catch{toast('Fullscreen is unavailable in this browser.')}
}
$('fullscreen').onclick=fullscreen;
function fullscreenChanged(){const full=!!(document.fullscreenElement||document.webkitFullscreenElement);setIcon('fullscreen',full?'exit':'full');$('fullscreen').setAttribute('aria-label',full?'Exit fullscreen':'Enter fullscreen');if(!full&&screen.orientation&&screen.orientation.unlock)try{screen.orientation.unlock()}catch{}}
document.addEventListener('fullscreenchange',fullscreenChanged);document.addEventListener('webkitfullscreenchange',fullscreenChanged);
$('settings').onclick=()=>{$('player-settings').hidden=!$('player-settings').hidden;showControls()};
$('close-settings').onclick=()=>{$('player-settings').hidden=true;showControls()};
$('global-settings').onclick=()=>{$('preferences').showModal()};
$('close-preferences').onclick=()=>$('preferences').close();
function trackLabel(t){const names={hin:'Hindi',mal:'Malayalam',eng:'English',tam:'Tamil',tel:'Telugu',kan:'Kannada',ben:'Bengali',und:'Unknown'};return (names[t.language]||t.language)+' · '+t.codec}
function configureTracks(data){
  $('audio-row').hidden=data.audio.length<2||!data.ffmpeg;
  $('audio').replaceChildren();for(const a of data.audio){const o=document.createElement('option');o.value=String(a.index);o.textContent=trackLabel(a);$('audio').append(o)}
  const preferred=data.audio.find(a=>a.default)||data.audio[0];if(preferred)$('audio').value=String(preferred.index);
  $('sub-row').hidden=!data.subtitles.length||!data.ffmpeg;
  $('subtitles').replaceChildren();const off=document.createElement('option');off.value='off';off.textContent='Off';$('subtitles').append(off);
  for(const s of data.subtitles){const o=document.createElement('option');o.value=String(s.index);o.textContent=trackLabel(s);$('subtitles').append(o)}
  $('compatibility').hidden=!data.ffmpeg;
}
$('subtitles').onchange=()=>{
  for(const t of Array.from(video.querySelectorAll('track')))t.remove();
  if($('subtitles').value!=='off'&&active){
    const track=document.createElement('track');track.kind='subtitles';track.label='Selected subtitles';track.srclang='en';
    track.src='/subtitles/'+active+'/'+$('subtitles').value+'.vtt';track.default=true;video.append(track);
    track.addEventListener('load',()=>{if(track.track)track.track.mode='showing'});
    track.addEventListener('error',()=>toast('Could not load subtitles.'));
  }
};
function message(title,body,progress,actions){
  const box=$('player-message');box.replaceChildren();box.hidden=false;
  if(progress!==null){const spin=document.createElement('div');spin.className='spinner';box.append(spin)}
  const h=document.createElement('strong');h.textContent=title;box.append(h);
  const p=document.createElement('p');p.textContent=body;box.append(p);
  if(progress!==null){const bar=document.createElement('progress');bar.max=100;bar.value=progress;box.append(bar)}
  if(actions)for(const a of actions){const b=document.createElement('button');b.className='subtle';b.textContent=a.label;b.onclick=a.run;box.append(b)}
  updatePlaybackUI();
}
function setSource(url,position){
  pendingSeek=position||0;$('player-message').hidden=true;video.src=url;video.load();updatePlaybackUI();
}
video.addEventListener('loadedmetadata',()=>{
  video.playbackRate=prefs.speed;video.volume=prefs.volume;
  if(pendingSeek>0&&Number.isFinite(video.duration)&&pendingSeek<video.duration-2){video.currentTime=pendingSeek;toast('Resumed at '+timeText(pendingSeek))}
  pendingSeek=0;updateTime();togglePlay();
});
video.addEventListener('error',()=>{
  if(!active||!video.getAttribute('src'))return;
  const acts=info&&info.ffmpeg&&!usingPrepared?[{label:'Prepare compatible playback',run:()=>prepare('compatible')}]:[];
  acts.push({label:'Back to library',run:goHome});
  message('This video could not be played','The browser may not support this codec.',null,acts);
});
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function prepare(mode){
  if(!active||!info)return;const current=++token,id=active;
  const position=video.currentTime||resumeTime(id);saveProgress();video.pause();$('player-settings').hidden=true;
  message('Preparing playback','A local copy is being prepared. Your original movie stays unchanged.',0);
  try{
    const audio=$('audio').value===''?null:Number($('audio').value);
    let job=await api('/api/movie/'+id+'/prepare',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode,audio})});
    while(current===token&&job.status!=='ready'){
      if(job.status==='error')throw Error(job.error||'Preparation failed.');
      message('Preparing playback',mode==='compatible'?'Converting video locally. This may take a while.':'Preparing a browser-compatible copy locally.',job.progress||0);
      await delay(1000);if(current!==token)return;job=await api('/api/jobs/'+job.key);
    }
    if(current!==token)return;usingPrepared=true;setSource(job.url,position);
  }catch(e){if(current!==token)return;message('Preparation failed',e.message,null,[{label:'Try compatibility mode',run:()=>prepare('compatible')},{label:'Back to library',run:goHome}])}
}
$('compatibility').onclick=()=>prepare('compatible');
$('audio').onchange=()=>{if(active&&info&&info.ffmpeg)prepare('auto')};
async function openMovie(id){
  if(active===id)return;
  saveProgress();video.pause();video.removeAttribute('src');video.load();
  active=id;info=null;usingPrepared=false;const current=++token;
  $('library-view').hidden=true;$('watch-view').hidden=false;$('player-settings').hidden=true;
  const m=movies.find(x=>x.id===id);$('watch-title').textContent=m?m.title:'Movie';fillMeta($('watch-meta'),m?metaParts(m):[]);
  message('Loading movie','Reading movie information.',0);showControls();
  try{
    const data=await api('/api/movie/'+id+'/info');if(current!==token)return;
    info=data;$('watch-title').textContent=data.title;fillMeta($('watch-meta'),metaParts(data));configureTracks(data);
    if(data.format==='MKV'){
      if(data.ffmpeg){await prepare('auto');return}
      message('FFmpeg is required','Install the server dependencies to prepare MKV playback.',null,[{label:'Back to library',run:goHome}]);return;
    }
    setSource('/media/'+id,resumeTime(id));
  }catch(e){if(current!==token)return;message('Could not open movie',e.message,null,[{label:'Back to library',run:goHome}])}
}
function goHome(){if(location.hash)location.hash='';else route()}
function route(){
  const match=location.hash.match(/^#watch\/([a-f0-9]{24})$/);
  if(match){openMovie(match[1]);return}
  ++token;saveProgress();video.pause();video.removeAttribute('src');video.load();active=null;info=null;
  $('watch-view').hidden=true;$('library-view').hidden=false;$('player-settings').hidden=true;
  $('player-message').hidden=true;renderLibrary();loadLibrary();
}
$('home').onclick=goHome;$('back').onclick=goHome;
window.addEventListener('hashchange',route);
window.addEventListener('pagehide',saveProgress);
document.addEventListener('visibilitychange',()=>{if(document.hidden)saveProgress()});
document.addEventListener('keydown',e=>{
  if(!active||$('preferences').open||/INPUT|SELECT|TEXTAREA|BUTTON/.test(e.target.tagName))return;
  if(e.key===' '||e.key.toLowerCase()==='k'){e.preventDefault();togglePlay();showControls()}
  else if(e.key==='ArrowLeft'||e.key==='ArrowRight'){e.preventDefault();skipBy(e.key==='ArrowLeft'?-1:1)}
  else if(e.key.toLowerCase()==='f'){e.preventDefault();fullscreen()}
  else if(e.key.toLowerCase()==='m'){e.preventDefault();toggleMute();showControls()}
  else if(e.key==='Escape'){$('player-settings').hidden=true;showControls()}
});
syncPrefs();loadLibrary().then(()=>{if(location.hash)route()});
setInterval(()=>{if(!active)loadLibrary()},30000);
</script>
</body>
</html>"""


if __name__ == "__main__":
    main()
