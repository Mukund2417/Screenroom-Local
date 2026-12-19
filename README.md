<div align="center">

<img src="docs/preview.svg" alt="Screenroom interface illustration" width="100%">

# Screenroom Local

**Your movie library, streamed over your own Wi-Fi.**

An offline-first movie streaming server with a premium dark interface, touch controls, and local Wi-Fi playback. Built with Python and Flask.

**v1.0.0** · MIT License · Python 3.13 · Windows, macOS, Linux

</div>

## What you get

- A dark, responsive library with search and automatically generated thumbnails
- MP4, MKV and WebM discovery, including subfolders
- A searchable photo gallery with thumbnails, full-size viewing, and swipe navigation
- Broad photo support, including HEIC/HEIF, JPEG XL, TIFF and camera RAW
- Smooth seeking through HTTP Range requests
- Single-tap controls and animated double-tap skipping
- Adjustable 5, 10, 15 and 30 second skips, playback speed and volume
- Fullscreen, with landscape locking where the browser supports it
- Per-browser playback resume and preferences
- Local FFmpeg preparation for MKV and incompatible codecs
- Audio track selection and embedded text subtitles when available

No accounts, external APIs or CDN assets are needed to play movies. Original files are opened read-only.

## Quick start

### Windows

1. Install Python 3.13 and Git if needed.
2. Clone this repository and open its folder.
3. Put your movies and photos in the project folder or a subfolder.
4. Double-click **start_server.bat**.
5. Open [http://127.0.0.1:6789](http://127.0.0.1:6789) on the computer. On your tablet or phone, open the computer's Wi-Fi address on port 6789.

The first startup creates a virtual environment and installs dependencies. Internet access is needed for that installation. Playback works offline afterward.

### macOS or Linux

~~~sh
python3.13 -m venv .streamer/venv
./.streamer/venv/bin/python -m pip install -r requirements.txt
./.streamer/venv/bin/python server.py
~~~

## Use an existing movie folder

Set the library directory before starting. The folder must already exist. Both movies and photos are scanned.

~~~powershell
$env:MOVIE_ROOT = 'D:\Movies'
.\start_server.bat
~~~

~~~sh
MOVIE_ROOT="/path/to/movies" ./.streamer/venv/bin/python server.py
~~~

By default, generated thumbnails, prepared videos and subtitles go in the movie folder's hidden .streamer directory. Set STREAMER_DATA to use another writable location. Prepared videos can take substantial disk space.

## Playback

Tap the video once to show or hide controls. Double-tap the left or right side to rewind or advance by the selected duration. Use player settings to change the skip duration, speed, volume, audio track or subtitles.

MP4 and WebM play directly when the browser supports their codecs. MKV playback first prepares a local MP4 copy. Compatible video can be copied, while other codecs may need time to encode. Use **Prepare compatible playback** in player settings if direct playback fails.

Stop the server with **Ctrl+C** or, on Windows, **stop_server.bat**.

## Photos

Select **Photos** in the library to browse your gallery. Open a photo for a full-size view, then use **Previous**, **Next**, the arrow keys, or a horizontal swipe. Search filters the current library.

The gallery opens JPEG, PNG/APNG, WebP, GIF, AVIF and BMP directly. It creates local browser previews for HEIC/HEIF, JPEG XL, TIFF, JPEG 2000, PSD, TGA, PCX, PNM, ICO, QOI, DDS and several other raster formats. Camera RAW files such as DNG, CR2, CR3, NEF, ARW, RAF, ORF, RW2 and SRW are decoded when supported by LibRaw. Support varies by camera and file variant.

Converted previews use the first image or page and are limited to 5120 pixels per side. Original files remain unchanged. RAW files above 40 megapixels may use half-resolution decoding. Images above 150 megapixels are rejected for conversion.

## Network safety

The default listener is 0.0.0.0:6789. Anyone who can reach it can browse your movies and photos. It uses HTTP without authentication. Use a trusted private network and do not forward the port to the internet. If a device cannot connect, check the computer's firewall and Wi-Fi client isolation settings.

## Development

Run the server tests with the virtual environment's Python.

~~~sh
python -m unittest discover -s tests -p test_server.py -v
~~~

The optional browser test requires Node.js 22 or newer and Chrome. Set CHROME_PATH to the Chrome executable if it is not at the default Windows location.

~~~sh
python tests/ui_fixture.py
~~~

Tests create synthetic videos and photos in temporary directories. Media files, caches and virtual environments are excluded from Git.

## Release

See [CHANGELOG.md](CHANGELOG.md) for the v1.0.0 release notes.

## License

Released under the [MIT License](LICENSE).
