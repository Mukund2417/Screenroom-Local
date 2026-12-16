from pathlib import Path
import subprocess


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
