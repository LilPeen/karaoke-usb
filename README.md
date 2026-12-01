# karaoke-usb

A small self-hosted web app that fills a USB stick for a home karaoke machine.

1. **Search or paste** a song on the web page (YouTube search through yt-dlp).
2. It **downloads** the video (built-in yt-dlp, or an existing MeTube instance).
3. A converter makes an **HD MP4** for the built-in browser player and a **USB copy** in the format your machine plays
   (MPEG-1 `.mpg` by default), numbered `80001-Title-Artist.mpg`, plus `songlist.txt` / `songlist.csv`.
4. Got a normal song or music video rather than a karaoke version? The **lyrics maker** removes the singer (Demucs),
   finds the words and their timing (faster-whisper + LRCLIB), and burns two-line karaoke lyrics into the video,
   with each word filling in as it is sung.
5. Download the whole `KARAOKE` folder as a zip, copy it to the root of a FAT32 stick, and plug it into the machine.

Everything runs in one container on CPU. A GPU is optional and only speeds up the lyrics maker.

## The format gotcha

Many consumer karaoke machines advertise "USB playback" but their USB media player only handles **MPEG-1 video
(`.mpg`, VCD-style 352x240)**. H.264 MP4 often won't play at all, and XviD/DivX AVI can stutter. Some of these
machines also have no way to add your own songs to their built-in library: the USB stick is played through a
separate media player, usually reached with **INPUT/SOURCE → USB** on the remote rather than through the song menu.

That's why the default `USB_FORMAT=vcd` produces MPEG-1 VCD files. It looks soft on a big TV, but it plays almost
everywhere. If your machine handles more, try `dvd` (MPEG-2 720x480) or `mp4`, with **one song first** before
converting the whole library. To switch, set `USB_FORMAT`, delete the old files in `data/USB/KARAOKE/` and restart:
missing USB copies are rebuilt from the HD masters on startup.

| `USB_FORMAT` | What you get | Notes |
|---|---|---|
| `vcd` (default) | MPEG-1 352x240 NTSC `.mpg` | the safest choice |
| `vcd-pal` | MPEG-1 352x288 PAL `.mpg` | PAL regions |
| `dvd` / `dvd-pal` | MPEG-2 720x480 / 720x576 `.mpg` | sharper, needs MPEG-2 support |
| `mpeg1hq` | MPEG-1 720x480 at 4 Mbit/s `.mpg` | non-standard, test first |
| `mp4` | copy of the H.264 HD master | machines or TVs that play MP4 |
| `none` | no USB folder | web player only |

## Install

You need Docker with Compose v2.24 or newer.

```sh
git clone <this repo> karaoke-usb && cd karaoke-usb
cp .env.example .env        # optional: every setting has a default
docker compose up -d --build
```

Then open `http://<your-server>:8080`. The first lyrics job downloads the Demucs and Whisper models (about 2 GB) into
the `models` volume, so it takes longer than later ones.

Set `PUID`/`PGID` in `.env` to the user that should own `./data`, and create the folder first
(`mkdir data && chown 1000:1000 data`) so Docker doesn't create it as root.

**GPU (optional, NVIDIA):** install the NVIDIA Container Toolkit, set `DEVICE=cuda` (or `auto`) in `.env`, then run:

```sh
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
```

On CPU, a 4-minute song takes roughly 2 to 3 minutes on 6 cores (Demucs is the slow part). Converting a karaoke
version without the lyrics step takes seconds.

**MeTube instead of the built-in yt-dlp (optional):** if you already run MeTube, set `DOWNLOADER=metube` and
`METUBE_URL=http://<metube>:8081`. MeTube needs `CUSTOM_DIRS=true` and `CREATE_CUSTOM_DIRS=true`. The app adds
downloads to the folder `METUBE_FOLDER` (default `karaoke`) and fetches finished files through MeTube's `/download/`
URL, so it doesn't need access to MeTube's disk. Anything you download into that folder from MeTube's own page is
picked up too. To run a MeTube next to the app, use `docker compose --profile metube up -d` and
`METUBE_URL=http://metube:8081`.

## Usage

- **Karaoke versions / Official videos** switch: the first searches for `<query> karaoke`, the second for the real
  music video. Downloads whose name doesn't contain karaoke, instrumental, sing along and similar words go through
  the lyrics maker automatically (`AUTO_LYRICS=1`).
