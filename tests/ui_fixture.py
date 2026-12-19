"""Run the browser test with a temporary, synthetic movie library."""
import os
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import find_ffmpeg
from fixtures import make_movies, make_photos

with tempfile.TemporaryDirectory(prefix="screenroom-ui-") as folder:
    base = Path(folder)
    movies = base / "movies"
    make_movies(movies, find_ffmpeg(), duration=65)
    make_photos(movies)
    env = {**os.environ, "MOVIE_ROOT": str(movies), "STREAMER_DATA": str(base / "data"),
           "UI_TEST_URL": "http://127.0.0.1:16789", "PYTHONDONTWRITEBYTECODE": "1"}
    server = subprocess.Popen([sys.executable, str(ROOT / "server.py"), "--host", "127.0.0.1",
                               "--port", "16789"], env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    try:
        for _ in range(150):
            if server.poll() is not None:
                raise RuntimeError("Test server exited before starting")
            try:
                with urllib.request.urlopen(env["UI_TEST_URL"] + "/api/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(.2)
        else:
            raise RuntimeError("Test server did not start")
        with urllib.request.urlopen(env["UI_TEST_URL"] + "/api/library", timeout=5) as response:
            library = json.load(response)
        movie = next(m for m in library["movies"] if m["format"] == "MP4")
        req = urllib.request.Request(env["UI_TEST_URL"] + "/media/" + movie["id"],
                                     headers={"Range": "bytes=100-1123"})
        with urllib.request.urlopen(req, timeout=5) as response:
            assert response.status == 206
            assert len(response.read()) == 1024
            assert response.headers["Content-Range"].startswith("bytes 100-1123/")
        # Closing a streaming response early must not take down the server.
        with urllib.request.urlopen(env["UI_TEST_URL"] + "/media/" + movie["id"], timeout=5) as response:
            response.read(32)
        with urllib.request.urlopen(env["UI_TEST_URL"] + "/api/health", timeout=5) as response:
            assert response.status == 200
        print("Passed live HTTP range and disconnected-client checks.", flush=True)
        subprocess.run(["node", str(ROOT / "tests" / "test_ui.mjs")], env=env,
                       check=True, timeout=150)
    finally:
        if server.poll() is None:
            subprocess.run([sys.executable, str(ROOT / "server.py"), "--stop", "--port", "16789"],
                           env=env, timeout=20, check=False)
        try:
            server.wait(timeout=8)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
