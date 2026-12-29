import os
import re
import time
import datetime
import asyncio
import logging
import shutil
import subprocess
import concurrent.futures
import json
import uuid
import aiohttp
import aiofiles
import requests
import tgcrypto
from utils import progress_bar
from pyrogram import Client, filters
from pyrogram.types import Message
from pytube import Playlist
from yt_dlp import YoutubeDL
import yt_dlp as youtube_dl

failed_counter = 0


def duration(filename):
    return float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', filename]))


def exec(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode(errors='replace')


def pull_run(work, cmds):
    with concurrent.futures.ThreadPoolExecutor(max_workers=work) as executor:
        return list(executor.map(exec, cmds))


async def download(url, name):
    path = f'{name}.pdf'
    temp = f'{path}.{uuid.uuid4().hex}.part'
    try:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                async with aiofiles.open(temp, 'wb') as f:
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        await f.write(chunk)
        os.replace(temp, path)
        return path
    except Exception as e:
        logging.error('PDF download failed: %s', type(e).__name__)
        return None
    finally:
        if os.path.exists(temp):
            os.remove(temp)


async def aio(url, name):
    return await download(url, name)


def parse_vid_info(info):
    result = []
    seen = set()
    for line in info.splitlines():
        if '[' in line or '---' in line:
            continue
        parts = line.split('|')[0].split(None, 2)
        if len(parts) == 3:
            fmt, _, res = parts
            if 'RESOLUTION' not in res and 'audio' not in res and res not in seen:
                seen.add(res)
                result.append((fmt, res))
    return result


def vid_info(info):
    return {res: fmt for fmt, res in parse_vid_info(info)}


async def run(cmd):
    proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        return False
    if stdout:
        return '[stdout]\n' + stdout.decode(errors='replace')
    if stderr:
        return '[stderr]\n' + stderr.decode(errors='replace')


def old_download(url, file_name, chunk_size=1024 * 1024):
    temp = f'{file_name}.{uuid.uuid4().hex}.part'
    try:
        with requests.get(url, stream=True, timeout=(30, 60)) as r:
            r.raise_for_status()
            with open(temp, 'wb') as f:
                for chunk in r.iter_content(chunk_size=chunk_size):
                    if chunk:
                        f.write(chunk)
        os.replace(temp, file_name)
        return file_name
    finally:
        if os.path.exists(temp):
            os.remove(temp)


def human_readable_size(size, decimal_places=2):
    for unit in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
        if size < 1024 or unit == 'PB':
            break
        size /= 1024
    return f'{size:.{decimal_places}f} {unit}'


def time_name():
    return datetime.datetime.now().strftime('%Y-%m-%d %H%M%S.mp4')


def get_playlist_videos(playlist_url):
    try:
        with YoutubeDL({'quiet': True, 'extract_flat': True, 'skip_download': True}) as ydl:
            info = ydl.extract_info(playlist_url, download=False)
        return info.get('title'), {v['title']: v.get('url') for v in info.get('entries', []) if v and v.get('title') and v.get('url')}
    except Exception:
        return None, None


def get_all_videos(channel_url):
    with YoutubeDL({'quiet': True, 'extract_flat': True, 'skip_download': True}) as ydl:
        info = ydl.extract_info(channel_url, download=False)
    if 'entries' not in info:
        return None, None
    entries = [v for v in info['entries'] if v and v.get('url')]
    return {i: (v.get('title', 'Video'), v['url']) for i, v in enumerate(entries, 1)}, info.get('title', 'Channel')


def save_to_file(video_links, channel_name):
    filename = re.sub(r'[^\w\s-]', '', channel_name).strip().replace(' ', '_') + '.txt'
    with open(filename, 'w', encoding='utf-8') as f:
        for number, (title, url) in video_links.items():
            if not url.startswith(('https://', 'http://')):
                url = 'https://www.youtube.com' + url if url.startswith('/') else 'https://www.youtube.com/watch?v=' + url
            f.write(f'{number}. {title}: {url}\n')
    return filename


async def download_video(url, cmd, name):
    # Keep the existing 24-fragment tuning; retry temporary upstream 5xx errors.
    options = ' --concurrent-fragments 24 --retries 10 --fragment-retries 10 --socket-timeout 30 --buffer-size 1M --no-mtime'
    if shutil.which('aria2c'):
        options += ' --downloader "http,https:aria2c" --downloader-args "aria2c:-x 16 -s 16 -k 1M -j 1"'

    for attempt in range(1, 4):
        # Capture yt-dlp output so signed URLs and JWTs do not leak to Heroku logs.
        proc = await asyncio.create_subprocess_shell(
            cmd + options,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, error_bytes = await proc.communicate()
        if proc.returncode == 0:
            break
        error_text = error_bytes.decode('utf-8', errors='replace')
        transient = any(x in error_text for x in (
            'HTTP Error 500', 'HTTP Error 502', 'HTTP Error 503',
            'HTTP Error 504', 'Internal Server Error', 'Bad Gateway',
            'Service Unavailable', 'Gateway Timeout',
        ))
        if not transient or attempt == 3:
            logging.error('Video download failed (attempt %s/3): %s',
                          attempt, 'upstream HTTP 5xx' if transient else 'non-retryable error')
            return None
        delay = 2 * attempt
        logging.warning('Temporary upstream HTTP 5xx; retry %s/2 in %ss', attempt, delay)
        await asyncio.sleep(delay)

    base = os.path.splitext(name)[0] if name.endswith(('.mp4', '.mkv', '.webm')) else name
    for path in [name] + [p + ext for p in (name, base) for ext in ('.mp4', '.mkv', '.webm')]:
        if os.path.isfile(path):
            return path
    return None


async def download_hls_safe(url, name):
    # Standard HLS supported by yt-dlp, without custom access-control handling.
    def work():
        with YoutubeDL({'outtmpl': name + '.%(ext)s', 'concurrent_fragment_downloads': 24, 'retries': 10, 'fragment_retries': 10, 'merge_output_format': 'mp4'}) as ydl:
            ydl.download([url])
        for ext in ('.mp4', '.mkv', '.webm', '.ts'):
            if os.path.isfile(name + ext):
                return name + ext
        return None
    return await asyncio.to_thread(work)


async def _remove_message(message):
    try:
        await message.delete(True)
    except Exception:
        pass


async def send_doc(bot: Client, m: Message, cc, ka, cc1, prog, count, name):
    reply = await m.reply_text(f'Uploading » `{name}`')
    try:
        await m.reply_document(ka, caption=cc1, progress=progress_bar, progress_args=(reply, time.time()))
        os.remove(ka)
    finally:
        await _remove_message(reply)


async def send_vid(bot: Client, m: Message, cc, filename, thumb, name, prog):
    await _remove_message(prog)
    reply = await m.reply_text(f'**⥣ Uploading ...** » `{name}`')
    generated = filename + '.jpg'
    try:
        probe = await asyncio.create_subprocess_exec('ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', filename, stdout=asyncio.subprocess.PIPE)
        raw, _ = await probe.communicate()
        info = json.loads(raw)
        stream = next(s for s in info['streams'] if s['codec_type'] == 'video')
        width, height = int(stream['width']), int(stream['height'])
        dur = int(float(info['format'].get('duration', 0)))
        thumbnail = thumb if thumb != 'no' else None
        if thumbnail is None:
            p = await asyncio.create_subprocess_exec('ffmpeg', '-y', '-loglevel', 'error', '-ss', str(min(10, dur // 2)), '-i', filename, '-frames:v', '1', '-vf', 'scale=320:320:force_original_aspect_ratio=decrease', generated)
            if await p.wait() == 0 and os.path.isfile(generated):
                thumbnail = generated
        try:
            await m.reply_video(filename, caption=cc, supports_streaming=True, height=height, width=width, thumb=thumbnail, duration=dur, progress=progress_bar, progress_args=(reply, time.time()))
        except Exception:
            await m.reply_document(filename, caption=cc, progress=progress_bar, progress_args=(reply, time.time()))
        os.remove(filename)
    finally:
        if os.path.isfile(generated):
            os.remove(generated)
        await _remove_message(reply)


async def fast_pdf(bot, chat_id, url, name, caption):
    """Normal PDF downloader, using the existing project's HTTP method."""
    import tempfile
    from pathlib import Path
    import cloudscraper
    from pyrogram.errors import FloodWait

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pdf_") as folder:
        path = Path(folder) / (Path(name).name + ".pdf")

        def fetch_pdf():
            # Keep network and disk operations off the Telegram event loop.
            with cloudscraper.create_scraper() as session:
                with session.get(url.replace(" ", "%20"), stream=True,
                                 timeout=(30, 90)) as response:
                    response.raise_for_status()
                    with path.open("wb") as file:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                file.write(chunk)
            with path.open("rb") as file:
                if b"%PDF-" not in file.read(1024):
                    raise ValueError("Response is not a valid PDF")

        try:
            await asyncio.to_thread(fetch_pdf)
            download_time = time.monotonic() - started
            print(f"[PDF] Download complete: {path.stat().st_size / 1048576:.2f} MiB "
                  f"in {download_time:.2f}s", flush=True)
        except Exception as exc:
            # Avoid printing signed URLs or access tokens in logs.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            print(f"[PDF] Download failed: {type(exc).__name__}"
                  + (f" HTTP {status}" if status is not None else ""), flush=True)
            raise

        upload_started = time.monotonic()
        for attempt in range(3):
            try:
                result = await bot.send_document(chat_id=chat_id, document=str(path),
                                                 caption=caption)
                print(f"[PDF] Upload complete in {time.monotonic() - upload_started:.2f}s",
                      flush=True)
                return result
            except FloodWait as exc:
                if attempt == 2:
                    raise
                wait = getattr(exc, "value", getattr(exc, "x", 1))
                await asyncio.sleep(max(0, float(wait)) + 1)
            except Exception as exc:
                print(f"[PDF] Upload failed: {type(exc).__name__}", flush=True)
                raise


# Original compatibility functions (restored without changes).
async def download_appxpdf(url, name, enc_key=""):
    """
    Bhai yeh function background thread me silent download aur decryption handle karta hai.
    Success hone par final file ka path return karega, fail hone par None.
    """
    import os
    import hashlib
    import shutil
    import subprocess
    import urllib.request
    import asyncio

    pid = os.getpid()
    temp_enc_file = f"temp_enc_{pid}.pdf"
    final_pdf_file = f"{name}.pdf"

    # Silent Background Download Engine
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Mobile Safari/537.36")
    req.add_header("Referer", "https://appx-play.akamai.net.in/")
    
    try:
        def _download():
            with urllib.request.urlopen(req, timeout=60) as response:
                with open(temp_enc_file, 'wb') as out_file:
                    shutil.copyfileobj(response, out_file)
                    
        await asyncio.get_event_loop().run_in_executor(None, _download)
    except Exception:
        if os.path.exists(temp_enc_file): os.remove(temp_enc_file)
        return None

    # Silent Decryption Engine (OpenSSL)
    def _decrypt():
        if not os.path.exists(temp_enc_file):
            return False

        # Agar already plain PDF hai
        with open(temp_enc_file, 'rb') as f:
            if f.read(4) == b'%PDF':
                shutil.copy(temp_enc_file, final_pdf_file)
                return True

        with open(temp_enc_file, 'rb') as f:
            file_bytes = f.read()

        if len(file_bytes) < 32:
            return False

        iv_bytes = file_bytes[:16]
        ciphertext_bytes = file_bytes[16:]
        temp_cipher = f"temp_cipher_{pid}.bin"
        temp_plain = f"temp_plain_{pid}.pdf"

        with open(temp_cipher, 'wb') as f:
            f.write(ciphertext_bytes)

        hex_iv = iv_bytes.hex()
        candidates = [
            enc_key.encode('utf-8')[:16].ljust(16, b'\x00'),
            hashlib.md5(enc_key.encode('utf-8')).digest(),
            hashlib.sha256(enc_key.encode('utf-8')).digest()[:16]
        ]

        success = False
        for cand_bytes in candidates:
            hex_key = cand_bytes.hex()
            
            # Method 1: Standard Padded
            cmd = ["openssl", "aes-128-cbc", "-d", "-K", hex_key, "-iv", hex_iv, "-in", temp_cipher, "-out", temp_plain]
            subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            if os.path.exists(temp_plain):
                with open(temp_plain, 'rb') as f:
                    if f.read(4) == b'%PDF':
                        shutil.move(temp_plain, final_pdf_file)
                        success = True
                        break
                os.remove(temp_plain)

            # Method 2: Zero IV Fallback
            cmd_zero = ["openssl", "aes-128-cbc", "-d", "-K", hex_key, "-iv", "00000000000000000000000000000000", "-in", temp_enc_file, "-out", temp_plain]
            subprocess.run(cmd_zero, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            if os.path.exists(temp_plain):
                with open(temp_plain, 'rb') as f:
                    if f.read(4) == b'%PDF':
                        shutil.move(temp_plain, final_pdf_file)
                        success = True
                        break
                os.remove(temp_plain)

        if os.path.exists(temp_cipher): os.remove(temp_cipher)
        return success

    decryption_success = await asyncio.get_event_loop().run_in_executor(None, _decrypt)
    
    # Clean temporary raw file
    if os.path.exists(temp_enc_file): 
        os.remove(temp_enc_file)

    if decryption_success and os.path.exists(final_pdf_file):
        return final_pdf_file
    else:
        if os.path.exists(final_pdf_file): os.remove(final_pdf_file)
        return None


async def download_secure_pdf(url, name):
    """
    Termux bypass headers ke sath secure PDF download karne ka working function.
    """
    clean_name = f"{name}.pdf"
    print(f"[Secure PDF] Download suru ho raha hai: {clean_name}", flush=True)
    
    cmd = [
        "curl", "-L",
        "-H", "User-Agent: Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Mobile Safari/537.36",
        "-H", "Referer: https://appx-play.akamai.net.in/",
        "-o", clean_name,
        url
    ]
    
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, 
            stdout=asyncio.subprocess.DEVNULL, 
            stderr=asyncio.subprocess.PIPE
        )
        
        _, stderr_data = await process.communicate()
        
        if process.returncode == 0 and os.path.exists(clean_name):
            print(f"[Secure PDF] Download safal raha: {clean_name}", flush=True)
            return clean_name
        else:
            err_msg = stderr_data.decode(errors='ignore').strip() if stderr_data else "Unknown"
            print(f"[Secure PDF] Error: Curl download process fail ho gaya. Log: {err_msg}", flush=True)
            return None
    except Exception as e:
        print(f"[Secure PDF] Exception error: {str(e)}", flush=True)
        return None


async def download_secure_video(url, name):
    """
    Normal HLS (.m3u8) video streams ko bypass headers ke sath download aur copy karne ka working function.
    """
    clean_name = f"{name}.mp4" if not name.endswith(".mp4") else name
    print(f"[Secure Video] Stream compile hona suru ho gaya hai: {clean_name}", flush=True)
    
    cmd = [
        "ffmpeg", "-y",
        "-user_agent", "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Mobile Safari/537.36",
        "-headers", "Referer: https://appx-play.akamai.net.in/\r\n",
        "-i", url,
        "-c", "copy",
        clean_name
    ]
    
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, 
            stdout=asyncio.subprocess.DEVNULL, 
            stderr=asyncio.subprocess.PIPE
        )
        
        while True:
            line_bytes = await process.stderr.readline()
            if not line_bytes:
                break
            line = line_bytes.decode(errors='ignore').strip()
            if "frame=" in line or "time=" in line or "speed=" in line:
                print(f"[Secure Video Process] {line}", flush=True)
            
        await process.wait()
        
        if process.returncode == 0 and os.path.exists(clean_name):
            print(f"[Secure Video] Conversion complete ho gaya: {clean_name}", flush=True)
            return clean_name
        else:
            print("[Secure Video] Error: FFmpeg run completed with failure.", flush=True)
            return None
    except Exception as e:
        print(f"[Secure Video] Exception error: {str(e)}", flush=True)
        return None
