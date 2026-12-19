from pathlib import Path
import subprocess
import struct
import zlib


def make_movies(root: Path, ffmpeg: str, duration: int = 12) -> None:
    """Create synthetic fixtures only inside the supplied temporary directory."""
    root.mkdir(parents=True, exist_ok=True)
    common = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    def run(args):
        subprocess.run(common + args, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=120)
    mp4 = root / "Alpha Film.2024.mp4"
    run(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(mp4)])
    subtitle = root / "fixture.srt"
    subtitle.write_text("1\n00:00:01,000 --> 00:00:04,000\nSample subtitle\n", encoding="utf-8")
    run(["-i", str(mp4), "-i", str(subtitle), "-map", "0:v:0", "-map", "0:a:0",
         "-map", "0:a:0", "-map", "1:s:0", "-c", "copy",
         "-metadata:s:a:0", "language=hin", "-metadata:s:a:1", "language=mal",
         "-metadata:s:s:0", "language=eng", str(root / "Beta Film.2023.mkv")])
    run(["-i", str(mp4), "-t", "4", "-c:v", "libvpx", "-deadline", "realtime",
         "-cpu-used", "8", "-b:v", "250k", "-c:a", "libopus", str(root / "Gamma Film.webm")])
    (root / "ignored.txt").write_text("Not a movie", encoding="utf-8")


def make_photos(root: Path) -> None:
    """Write small synthetic PNGs without additional dependencies."""
    album = root / "album"
    album.mkdir(parents=True, exist_ok=True)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    for name, color in (("Amber Photo", (220, 150, 70)), ("Blue Photo", (65, 120, 220))):
        width, height = 64, 48
        pixels = b"".join(b"\0" + bytes(color) * width for _ in range(height))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
        (album / (name + ".png")).write_bytes(png)


def make_extended_photos(root: Path) -> set[str]:
    """Create small images in formats that require server-side previews."""
    from PIL import Image, TiffImagePlugin
    import pillow_heif
    import pillow_jxl

    pillow_heif.register_heif_opener()
    root.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (96, 64), (70, 130, 200))
    formats = {"phone.heic": "HEIF", "modern.jxl": "JXL", "scan.tiff": "TIFF",
               "paint.tga": "TGA", "portable.ppm": "PPM", "small.qoi": "QOI",
               "wavelet.jp2": "JPEG2000"}
    for filename, format_name in formats.items():
        image.save(root / filename, format=format_name)

    # An uncompressed Bayer DNG with the tags needed by LibRaw.
    tags = TiffImagePlugin.ImageFileDirectory_v2()
    tags[271], tags[272] = "Test", "Test Camera"
    tags[50706], tags[50707], tags[50708] = bytes([1, 4, 0, 0]), bytes([1, 1, 0, 0]), "Test Camera"
    tags[33421], tags[33422] = (2, 2), bytes([0, 1, 1, 2])
    tags[50714], tags[50717] = (0,), (4095,)
    tags[50721] = tuple(TiffImagePlugin.IFDRational(x, 1000)
                        for x in (700, -150, -100, -200, 1100, 100, 0, 150, 600))
    tags[50728] = tuple(TiffImagePlugin.IFDRational(x, 1000) for x in (500, 1000, 700))
    tags[262] = 32803
    Image.new("I;16", (128, 96), 1200).save(root / "camera.dng", format="TIFF",
                                             tiffinfo=tags, compression="raw")
    return set(formats) | {"camera.dng"}
