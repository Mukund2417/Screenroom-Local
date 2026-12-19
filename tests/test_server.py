import hashlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import create_app, find_ffmpeg  # noqa: E402
from fixtures import make_extended_photos, make_movies, make_photos  # noqa: E402


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="screenroom-test-")
        cls.base = Path(cls.temp.name)
        cls.root = cls.base / "movies"
        cls.ffmpeg = find_ffmpeg()
        if not cls.ffmpeg:
            cls.temp.cleanup()
            raise unittest.SkipTest("FFmpeg is required for synthetic media tests")
        make_movies(cls.root, cls.ffmpeg)
        make_photos(cls.root)
        cls.original = cls.root / "Alpha Film.2024.mp4"
        cls.original_hash = hashlib.sha256(cls.original.read_bytes()).hexdigest()
        cls.app = create_app(cls.root, cls.base / "cache", cls.ffmpeg)
        cls.service = cls.app.extensions["movie_service"]
        cls.client = cls.app.test_client()
        cls.movies = {m["format"]: m for m in cls.client.get("/api/library").get_json()["movies"]}

    @classmethod
    def tearDownClass(cls):
        cls.service.close()
        if hashlib.sha256(cls.original.read_bytes()).hexdigest() != cls.original_hash:
            raise AssertionError("Original fixture was changed")
        cls.temp.cleanup()

    def test_library_and_health(self):
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(set(self.movies), {"MP4", "MKV", "WEBM"})
        self.assertEqual(self.movies["MP4"]["title"], "Alpha Film")
        self.assertEqual(self.movies["MP4"]["year"], "2024")
        self.assertNotIn(str(self.root), str(self.movies))
        self.assertIn(b"Screenroom", self.client.get("/").data)

    def test_ranges(self):
        url = "/media/" + self.movies["MP4"]["id"]
        expected = self.original.read_bytes()
        for header, chunk in [("bytes=0-1023", expected[:1024]),
                              ("bytes=-128", expected[-128:]),
                              ("bytes=1000-", expected[1000:])]:
            with self.client.get(url, headers={"Range": header}) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.data, chunk)
                self.assertEqual(response.headers["Accept-Ranges"], "bytes")
                self.assertTrue(response.headers["Content-Range"].endswith("/" + str(len(expected))))
        with self.client.head(url) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(int(response.headers["Content-Length"]), len(expected))
            etag = response.headers["ETag"]
        with self.client.get(url, headers={"Range": "bytes=0-9", "If-Range": '"wrong"'}) as response:
            self.assertEqual(response.status_code, 200)
        with self.client.get(url, headers={"Range": "bytes=0-9", "If-Range": etag}) as response:
            self.assertEqual(response.status_code, 206)
        with self.client.get(url, headers={"Range": "bytes=999999999999-"}) as response:
            self.assertEqual(response.status_code, 416)
            self.assertEqual(response.headers["Content-Range"], "bytes */" + str(len(expected)))

    def test_photo_gallery(self):
        photos = self.client.get("/api/library").get_json()["photos"]
        self.assertEqual([p["title"] for p in photos], ["Amber Photo", "Blue Photo"])
        photo = photos[0]
        original = (self.root / "album" / "Amber Photo.png").read_bytes()
        with self.client.get("/photo/" + photo["id"]) as response:
            self.assertEqual(response.mimetype, "image/png")
            self.assertEqual(response.data, original)
        with self.client.get("/photo/" + photo["id"], headers={"Range": "bytes=0-15"}) as response:
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.data, original[:16])
        with self.client.get("/photo/thumb/" + photo["id"]) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "image/jpeg")
        self.assertEqual((self.root / "album" / "Amber Photo.png").read_bytes(), original)
        self.assertEqual(self.client.get("/photo/../../ignored.txt").status_code, 404)
        self.assertEqual(self.client.get("/photo/not-an-id").status_code, 404)
        self.assertEqual(self.client.get("/photo/" + self.movies["MP4"]["id"]).status_code, 404)

    def test_extended_photo_formats(self):
        with tempfile.TemporaryDirectory(dir=self.base) as folder:
            root = Path(folder) / "photos"
            expected = make_extended_photos(root)
            (root / "broken.heic").write_bytes(b"not an image")
            originals = {name: (root / name).read_bytes() for name in expected}
            app = create_app(root, Path(folder) / "cache", "")
            try:
                client = app.test_client()
                photos = client.get("/api/library").get_json()["photos"]
                self.assertEqual(len(photos), len(expected) + 1)
                for photo in photos:
                    name = next((n for n in expected if Path(n).stem == photo["title"]), None)
                    if name is None:
                        self.assertEqual(client.get("/photo/" + photo["id"]).status_code, 422)
                        continue
                    with self.subTest(name=name):
                        for prefix in ("/photo/", "/photo/thumb/"):
                            with client.get(prefix + photo["id"]) as response:
                                self.assertEqual(response.status_code, 200)
                                self.assertEqual(response.mimetype, "image/jpeg")
                                self.assertTrue(response.data.startswith(b"\xff\xd8"))
                        self.assertEqual((root / name).read_bytes(), originals[name])
            finally:
                app.extensions["movie_service"].close()

    def test_photo_preview_preserves_transparency(self):
        from PIL import Image

        with tempfile.TemporaryDirectory(dir=self.base) as folder:
            root = Path(folder) / "photos"
            root.mkdir()
            Image.new("RGBA", (60, 40), (20, 80, 160, 70)).save(root / "alpha.tiff")
            app = create_app(root, Path(folder) / "cache", "")
            try:
                client = app.test_client()
                photo = client.get("/api/library").get_json()["photos"][0]
                with client.get("/photo/" + photo["id"]) as response:
                    self.assertEqual(response.mimetype, "image/png")
                    with Image.open(io.BytesIO(response.data)) as image:
                        self.assertEqual(image.getpixel((0, 0))[3], 70)
            finally:
                app.extensions["movie_service"].close()

    def test_restrict_paths_and_origins(self):
        self.assertEqual(self.client.get("/media/../../ignored.txt").status_code, 404)
        self.assertEqual(self.client.get("/media/not-an-id").status_code, 404)
        self.assertEqual(self.client.get("/media/prepared/../../ignored.txt").status_code, 404)
        url = "/api/movie/" + self.movies["MKV"]["id"] + "/prepare"
        self.assertEqual(self.client.post(url, json={"mode": "auto"},
                                         headers={"Origin": "https://other.example"}).status_code, 403)
        self.assertEqual(self.client.post(url, json={"mode": "auto", "audio": -1}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"mode": "bad"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"mode": "auto", "audio": 999}).status_code, 400)
        self.assertEqual(self.client.get("/subtitles/" + self.movies["MKV"]["id"] + "/999.vtt").status_code, 404)

    def test_symlink_outside_root(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"outside")
        link = self.root / "outside-link.mp4"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("Symlink creation is not permitted on this Windows account")
        try:
            self.assertEqual(len(self.service.scan(force=True)), 3)
        finally:
            link.unlink()

    def test_metadata_poster_subtitles_and_preparation(self):
        movie_id = self.movies["MKV"]["id"]
        info = self.client.get("/api/movie/" + movie_id + "/info").get_json()
        self.assertGreater(info["duration"], 10)
        self.assertEqual([a["language"] for a in info["audio"]], ["hin", "mal"])
        self.assertEqual(info["subtitles"][0]["language"], "eng")
        with self.client.get("/poster/" + movie_id) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "image/jpeg")
        with self.client.get(f"/subtitles/{movie_id}/{info['subtitles'][0]['index']}.vtt") as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"WEBVTT", response.data)
        for mode in ("auto", "compatible"):
            response = self.client.post("/api/movie/" + movie_id + "/prepare",
                                        json={"mode": mode, "audio": info["audio"][1]["index"]})
            self.assertIn(response.status_code, (200, 202))
            job = response.get_json()
            deadline = time.monotonic() + 90
            while job["status"] not in ("ready", "error") and time.monotonic() < deadline:
                time.sleep(.2)
                job = self.client.get("/api/jobs/" + job["key"]).get_json()
            self.assertEqual(job["status"], "ready", job)
            with self.client.get(job["url"], headers={"Range": "bytes=0-127"}) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(len(response.data), 128)

    def test_no_ffmpeg_fallback(self):
        app = create_app(self.root, self.base / "no-ffmpeg-cache", "")
        try:
            client = app.test_client()
            movie_id = self.movies["MKV"]["id"]
            self.assertFalse(client.get("/api/library").get_json()["ffmpeg"])
            self.assertEqual(client.post("/api/movie/" + movie_id + "/prepare",
                                         json={"mode": "auto"}).status_code, 503)
        finally:
            app.extensions["movie_service"].close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
