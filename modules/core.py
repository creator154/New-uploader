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
    options = ' --concurrent-fragments 16 --retries 10 --fragment-retries 10 --socket-timeout 30 --buffer-size 1M --no-mtime'
    if shutil.which('aria2c'):
        options += ' --downloader "http,https:aria2c" --downloader-args "aria2c:-x 16 -s 16 -k 1M -j 1"'
    proc = await asyncio.create_subprocess_shell(cmd + options)
    if await proc.wait() != 0:
        return None
    base = os.path.splitext(name)[0] if name.endswith(('.mp4', '.mkv', '.webm')) else name
    for path in [name] + [p + ext for p in (name, base) for ext in ('.mp4', '.mkv', '.webm')]:
        if os.path.isfile(path):
            return path
    return None


async def download_hls_safe(url, name):
    # Standard HLS supported by yt-dlp, without custom access-control handling.
    def work():
        with YoutubeDL({'outtmpl': name + '.%(ext)s', 'concurrent_fragment_downloads': 16, 'retries': 10, 'fragment_retries': 10, 'merge_output_format': 'mp4'}) as ydl:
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
    """Download and upload an authorized direct PDF without artificial delays."""
    import tempfile
    from pathlib import Path
    from pyrogram.errors import FloodWait
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=90)
    with tempfile.TemporaryDirectory(prefix="pdf_") as folder:
        path = Path(folder) / (Path(name).name + ".pdf")
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url.replace(" ", "%20")) as response:
                response.raise_for_status()
                async with aiofiles.open(path, "wb") as file:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        await file.write(chunk)
        with path.open("rb") as file:
            if b"%PDF-" not in file.read(1024):
                raise ValueError("Response is not a PDF")
        while True:
            try:
                return await bot.send_document(chat_id=chat_id, document=str(path), caption=caption)
            except FloodWait as exc:
                await asyncio.sleep(exc.value + 1)