- **▶** plays the HD copy full screen and carries on down the list (**Play all**, **Shuffle**). This works in a TV
  browser, on a laptop over HDMI, or on a phone.
- **⬇** downloads one song's USB copy. **USB stick (zip)** downloads the whole `KARAOKE` folder.
- **🎤** makes karaoke from a song that came without lyrics. **✏️** fixes the title, artist or lyrics: a better
  title and artist let it find the real lyrics on LRCLIB, and typed lyrics redraw the video in about a minute.
- You can also **drop files** into `data/Drop/` (over SMB, scp or anything else). Name them `Artist - Title.ext`.
  Audio-only files work too and get a plain background.
- Originals are kept in `data/Drop/.done/`. Failures go to `data/Drop/.failed/` with a `.log` file.
- Song numbers are stable: downloading the same artist and title again replaces the file but keeps the number.

### Folder layout (`./data`)

```
Drop/                 incoming downloads / your own files
Drop/.done/           originals after conversion (the lyrics maker reads these)
MP4/                  HD masters, used by the web player
USB/KARAOKE/          copy this folder to the root of the stick
.lyrics/              lyrics cache per song (words, timing, music-only track)
.state.json           song numbers
```

## Security

There is **no login by default**. It's meant for a home LAN, and anyone who can reach the page can add songs (limited
by `ADD_LIMIT_DAY` / `ADD_LIMIT_HOUR_PER_IP`). If you expose it to the internet, put it behind your own reverse proxy
**with authentication** (for example basic auth, an SSO forward-auth, or a VPN).

- `ADMIN_PASSWORD` enables `/admin/` (HTTP basic auth), the same page with a **✕ remove** button. Removed songs are
  moved to `data/.removed/`, not deleted. Use HTTPS in front if you use it beyond the LAN.
- `TRUST_PROXY=1` reads the client IP from `X-Forwarded-For`. Enable it only when a proxy you control sets that header.
- `USER_HEADER` (for example `Remote-User`) shows who added a song in the log, if your login proxy sets it.

## Configuration

All settings are environment variables and are listed with comments in [`.env.example`](.env.example). The main ones:
`USB_FORMAT`, `USB_DIR_NAME`, `FIRST_NUMBER`, `DOWNLOADER`, `METUBE_URL`, `MAX_HEIGHT`, `AUTO_LYRICS`, `DEVICE`,
`WHISPER_MODEL`, `ADMIN_PASSWORD`, `SITE_TITLE`.

## Legal

Use this only for songs and videos you have the rights to use: your own recordings, licensed karaoke tracks, or
content whose licence allows downloading and private performance. Downloading from YouTube or other sites may break
their Terms of Service. You are responsible for complying with those terms and with copyright law where you live.
This project doesn't host, index or distribute any media. Lyrics fetched from LRCLIB are user-contributed and may
themselves be copyrighted, so keep the results private.

## Licence and third-party software

The code in this repository is released under the [MIT licence](LICENSE).

The container installs and uses these separately licensed projects. None of their code is included in this repository:

| Project | Used for | Licence |
|---|---|---|
| [FFmpeg](https://ffmpeg.org/) | all video and audio conversion, drawing the lyrics (libass) | LGPL/GPL (the Debian build includes GPL parts such as x264) |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | search and download | Unlicense |
| [Demucs](https://github.com/facebookresearch/demucs) (`htdemucs` model) | removing the singer | MIT (code); check the model weights' terms |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) / [OpenAI Whisper](https://github.com/openai/whisper) models | word timing | MIT |
| [PyTorch](https://pytorch.org/) | runs Demucs | BSD-3-Clause |
| [LRCLIB](https://lrclib.net/) | lyrics lookup (web API, no key) | free public API; lyrics are user-contributed. Set `LRCLIB_USER_AGENT` to identify your install and be gentle with requests |
| [MeTube](https://github.com/alexta69/metube) (optional) | alternative downloader | AGPL-3.0 |
| [aiohttp](https://github.com/aio-libs/aiohttp) | web server | Apache-2.0 |
| DejaVu fonts | lyrics font | free (Bitstream Vera derived) |

The built image is therefore subject to those licences, notably FFmpeg's GPL components. Don't redistribute the
image without checking them.
