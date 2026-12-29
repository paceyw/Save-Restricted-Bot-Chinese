# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2025 Save Restricted Bot Chinese contributors.

def _require_yt_dlp():
    """Import yt_dlp on first use (plan §5.4).

    yt_dlp and its dependency tree are the heaviest imports in the bot and
    only /dl and /adl site paths need them. Lazy loading keeps idle RSS down
    and, if the install is broken, degrades only yt-dlp-backed commands at
    task time instead of killing plugin load — and with it the whole bot
    startup (main.py does not isolate per-plugin import failures).
    """
    import yt_dlp
    return yt_dlp


import os
import tempfile
import time
import asyncio
import random
import string
import glob
import requests
import logging
import math
import re
from urllib.parse import urlparse, quote, urljoin
from shared_client import app, _WORKDIR
from pyrogram import filters
from pyrogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaPhoto, InputMediaVideo,
)
from utils.func import get_video_metadata, screenshot, touch_file, task_downloads_dir
from utils.javbus import enrich_details
from utils.missav import (
_hashtag,
    _registered_domain,
    _CHROME_UA,
    _http_get,
    _looks_blocked,
    DEFAULT_MIRRORS as _MISSAV_DEFAULT_MIRRORS,
    GETAV_DEFAULT_MIRRORS as _GETAV_DEFAULT_MIRRORS,
    cover_url_allowed,
    MissAVError,
    build_caption,
    discover_missav_variants,
    download_getav,
    download_missav,
    fetch_getav_movie,
    html_unescape,
    is_getav_url,
    is_missav_url,
    list_getav_sources,
    mirror_candidates,
    missav_base_slug,
    parse_missav_url,
    getav_has_zh_subtitle,
    probe_missav_subtitle,
)
from utils.avsea import (
    AVSEA_HOST,
    discover_avsea_variants,
    download_avsea,
    is_avsea_url,
)
from concurrent.futures import ThreadPoolExecutor
import aiohttp
import aiofiles
import shutil
from config import (
    GETAV_MIRRORS,
    INSTA_COOKIES,
    MISSAV_MAX_JOBS,
    MISSAV_MIRRORS,
    MISSAV_SEGMENT_CONCURRENCY,
    PROGRESS_MIN_INTERVAL,
    X_COOKIES,
    X_MAX_HEIGHT,
    YT_COOKIES,
)
 
logger = logging.getLogger(__name__)
 
 
thread_pool = ThreadPoolExecutor()
screenshot_lock = asyncio.Lock()
# cross-user cap on simultaneous missav pipelines (disk/bandwidth guard)
_missav_jobs_sem = None


def _get_missav_jobs_sem():
    global _missav_jobs_sem
    if _missav_jobs_sem is None:
        _missav_jobs_sem = asyncio.Semaphore(max(1, MISSAV_MAX_JOBS))
    return _missav_jobs_sem


def _report_task(task_id, msg):
    """Push a live progress line into the task's /tasks entry (queue glue)."""
    if not task_id:
        return
    from plugins.tasks import task_update
    task_update(task_id, progress_msg=msg)


def _task_result(task_id, result):
    """Record the terminal outcome and drop the stale progress line."""
    if not task_id:
        return
    from plugins.tasks import task_update
    task_update(task_id, progress_msg='', result=result)


UPLOAD_HEADER = "**⬆️ 上传中**"

X_HOSTS = ("x.com", "twitter.com", "t.co")
X_COVER_DOMAINS = ("twimg.com",)
X_STATUS_RE = re.compile(
    r"https?://(?:www\.|mobile\.|m\.)?(?:x\.com|twitter\.com)/"
    r"(?:i/web/)?(?:[^/?#]+/)?status(?:es)?/(?P<id>\d+)",
    re.IGNORECASE,
)
 
def d_thumbnail(thumbnail_url, save_path, timeout=(5, 20), max_bytes=10 * 1024 * 1024):
    # review (SSRF medium): og:image / movie-JSON covers are page-controlled.
    # Scheme + private-host + registered-domain allowlist, else drop the
    # cover — the generic uploader can use a video screenshot.
    if not cover_url_allowed(thumbnail_url,
                             (*_MISSAV_DEFAULT_MIRRORS,
                              *_GETAV_DEFAULT_MIRRORS,
                              *X_COVER_DOMAINS)):
        logger.info("cover host not allowed, dropping thumbnail: %s",
                    thumbnail_url[:80])
        return None
    try:
        response = requests.get(thumbnail_url, stream=True, timeout=timeout)
        response.raise_for_status()
        received = 0
        with open(save_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                received += len(chunk)
                if received > max_bytes:
                    raise requests.exceptions.RequestException(
                        f"thumbnail exceeds {max_bytes} bytes")
                f.write(chunk)
        return save_path
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to download thumbnail: {e}")
        _remove_quiet(save_path)
        return None
    except OSError as e:
        logger.error(f"Failed to save thumbnail: {e}")
        _remove_quiet(save_path)
        return None


def _remove_quiet(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
 
 
async def download_thumbnail_async(url, path):
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            if response.status == 200:
                with open(path, 'wb') as f:
                    f.write(await response.read())
 
 
async def extract_audio_async(ydl_opts, url):
    def sync_extract():
        with _require_yt_dlp().YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(url, download=True)
    return await asyncio.get_event_loop().run_in_executor(thread_pool, sync_extract)
 
 
def get_random_string(length=7):
    characters = string.ascii_letters + string.digits
    return ''.join(random.choice(characters) for _ in range(length)) 
async def process_audio(message, url, cookies_env_var=None, task_id=None):
    cookies = cookies_env_var if cookies_env_var else None

    temp_cookie_path = None
    if cookies:
        with tempfile.NamedTemporaryFile(delete=False, mode='w', suffix='.txt') as temp_cookie_file:
            temp_cookie_file.write(cookies)
            temp_cookie_path = temp_cookie_file.name

    # Task-scoped scratch dir (plan §5.2, review finding): the fixed
    # A branded temporary filename leaked on cancellation/crash because the
    # worker's task-dir net could not see it. Falls back to the shared
    # downloads dir for direct (non-queued) calls.
    if task_id:
        download_dir = task_downloads_dir(task_id)
    else:
        download_dir = os.path.join(_WORKDIR, 'downloads')
        os.makedirs(download_dir, exist_ok=True)
    random_filename = os.path.join(
        download_dir, f"audio_{message.from_user.id}_{get_random_string()}"
    )
    download_path = f"{random_filename}.mp3"
    thumbnail_path = None

    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': f"{random_filename}.%(ext)s",
        'cookiefile': temp_cookie_path,
        'postprocessors': [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '192'}],
        'quiet': False,
        'noplaylist': True,
    }

    chat_id = message.chat.id
    progress_message = await message.reply_text("**__开始提取音频...__**")
    _report_task(task_id, '提取音频中...')
 
    try:
        info_dict = await extract_audio_async(ydl_opts, url)
        title = info_dict.get('title', '提取的音频')

        await progress_message.edit_text("**__正在编辑元数据...__**")
        _report_task(task_id, '编辑音频元数据...')

        if os.path.exists(download_path):
            def edit_metadata():
                nonlocal thumbnail_path
                # mutagen only serves MP3 tagging (plan §5.4): load it here
                # so /dl video tasks and idle startup never pay for it.
                from mutagen.id3 import ID3, TIT2, APIC
                from mutagen.mp3 import MP3
                audio_file = MP3(download_path, ID3=ID3)
                try:
                    audio_file.add_tags()
                except Exception:
                    pass
                audio_file.tags["TIT2"] = TIT2(encoding=3, text=title)
                audio_file.tags.pop("TPE1", None)
                audio_file.tags.pop("COMM", None)
                thumbnail_url = info_dict.get('thumbnail')
                if thumbnail_url:
                    thumbnail_path = os.path.join(
                        download_dir, f"thumb_{get_random_string()}.jpg"
                    )
                    asyncio.run(download_thumbnail_async(thumbnail_url, thumbnail_path))
                    with open(thumbnail_path, 'rb') as img:
                        audio_file.tags["APIC"] = APIC(
                            encoding=3, mime='image/jpeg', type=3, desc='Cover', data=img.read()
                        )
                audio_file.save()

            await asyncio.to_thread(edit_metadata)

        if os.path.exists(download_path):
            await progress_message.delete()
            prog = await app.send_message(chat_id, "**__开始上传...__**")
            _report_task(task_id, '上传音频中...')
            await app.send_audio(
                chat_id,
                audio=download_path,
                caption=f"**{title}**",
                title=title,
                performer=None,
                progress=progress_bar,
                progress_args=(UPLOAD_HEADER, prog, time.time(), download_path)
            )
            if prog:
                await prog.delete()
            _task_result(task_id, '✅ 音频上传完成')
        else:
            await message.reply_text("**__提取后未找到音频文件！__**")
            _task_result(task_id, '❌ 提取后未找到音频文件')

    except Exception as e:
        logger.exception("Error during audio extraction or upload")
        await message.reply_text(f"**__发生错误：{e}__**")
        _task_result(task_id, f'❌ 音频提取失败：{str(e)[:80]}')
    finally:
        if os.path.exists(download_path):
            os.remove(download_path)
        if thumbnail_path and os.path.exists(thumbnail_path):
            os.remove(thumbnail_path)
        if temp_cookie_path and os.path.exists(temp_cookie_path):
            os.remove(temp_cookie_path)


@app.on_message(filters.command("adl"))
async def adl_handler(client, message):
    user_id = message.from_user.id

    if len(message.text.split()) < 2:
        await message.reply_text("**用法：** `/adl <video-link>`\n\n请提供有效的视频链接！")
        return

    url = message.text.split()[1]
    from plugins.tasks import _MAX_QUEUE, create_task, enqueue_task, get_queue_size
    if get_queue_size(user_id) >= _MAX_QUEUE:
        await message.reply_text(f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
        return
    task = create_task(user_id, 'adl', 1, url=url, message=message)
    if not await enqueue_task(user_id, task):
        await message.reply_text(f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
        return
    qpos = get_queue_size(user_id)
    await message.reply_text(
        '🎵 音频提取任务已加入队列。\n'
        f'位置：{"执行中" if qpos <= 1 else f"队列第 {qpos - 1} 位"}\n'
        '使用 /tasks 查看进度。')


def _host_in(url, *domains):
    """True when url's host belongs to one of the registered domains.

    urlparse-based, mirroring the missav/getav routers (_host_allowed):
    http(s) schemes only, and the parse copy folds ``\\`` to ``/`` so the
    decision matches the WHATWG/requests view of ``evil.com\\@youtube.com``
    (plain substring checks routed that URL — and
    ``https://evil.com/?u=youtube.com`` — to the YouTube branch, letting a
    query string bypass the duration check; issue #14). Bare-host pastes
    without a scheme ("youtu.be/x") keep their old routing via https
    normalization; _registered_domain() absorbs www. and the trailing-dot
    FQDN form.
    """
    if not url:
        return False
    if "://" not in url:
        url = "https://" + url.strip()
    try:
        parsed = urlparse(url.replace("\\", "/"))
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return _registered_domain(parsed.hostname or "") in {d.lower() for d in domains}


async def run_adl(message, url, task_id=None):
    """Cookie-aware site routing for a queued /adl task."""
    if _host_in(url, "instagram.com"):
        await process_audio(message, url, cookies_env_var=INSTA_COOKIES, task_id=task_id)
    elif _host_in(url, "youtube.com", "youtu.be"):
        await process_audio(message, url, cookies_env_var=YT_COOKIES, task_id=task_id)
    elif _host_in(url, *X_HOSTS):
        await process_audio(message, url, cookies_env_var=X_COOKIES, task_id=task_id)
    else:
        await process_audio(message, url, task_id=task_id)


async def fetch_video_info(url, ydl_opts, progress_message, check_duration_and_size):
    with _require_yt_dlp().YoutubeDL(ydl_opts) as ydl:
        info_dict = ydl.extract_info(url, download=False)

        if check_duration_and_size:
            duration = info_dict.get('duration', 0)
            if duration and duration > 3 * 3600:   
                await progress_message.edit_text("**❌ __视频时长超过 3 小时，已中止下载...__**")
                return None

            estimated_size = info_dict.get('filesize_approx', 0)
            if estimated_size and estimated_size > 2 * 1024 * 1024 * 1024:   
                await progress_message.edit_text("**🤞 __视频大小超过 2GB，已中止下载。__**")
                return None

        return info_dict

def download_video(url, ydl_opts):
    with _require_yt_dlp().YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])


@app.on_message(filters.command("dl"))
async def dl_handler(client, message):
    user_id = message.from_user.id

    parts = message.text.split()
    if len(parts) < 2:
        await message.reply_text(
            "**用法：** `/dl <video-link>`\n"
            "X/Twitter：`/dl https://x.com/<用户>/status/<推文ID>`（多视频推文逐个发送）\n"
            "中文字幕烧录：`/dl -sub <getav、missav 或 avsea 链接>`（需完整重编码，耗时较长）\n"
            "番号搜索：`/search SSIS-405`，或直接发送番号文本\n\n"
            "请提供有效的视频链接！")
        return

    # /dl [-sub] <url> — flag may appear before or after the link
    want_subtitle = "-sub" in parts[1:]
    url = next((p for p in parts[1:] if p != "-sub"), "")
    if not url:
        await message.reply_text("**用法：** `/dl [-sub] <video-link>`")
        return

    from plugins.tasks import _MAX_QUEUE, create_task, enqueue_task, get_queue_size
    if get_queue_size(user_id) >= _MAX_QUEUE:
        await message.reply_text(f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
        return

    # getav: probe the movie JSON up-front so multi-version pages offer a
    # selection card instead of silently auto-picking (single-version and
    # every other site keep the direct-enqueue path).
    getav_hosts = GETAV_MIRRORS or list(_GETAV_DEFAULT_MIRRORS)
    if is_getav_url(url, getav_hosts):
        try:
            data, _host = await asyncio.to_thread(fetch_getav_movie, url, tuple(getav_hosts))
        except MissAVError as e:
            await message.reply_text(f"**__getav 视频信息获取失败：{e}__**")
            return
        versions = list_getav_sources(data.get("videoSources") or [])
        if not versions:
            await message.reply_text("**__视频没有可用的播放源__**")
            return
        if len(versions) > 1:
            await _send_version_card(message, user_id, url, want_subtitle, versions)
            return

    # missav: probe the sister versions up-front so multi-version pages offer
    # a selection card instead of silently downloading whatever variant was
    # pasted (single-version pages keep the direct-enqueue path; a blocked
    # probe degrades to the pasted page alone inside discover_missav_variants).
    if is_avsea_url(url):
        variants = await asyncio.to_thread(discover_avsea_variants, url)
        if len(variants) > 1:
            await _send_missav_card(message, user_id, url, want_subtitle, variants)
            return
        task = create_task(user_id, 'dl', 1, url=url, want_subtitle=want_subtitle, message=message)
        if await enqueue_task(user_id, task):
            qpos = get_queue_size(user_id)
            await message.reply_text(
                '📦 下载任务已加入队列。\n'
                f'位置：{"执行中" if qpos <= 1 else f"队列第 {qpos - 1} 位"}\n'
                '使用 /tasks 查看进度。')
        return

    missav_hosts = MISSAV_MIRRORS or list(_MISSAV_DEFAULT_MIRRORS)
    if is_missav_url(url, missav_hosts):
        try:
            variants = await discover_missav_variants(url, tuple(missav_hosts))
        except Exception as e:
            logger.warning("missav variant discovery failed: %s", e)
            variants = []
        if len(variants) > 1:
            await _send_missav_card(message, user_id, url, want_subtitle, variants)
            return

    task = create_task(user_id, 'dl', 1, url=url, want_subtitle=want_subtitle, message=message)
    if not await enqueue_task(user_id, task):
        await message.reply_text(f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
        return
    qpos = get_queue_size(user_id)
    await message.reply_text(
        '📦 下载任务已加入队列。\n'
        f'位置：{"执行中" if qpos <= 1 else f"队列第 {qpos - 1} 位"}\n'
        '使用 /tasks 查看进度。')


# ─── getav version selection card ──────────────────────────────────────────────
# /dl on a multi-version getav page stops here: the user picks a version on
# an inline card, the callback enqueues the download with the source pinned.
# One open prompt per user; stale prompts are answered as expired and swept.
_GETAV_PROMPTS = {}          # uid -> prompt dict
_GETAV_PROMPT_SEQ = 0        # token per prompt, embedded in callback data
_GETAV_PROMPT_TTL = 600      # seconds before a card is considered abandoned


def _compare_releases(rows):
    labels = [row[2] for row in rows]
    if not any("标注可信度" in label for label in labels):
        return ""
    lines = ["版本对比（模型来自来源标注，未实测）"]
    for index, label in enumerate(labels[:12], 1):
        model = "" if "标注可信度" in label else " · 模型未知"
        sub = "" if "字幕" in label or "中字" in label else " · 字幕未知"
        lines.append(f"{index}. {label[:85]}{model}{sub}")
    return "\n" + "\n".join(lines)


async def _send_version_card(message, uid, url, want_subtitle, versions):
    global _GETAV_PROMPT_SEQ
    _GETAV_PROMPT_SEQ += 1
    token = f'{_GETAV_PROMPT_SEQ:x}'
    _GETAV_PROMPTS[uid] = {
        'token': token,
        'url': url,
        'want_subtitle': want_subtitle,
        'message': message,
        'versions': versions,
        'created_at': time.time(),
    }
    buttons = [
        [InlineKeyboardButton(
            ('⭐ ' if i == 0 else '') + label,
            callback_data=f'gav:{token}:{i}')]
        for i, (_src_url, _fam, label) in enumerate(versions)
    ]
    sub_note = '\n-sub 将处理中文字幕（已有字幕不重复处理）' if want_subtitle else ''
    sub_note += _compare_releases(versions)
    await message.reply_text(
        '🎬 **检测到多个版本，请选择要下载的版本：**\n'
        '（⭐ 为自动推荐的默认版本；'
 f'{_GETAV_PROMPT_TTL // 60} 分钟内有效，/stop 可取消）{sub_note}',
        reply_markup=InlineKeyboardMarkup(buttons))


@app.on_callback_query(filters.regex(r'^gav:([0-9a-f]+):(\d+)$'))
async def getav_version_callback(client, query):
    uid = query.from_user.id
    prompt = _GETAV_PROMPTS.get(uid)
    token, idx_s = query.matches[0].group(1), query.matches[0].group(2)
    if (prompt is None or prompt['token'] != token
            or time.time() - prompt['created_at'] > _GETAV_PROMPT_TTL):
        try:
            await query.answer('选择已过期，请重新发送 /dl', show_alert=True)
        except Exception:
            pass
        return
    idx = int(idx_s)
    versions = prompt['versions']
    if idx >= len(versions):
        await query.answer('无效的版本，请重新发送 /dl', show_alert=True)
        return
    source_url, _fam, label = versions[idx]
    _GETAV_PROMPTS.pop(uid, None)
    try:
        await query.answer()
    except Exception:
        pass
    try:
        await query.edit_text(f'✅ 已选择 **{label}**，正在加入队列...')
    except Exception:
        pass

    from plugins.tasks import _MAX_QUEUE, create_task, enqueue_task, get_queue_size
    if get_queue_size(uid) >= _MAX_QUEUE:
        await prompt['message'].reply_text(
            f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
        return
    task = create_task(uid, 'dl', 1, url=prompt['url'],
                       want_subtitle=prompt['want_subtitle'],
                       source_url=source_url,
                       message=prompt['message'])
    if not await enqueue_task(uid, task):
        await prompt['message'].reply_text(
            f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
        return
    qpos = get_queue_size(uid)
    await prompt['message'].reply_text(
        f'📦 下载任务（{label}）已加入队列。\n'
        f'位置：{"执行中" if qpos <= 1 else f"队列第 {qpos - 1} 位"}\n'
        '使用 /tasks 查看进度。')


def discard_getav_prompts(uid=None):
    """Drop open version cards (/stop wiring + sweeper entry point)."""
    if uid is None:
        return len(_GETAV_PROMPTS.clear() or _GETAV_PROMPTS)
    return 1 if _GETAV_PROMPTS.pop(uid, None) is not None else 0


async def _sweep_getav_prompts(now=None):
    if now is None:
        now = time.time()
    for uid, prompt in list(_GETAV_PROMPTS.items()):
        if now - prompt['created_at'] > _GETAV_PROMPT_TTL:
            _GETAV_PROMPTS.pop(uid, None)


try:
    from plugins.tasks import register_sweep_hook
    register_sweep_hook(_sweep_getav_prompts)
except Exception:
    pass  # test stubs may not expose the hook


# ─── missav version selection card (issue #17 wiring) ──────────────────────────
# Same prompt/token/TTL/sweeper pattern as the getav card: /dl on a
# multi-version missav page stops here and the user picks a variant. Each
# variant is its OWN page URL (unlike getav where one URL pins a source),
# so the callback enqueues the variant's URL directly. One open prompt per
# user; stale prompts are answered as expired and swept.
_MISSAV_PROMPTS = {}          # uid -> prompt dict
_MISSAV_PROMPT_SEQ = 0        # token per prompt, embedded in callback data
_MISSAV_CARD_ORDER = {"uc-cn": 0, "cn": 1, "uc": 2, "raw": 3}  # 推荐=uc-cn 最优


async def _send_missav_card(message, uid, url, want_subtitle, variants):
    global _MISSAV_PROMPT_SEQ
    _MISSAV_PROMPT_SEQ += 1
    token = f'{_MISSAV_PROMPT_SEQ:x}'
    ordered = sorted(variants, key=lambda v: _MISSAV_CARD_ORDER.get(v[0], 9))
    _MISSAV_PROMPTS[uid] = {
        'token': token,
        'url': url,
        'want_subtitle': want_subtitle,
        'message': message,
        'variants': ordered,
        'created_at': time.time(),
    }
    buttons = [
        [InlineKeyboardButton(
            ('⭐ ' if i == 0 else '') + label,
            callback_data=f'mav:{token}:{i}')]
        for i, (_variant, _vurl, label) in enumerate(ordered)
    ]
    buttons.append([InlineKeyboardButton('⏬ 全部下载', callback_data=f'mav:{token}:all')])
    sub_note = '\n-sub 将处理中文字幕（已有字幕不重复处理）' if want_subtitle else ''
    sub_note += _compare_releases(ordered)
    await message.reply_text(
        '🎬 **检测到多个版本，请选择要下载的版本：**\n'
        '（⭐ 为自动推荐的默认版本；'
        f'{_GETAV_PROMPT_TTL // 60} 分钟内有效，/stop 可取消）{sub_note}',
        reply_markup=InlineKeyboardMarkup(buttons))


@app.on_callback_query(filters.regex(r'^mav:([0-9a-f]+):(all|\d+)$'))
async def missav_version_callback(client, query):
    uid = query.from_user.id
    prompt = _MISSAV_PROMPTS.get(uid)
    token, sel = query.matches[0].group(1), query.matches[0].group(2)
    if (prompt is None or prompt['token'] != token
            or time.time() - prompt['created_at'] > _GETAV_PROMPT_TTL):
        try:
            await query.answer('选择已过期，请重新发送 /dl', show_alert=True)
        except Exception:
            pass
        return
    variants = prompt['variants']
    if sel == 'all':
        combined = next((v for v in variants if v[0] == 'uc-cn'), None)
        if combined:
            picks = [combined]        # 组合页存在：只下组合（中字+无码已合一）
        else:
            picks = [v for v in variants if v[0] in ('cn', 'uc')]
    else:
        idx = int(sel)
        if idx >= len(variants):
            try:
                await query.answer('无效的版本，请重新发送 /dl', show_alert=True)
            except Exception:
                pass
            return
        picks = [variants[idx]]
    _MISSAV_PROMPTS.pop(uid, None)
    try:
        await query.answer()
    except Exception:
        pass
    try:
        await query.edit_text('✅ 正在加入队列...')
    except Exception:
        pass
    await _enqueue_dl_tasks(uid, prompt['message'],
                            [v[1] for v in picks],
                            want_subtitle=prompt['want_subtitle'])


async def route_x_link(message):
    url = (message.text or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    match = X_STATUS_RE.match(url)
    if match and re.fullmatch(r"/?(?:[?#]\S*)?", url[match.end():]) and not re.search(r"\s", url):
        url = url[:match.end()]
    elif not re.fullmatch(r"https?://t\.co/[A-Za-z0-9]+", url, re.I):
        return False
    await _enqueue_dl_tasks(message.from_user.id, message, [url], False)
    return True


async def _enqueue_dl_tasks(uid, message, urls, want_subtitle):
    """Enqueue one /dl task per URL, re-checking the per-user queue cap for
    EVERY task so「全部下载」stops cleanly at the first full check."""
    from plugins.tasks import _MAX_QUEUE, create_task, enqueue_task, get_queue_size
    for url in urls:
        if get_queue_size(uid) >= _MAX_QUEUE:
            await message.reply_text(
                f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
            return
        task = create_task(uid, 'dl', 1, url=url, want_subtitle=want_subtitle,
                           message=message)
        if not await enqueue_task(uid, task):
            await message.reply_text(
                f'队列已满（{_MAX_QUEUE} 个任务排队中）。请使用 /tasks 查看，或 /stop 取消。')
            return
        qpos = get_queue_size(uid)
        await message.reply_text(
            '📦 下载任务已加入队列。\n'
            f'位置：{"执行中" if qpos <= 1 else f"队列第 {qpos - 1} 位"}\n'
            '使用 /tasks 查看进度。')


def discard_missav_prompts(uid=None):
    """Drop open missav version cards (/stop wiring + sweeper entry point)."""
    if uid is None:
        return len(_MISSAV_PROMPTS.clear() or _MISSAV_PROMPTS)
    return 1 if _MISSAV_PROMPTS.pop(uid, None) is not None else 0


async def _sweep_missav_prompts(now=None):
    if now is None:
        now = time.time()
    for uid, prompt in list(_MISSAV_PROMPTS.items()):
        if now - prompt['created_at'] > _GETAV_PROMPT_TTL:
            _MISSAV_PROMPTS.pop(uid, None)


try:
    from plugins.tasks import register_sweep_hook
    register_sweep_hook(_sweep_missav_prompts)
except Exception:
    pass  # test stubs may not expose the hook


# ─── missav code search (issue #16, 规格 §2 方案A + D2) ────────────────────────
# /search <code> — or a bare code typed as plain text (batch.py routes it
# here) — lists up to 10 hits from https://{mirror}/search/{code} on a
# cover card. Full-catalog search on purpose (D2 拍板): no filters param;
# chinese/uncensored variants surface via slug badges. A single hit still
# shows the card (D2 拍板, 防错下). Picking one discovers sister versions
# (mav card when several exist, direct enqueue otherwise).
_SEARCH_PROMPTS = {}          # uid -> prompt dict
_SEARCH_PROMPT_SEQ = 0        # token per prompt, embedded in callback data
_SEARCH_PAGE_SIZE = 6         # result rows per card page; footer nav on demand

# 番号四层识别（插件1 思路）：FC2 / HEYZO / 纯数字 / 字母-数字，归一化为
# CODE-123 供站内搜索使用。长前缀在前（FC2 不得落进字母-数字层）。
_CODE_LAYERS = (
    (re.compile(r"^FC2[-_ .]?(?:PPV)?[-_ .]?(\d{3,8})$"), "FC2-PPV-{}"),
    (re.compile(r"^HEYZO[-_ .]?(\d{3,5})$"), "HEYZO-{}"),
    (re.compile(r"^(\d{6})[-_ .](\d{3,4})$"), "{}-{}"),
    (re.compile(r"^([A-Z]{2,7})[-_ .]?(\d{2,5})$"), "{}-{}"),
)


def _looks_like_url(text):
    """Distinguish a pasted URL/host from a bare code like ``SSIS405``."""
    s = (text or "").strip()
    if "://" in s or " " in s:
        return "://" in s
    return bool(re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+(/|\?|#|$)", s, re.IGNORECASE))


def _normalize_video_code(text):
    """番号归一化（插件1 四层思路）：FC2 / HEYZO / 纯数字 / 字母-数字。

    'ssis405' / 'SSIS 405' / 'ssis-405' → 'SSIS-405'，FC2 系 →
    'FC2-PPV-<数字>'，'092014_887' → '092014-887'；URL 与识别不了的
    输入返回 None。
    """
    s = re.sub(r"\s+", " ", str(text or "").strip()).upper()
    if not s or _looks_like_url(s):
        return None
    for pattern, template in _CODE_LAYERS:
        m = pattern.match(s)
        if m:
            return template.format(*m.groups())
    if re.fullmatch(r"\d{3,8}", s):        # bare numeric code
        return s
    return None


_SEARCH_ANCHOR_RE = re.compile(
    r"<a\b[^>]*?href=(['\"])(.*?)\1[^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_SEARCH_IMG_RE = re.compile(
    r"<img\b[^>]*?(?:data-src|src)=(['\"])(.*?)\1", re.IGNORECASE)
_SEARCH_TAG_RE = re.compile(r"<[^>]+>")


_AVSEA_SEARCH_ANCHOR_RE = re.compile(
    r'<a\b[^>]*?href="([^"]*/movies/([a-z0-9][a-z0-9-]*))"[^>]*>(.*?)</a>', re.S | re.I)


_GETAV_SEARCH_ANCHOR_RE = re.compile(
    r'<a[^>]+href="([^"]*/videos/([a-z0-9][a-z0-9-]*))"[^>]*>(.*?)</a>', re.S | re.I)


def _search_title(body, fallback):
    text = re.sub(r"\s+", " ", _SEARCH_TAG_RE.sub(" ", body)).strip()
    attrs = re.findall(r"""(?:\s)(?:alt|title|aria-label|data-badge)\s*=\s*(["'])(.*?)\1""", body, re.I)
    labels = [html_unescape(value).strip() for _, value in attrs if value.strip()]
    title = html_unescape(text) or next(iter(labels), fallback)
    return title, " ".join([title, *labels])


def _result_badges(slug, title="", site="missav"):
    from utils.versions import site_flags
    from utils.versions import release_info, release_labels
    flags = site_flags(site, slug, title)
    return "·".join(flags + release_labels(release_info(title, flags)))


def _parse_missav_search_html(html, base=None, hosts=None, limit=10):
    """Parse a /search/<code> results page into result dicts.

    Only anchors that parse as missav VIDEO pages count (listing/category
    links are ignored); duplicates collapse by slug; capped at ``limit``
    (D2: 10 条). Pure regex over the served HTML — tests use hand-made
    fixtures, never the network.
    """
    out, seen = [], set()
    for m in _SEARCH_ANCHOR_RE.finditer(html or ""):
        href, body = m.group(2).strip(), m.group(3)
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        if base:
            href = urljoin(base, href)
        info = parse_missav_url(href, hosts or _MISSAV_DEFAULT_MIRRORS)
        if not info:
            continue
        slug = info["slug"].lower()
        if slug in seen:
            continue
        seen.add(slug)
        title, evidence = _search_title(body, missav_base_slug(slug).upper())
        img = _SEARCH_IMG_RE.search(body)
        thumb = ""
        if img:
            thumb = img.group(2).strip()
            if base and not urlparse(thumb).netloc:
                thumb = urljoin(base, thumb)
        out.append({
            "title": title,
            "href": href,
            "thumb": thumb,
            "badges": _result_badges(slug, evidence, "missav"),
        })
        if len(out) >= limit:
            break
    return out


def _getav_search(code, hosts):
    """getav 站内搜索：/zh/search?q={code}，结构与 missav 搜索同型。

    Returns (results, None) / ([], None) / (None, 中文错误提示)。同步。
    """
    hosts = tuple(hosts or ())
    if not hosts:
        return None, "**__未配置 getav 镜像，无法搜索__**"
    saw_block = False
    for host in hosts:
        search_url = f"https://{host}/zh/search?q={quote(code)}"
        resp, err = _http_get(search_url, headers={"User-Agent": _CHROME_UA})
        if resp is None:
            logger.info("getav search unreachable %s: %s", search_url, err)
            continue
        text = resp.text or ""
        if resp.status_code == 404:
            return [], None
        if _looks_blocked(resp, text):
            saw_block = True
            continue
        if resp.status_code != 200:
            continue
        results, seen = [], set()
        for m in _GETAV_SEARCH_ANCHOR_RE.finditer(text):
            slug = m.group(2).lower()
            if slug in seen:
                continue
            seen.add(slug)
            title, evidence = _search_title(m.group(3), slug.upper())
            img = _SEARCH_IMG_RE.search(m.group(3))
            results.append({
                "title": title[:120],
                "href": f"https://{host}/zh/videos/{slug}",
                "thumb": img.group(2).strip() if img else "",
                "badges": _result_badges(slug, evidence, "getav"),
                "source": "getav",
            })
            if len(results) >= 10:
                break
        if results:
            return results, None
        return [], None
    if saw_block:
        return None, None          # getav 被拦不阻塞整体：静默降级
    return [], None




def _avsea_search(code, hosts=(AVSEA_HOST,)):
    """avsea.site 站内搜索（/search/{code}）；尽力而为，失败静默返回 []。

    解析复用 missav 搜索解析器（avsea 为同引擎克隆），host 限定 avsea。
    """
    search_url = f"https://{hosts[0]}/search/{quote(code)}"
    try:
        resp, err = _http_get(search_url, headers={"User-Agent": _CHROME_UA})
    except Exception:
        return [], None
    if resp is None or resp.status_code != 200:
        logger.info("avsea search unavailable %s: %s",
                    search_url, err or getattr(resp, "status_code", "?"))
        return [], None
    text = resp.text or ""
    if _looks_blocked(resp, text):
        logger.info("avsea search blocked (status %s)", resp.status_code)
        return [], None
    results, seen = [], set()
    for m in _AVSEA_SEARCH_ANCHOR_RE.finditer(text):
        slug = m.group(2).lower()
        if slug in seen:
            continue
        seen.add(slug)
        title, evidence = _search_title(m.group(3), slug.upper())
        img = _SEARCH_IMG_RE.search(m.group(3))
        results.append({
            "title": html_unescape(title)[:120],
            "href": f"https://{hosts[0]}/movies/{slug}",
            "thumb": img.group(2).strip() if img else "",
            "badges": _result_badges(slug, evidence, "avsea"),
            "source": "avsea",
        })
        if len(results) >= 10:
            break
    return results, None


_SEARCH_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="catalog")


def _source_result(job):
    try:
        return job.result()
    except Exception as exc:
        logger.warning("Catalog unavailable (%s)", type(exc).__name__)
        return None, "搜索源暂不可用，请稍后重试"


def _search_both(code, missav_hosts, getav_hosts):
    """三源搜索：missav / getav / avsea，结果轮插合并（D2 定稿）。

    同源内各自去重；跨源保留（同番号在不同站是不同的流/版本选择）。
    任一源有结果即合并返回；有源被拦/出错时优先报错误（可重试）；
    三源皆失败或全部确认无结果才分别返回错误/空。
    """
    jobs = (_SEARCH_POOL.submit(_missav_search, code, missav_hosts),
            _SEARCH_POOL.submit(_getav_search, code, getav_hosts),
            _SEARCH_POOL.submit(_avsea_search, code))
    (missav_results, missav_err), (getav_results, _gerr), (avsea_results, _aerr) = map(_source_result, jobs)
    for r in missav_results or []:
        r["source"] = "missav"
    queues = [missav_results or [], getav_results or [], avsea_results or []]
    # Prefer exact matches before truncation. Keep fuzzy results only as fallback.
    normalized = _normalize_video_code(code)
    if normalized:
        pattern = re.compile(r"(?<![a-z0-9])" + normalized.replace("-", "[-_ .]?") + r"(?![a-z0-9])", re.I)
        exact = [[r for r in q if pattern.search(urlparse(r["href"]).path.split("/")[-1])]
                 for q in queues]
        if any(exact):
            queues = exact
    merged, idx = [], [0, 0, 0]
    while len(merged) < 10:
        added = False
        for qi, q in enumerate(queues):
            if idx[qi] < len(q):
                merged.append(q[idx[qi]])
                idx[qi] += 1
                added = True
                if len(merged) >= 10:
                    break
        if not added:
            break
    if merged:
        return merged, None
    errs = [err for results, err in
            ((missav_results, missav_err), (getav_results, _gerr), (avsea_results, _aerr))
            if results is None and err]
    if errs:
        return None, errs[0]
    if (missav_results is not None or getav_results is not None
            or avsea_results is not None):
        return [], None            # 至少一个源确认无结果
    return None, "**__搜索失败，请稍后再试__**"


def _missav_search(code, hosts):
    """站内搜索：任一镜像的 /search/{code} 解析出结果即返回。

    Returns (results, None)；确认无结果 ([], None)；镜像全被 Cloudflare
    拦/不可达时 (None, 中文错误提示)。同步函数（_http_get 是同步的），
    调用方用 asyncio.to_thread 包一层。
    """
    hosts = tuple(hosts or ())
    if not hosts:
        return None, "**__未配置 missav 镜像，无法搜索__**"
    search_url = f"https://{hosts[0]}/search/{quote(code)}"
    saw_block = False
    for candidate in mirror_candidates(search_url, hosts):
        resp, err = _http_get(candidate, headers={"User-Agent": _CHROME_UA})
        if resp is None:
            logger.info("missav search unreachable %s: %s", candidate, err)
            continue
        text = resp.text or ""
        if resp.status_code == 404:
            return [], None
        if _looks_blocked(resp, text):
            saw_block = True
            logger.info("missav search blocked %s (status %s)",
                        candidate, resp.status_code)
            continue
        if resp.status_code != 200:
            continue
        results = _parse_missav_search_html(text, base=candidate, hosts=hosts)
        if results:
            return results, None
        return [], None           # 200 但列表为空：确实没有结果
    if saw_block:
        return None, "**__搜索页被 Cloudflare 拦截，请稍后再试__**"
    return None, "**__搜索失败：镜像均不可达，请稍后再试__**"


def _library_link(code):
    """User-opened catalog link only. Does not claim a match or start a download."""
    return InlineKeyboardButton(
        f"⭐ LTXLib · {code} · 外部查询 ↗",
        url="https://ltxlib.dpdns.org/movie/" + quote(code, safe=""))


def _search_page_markup(token, results, page, code):
    """Keyboard for one card page: one result per row (title + badge),
    footer 上一页/下一页 only when another page exists."""
    rows = [[_library_link(code)]]
    start = page * _SEARCH_PAGE_SIZE
    for i in range(start, min(start + _SEARCH_PAGE_SIZE, len(results))):
        item = results[i]
        chip = {"missav": "M", "getav": "G"}.get(item.get("source", "missav"), "A")
        label = f"{i + 1}. [{chip}] {item['title'][:30]}{'…' if len(item['title']) > 30 else ''}"
        if item["badges"]:
            label += f"｜{item['badges']}"
        rows.append([InlineKeyboardButton(label, callback_data=f"srch:{token}:{i}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            "‹ 上一页", callback_data=f"srchpage:{token}:{page - 1}"))
    if start + _SEARCH_PAGE_SIZE < len(results):
        nav.append(InlineKeyboardButton(
            "下一页 ›", callback_data=f"srchpage:{token}:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


async def _edit_or_reply(message_obj, fallback_message, text, code):
    markup = InlineKeyboardMarkup([[_library_link(code)]])
    try:
        await message_obj.edit_text(text, reply_markup=markup)
    except Exception:
        await fallback_message.reply_text(text, reply_markup=markup)


async def start_missav_search(message, raw_code):
    """Normalize the code, run the mirror search, present the cover card."""
    code = _normalize_video_code(raw_code)
    if not code:
        await message.reply_text(
            "**__无法识别番号格式__**\n"
            "支持：`SSIS-405` / `ssis405` / `FC2-PPV-1234567` / "
            "`HEYZO-1234` / `092014_887`")
        return
    notice = await message.reply_text(f"🔍 **__正在搜索 {code} ...__**")
    missav_hosts = MISSAV_MIRRORS or list(_MISSAV_DEFAULT_MIRRORS)
    getav_hosts = GETAV_MIRRORS or list(_GETAV_DEFAULT_MIRRORS)
    try:
        results, err = await asyncio.to_thread(
            _search_both, code, tuple(missav_hosts), tuple(getav_hosts))
    except Exception as e:
        logger.exception("search crashed")
        results, err = None, f"**__搜索出错：{e}__**"
    if err:
        await _edit_or_reply(notice, message, err, code)
        return
    if not results:
        await _edit_or_reply(notice, message, f"❌ **__未找到与 {code} 相关的站内下载结果__**", code)
        return
    await _safe_delete(notice)
    await _send_search_card(message, code, results)


async def _send_search_card(message, code, results):
    global _SEARCH_PROMPT_SEQ
    _SEARCH_PROMPT_SEQ += 1
    token = f'{_SEARCH_PROMPT_SEQ:x}'
    prompt = {
        'token': token,
        'code': code,
        'results': results,
        'message': message,
        'created_at': time.time(),
        'card': None,
        'is_photo': False,
        'page': 0,
        'caption': (f"🔍 **{code}** 搜索结果 {len(results)} 条\n"
                    f"（{_GETAV_PROMPT_TTL // 60} 分钟内有效，/stop 可取消；"
                    "选中后可再选版本）"),
    }
    _SEARCH_PROMPTS[message.from_user.id] = prompt
    markup = _search_page_markup(token, results, 0, code)
    counts = {}
    for r in results:
        key = r.get("source", "missav")
        counts[key] = counts.get(key, 0) + 1
    src_line = " · ".join(f"{k} {v} 条" for k, v in counts.items())
    caption = (
        f"🔍 **{code}** 搜索结果 {len(results)} 条（{src_line}）\n"
        f"（{_GETAV_PROMPT_TTL // 60} 分钟内有效，/stop 可取消；"
        "选中后可再选版本）")
    caption += "\nLTXLib 为外部查询入口，未核验是否收录。"
    prompt["caption"] = caption
    card = None
    thumb = next((r["thumb"] for r in results if r["thumb"]), "")
    if thumb:
        try:
            # Telegram fetches the cover server-side; a CDN block just
            # degrades the card to the text-only variant below.
            card = await message.reply_photo(thumb, caption=caption,
                                             reply_markup=markup)
            prompt['is_photo'] = True
        except Exception as e:
            logger.info("search cover send failed (%s); using text card", e)
            card = None
    if card is None:
        card = await message.reply_text(caption, reply_markup=markup)
    prompt['card'] = card


async def _edit_search_card(prompt, text, markup=None):
    card = prompt.get("card")
    if card is None:
        return
    try:
        if prompt.get("is_photo"):
            await card.edit_caption(text, reply_markup=markup)
        else:
            await card.edit_text(text, reply_markup=markup)
    except Exception:
        pass  # 卡片编辑是尽力而为：失败不影响入队


async def _search_dl_route(prompt, uid, picked, want):
    """搜索下载路由：探测版本 → 版本卡片 / 入队（携带字幕开关状态）。

    终态（入队/版本卡片发出）后清除 _SEARCH_PROMPTS 现场。
    烧录询问由 dl 分支负责（询问期间 _SEARCH_PROMPTS 保留现场）。
    """
    source = picked.get("source")
    if source == "avsea":
        _SEARCH_PROMPTS.pop(uid, None)
        variants = await asyncio.to_thread(discover_avsea_variants, picked["href"])
        if len(variants) > 1:
            await _send_missav_card(prompt["message"], uid, picked["href"],
                                    want, variants)
            return
        await _enqueue_dl_tasks(uid, prompt["message"], [picked["href"]],
                                want_subtitle=want)
        return
    if source == "getav":
        data = prompt.get("_gav_data")
        if data is None:
            getav_hosts = GETAV_MIRRORS or list(_GETAV_DEFAULT_MIRRORS)
            try:
                data, _host = await asyncio.to_thread(
                    fetch_getav_movie, picked["href"], tuple(getav_hosts))
            except MissAVError as e:
                _SEARCH_PROMPTS.pop(uid, None)
                await prompt["message"].reply_text(f"**__getav 视频信息获取失败：{e}__**")
                return
        _SEARCH_PROMPTS.pop(uid, None)
        versions = list_getav_sources(data.get("videoSources") or [])
        if not versions:
            await prompt["message"].reply_text("当前影片没有可用播放源，请重新搜索。")
            return
        if len(versions) > 1:
            await _send_version_card(prompt["message"], uid, picked["href"],
                                     want, versions)
            return
        await _enqueue_dl_tasks(uid, prompt["message"], [picked["href"]],
                                want_subtitle=want)
        return
    # missav（含未知来源缺省）
    _SEARCH_PROMPTS.pop(uid, None)
    missav_hosts = MISSAV_MIRRORS or list(_MISSAV_DEFAULT_MIRRORS)
    variants = await discover_missav_variants(picked["href"], tuple(missav_hosts))
    if len(variants) > 1:
        await _send_missav_card(prompt["message"], uid, picked["href"],
                                want, variants)
        return
    # 唯一版本（或探测全挂时退化的当前页）：直接入队
    await _enqueue_dl_tasks(uid, prompt["message"], [picked["href"]],
                            want_subtitle=want)


async def _ask_search_burn(prompt, picked, detected):
    """检测到外挂字幕且用户未表态：询问是否烧录（内嵌）进视频。"""
    prompt["_awaiting_burn"] = detected
    soft = os.getenv("SUBTITLE_MODE", "burn").lower() == "soft"
    label = ("getav 官方中文字幕" if detected == "getav"
             else "HLS 外挂字幕轨")
    question = "是否封装为可选字幕轨" if soft else "是否烧录（内嵌）到视频"
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("封装软字幕并下载" if soft else "🔥 烧录字幕并下载",
                              callback_data=f"srchburn:{prompt['token']}:yes")],
        [InlineKeyboardButton("⬇️ 不烧录，直接下载",
                              callback_data=f"srchburn:{prompt['token']}:no")],
        [InlineKeyboardButton("↩️ 返回搜索结果",
                              callback_data=f"srchburn:{prompt['token']}:back")],
    ])
    await _edit_search_card(
        prompt,
        f"✅ 已选择：{picked['title'][:80]}\n"
        f"来源：{picked.get('source', 'missav')}\n"
        f"🎯 检测到外挂字幕（{label}），{question}？\n"
        "__（也可在预览网页确认原视频自带字幕情况）__",
        markup)


def _picked_action_markup(token, picked, want_subtitle=False):
    """选中结果后的操作卡片：预览（浏览器打开）/ 字幕开关 / 下载 / 返回。

    外挂字幕开关 = /dl 的 -sub 语义（missav HLS 字幕轨 / getav 官方 VTT
    烧录），avsea 仅使用本站 HLS 中文轨。
    """
    sub_label = "🔥 外挂字幕：开" if want_subtitle else "🔥 外挂字幕：关"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 预览网页", url=picked["href"])],
        [InlineKeyboardButton(sub_label, callback_data=f"srchact:{token}:sub"),
         InlineKeyboardButton("⬇️ 下载", callback_data=f"srchact:{token}:dl")],
        [InlineKeyboardButton("↩️ 返回搜索结果", callback_data=f"srchact:{token}:back")],
    ])


def _search_prompt_expired(prompt, token):
    return (prompt is None or prompt["token"] != token
            or time.time() - prompt["created_at"] > _GETAV_PROMPT_TTL)


@app.on_callback_query(filters.regex(r"^srch:([0-9a-f]+):(\d+)$"))
async def search_pick_callback(client, query):
    uid = query.from_user.id
    token, idx_s = query.matches[0].group(1), query.matches[0].group(2)
    prompt = _SEARCH_PROMPTS.get(uid)
    if _search_prompt_expired(prompt, token):
        try:
            await query.answer("搜索结果已过期，请重新搜索", show_alert=True)
        except Exception:
            pass
        return
    idx = int(idx_s)
    results = prompt["results"]
    if idx >= len(results):
        try:
            await query.answer("无效的结果，请重新搜索", show_alert=True)
        except Exception:
            pass
        return
    picked = results[idx]
    prompt.pop("_gav_data", None)
    prompt["picked"] = picked
    prompt.setdefault("want_subtitle", False)
    await _edit_search_card(
        prompt,
        f"✅ 已选择：{picked['title'][:80]}\n"
        f"来源：{picked.get('source', 'missav')}\n"
        f"页面标记：{picked.get('badges') or '待确认'}（以所选版本为准）\n"
        "选择操作：",
        _picked_action_markup(token, picked, prompt["want_subtitle"]))
    try:
        await query.answer()
    except Exception:
        pass
    return


@app.on_callback_query(filters.regex(r"^srchact:([0-9a-f]+):(dl|back|sub)$"))
async def search_action_callback(client, query):
    """选中结果后的操作：预览走 URL 按钮（无需回调）；dl 进下载流程；
    back 回到搜索结果卡片重选。"""
    uid = query.from_user.id
    token, action = query.matches[0].group(1), query.matches[0].group(2)
    prompt = _SEARCH_PROMPTS.get(uid)
    if _search_prompt_expired(prompt, token):
        try:
            await query.answer("搜索结果已过期，请重新搜索", show_alert=True)
        except Exception:
            pass
        return
    if action == "sub":
        prompt["want_subtitle"] = not prompt.get("want_subtitle", False)
        picked = prompt.get("picked")
        if picked:
            mode = "封装软字幕" if os.getenv("SUBTITLE_MODE", "burn").lower() == "soft" else "烧录"
            state = f"开（-sub {mode}）" if prompt["want_subtitle"] else "关"
            await _edit_search_card(
                prompt,
                f"✅ 已选择：{picked['title'][:80]}\n"
                f"来源：{picked.get('source', 'missav')}\n"
                f"外挂字幕：{state}\n选择操作：",
                _picked_action_markup(token, picked, prompt["want_subtitle"]))
        try:
            await query.answer()
        except Exception:
            pass
        return
    if action == "back":
        prompt.pop("picked", None)
        await _edit_search_card(
            prompt, prompt.get("caption", "🔍 搜索结果"),
            _search_page_markup(token, prompt["results"], prompt.get("page", 0), prompt["code"]))
        try:
            await query.answer()
        except Exception:
            pass
        return
    picked = prompt.get("picked")
    want_subtitle = prompt.get("want_subtitle", False)
    try:
        await query.answer()
    except Exception:
        pass
    if not picked:
        return
    await _edit_search_card(
        prompt,
        f"✅ 已选择：{picked['title'][:80]}\n"
        f"来源：{picked.get('source', 'missav')}\n⏳ 正在获取版本信息…",
    )

    # 外挂字幕检测（用户未用开关表态时）：命中则先询问是否烧录
    detected = None
    source = picked.get("source")
    if source == "getav":
        getav_hosts = GETAV_MIRRORS or list(_GETAV_DEFAULT_MIRRORS)
        try:
            data, _host = await asyncio.to_thread(
                fetch_getav_movie, picked["href"], tuple(getav_hosts))
        except MissAVError as e:
            _SEARCH_PROMPTS.pop(uid, None)
            await prompt["message"].reply_text(f"**__getav 视频信息获取失败：{e}__**")
            return
        prompt["_gav_data"] = data  # 询问回调恢复时免二次请求
        versions = list_getav_sources(data.get("videoSources") or [])
        if getav_has_zh_subtitle(data) and any("字幕" not in label for _, _, label in versions):
            detected = "getav"
    elif source != "avsea" and not want_subtitle and "中文字幕" not in picked.get("badges", ""):
        try:
            if await probe_missav_subtitle(picked["href"]):
                detected = "missav"
        except Exception:
            pass
    if detected and not want_subtitle:
        await _ask_search_burn(prompt, picked, detected)
        return
    await _search_dl_route(prompt, uid, picked, want_subtitle)


@app.on_callback_query(filters.regex(r"^srchburn:([0-9a-f]+):(yes|no|back)$"))
async def search_burn_callback(client, query):
    """烧录询问回调：yes/no 恢复下载路由；back 回搜索结果重选。"""
    uid = query.from_user.id
    token, choice = query.matches[0].group(1), query.matches[0].group(2)
    prompt = _SEARCH_PROMPTS.get(uid)
    if _search_prompt_expired(prompt, token) or not prompt.get("_awaiting_burn"):
        try:
            await query.answer("状态已过期，请重新搜索", show_alert=True)
        except Exception:
            pass
        return
    picked = prompt.get("picked")
    detected = prompt.get("_awaiting_burn")
    try:
        await query.answer()
    except Exception:
        pass
    if choice == "back":
        prompt.pop("_awaiting_burn", None)
        prompt.pop("picked", None)
        prompt.pop("_gav_data", None)
        await _edit_search_card(
            prompt, prompt.get("caption", "🔍 搜索结果"),
            _search_page_markup(token, prompt["results"], prompt.get("page", 0), prompt["code"]))
        return
    want = choice == "yes"
    prompt["want_subtitle"] = want
    prompt.pop("_awaiting_burn", None)
    await _edit_search_card(
        prompt,
        f"✅ 已选择：{picked['title'][:80]}\n"
        f"来源：{picked.get('source', 'missav')}\n"
        f"外挂字幕：{'🔥 烧录' if want else '不烧录'}\n⏳ 正在准备下载…",
    )
    await _search_dl_route(prompt, uid, picked, want)


@app.on_callback_query(filters.regex(r"^srchpage:([0-9a-f]+):(\d+)$"))
async def search_page_callback(client, query):
    uid = query.from_user.id
    token, page_s = query.matches[0].group(1), query.matches[0].group(2)
    prompt = _SEARCH_PROMPTS.get(uid)
    if _search_prompt_expired(prompt, token):
        try:
            await query.answer("搜索结果已过期，请重新搜索", show_alert=True)
        except Exception:
            pass
        return
    page = max(0, int(page_s))
    prompt["page"] = page
    try:
        await prompt["card"].edit_reply_markup(
            reply_markup=_search_page_markup(token, prompt["results"], page, prompt["code"]))
    except Exception:
        pass
    try:
        await query.answer()
    except Exception:
        pass


@app.on_message(filters.command("search"))
async def search_handler(client, message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.reply_text(
            "**用法：** `/search <番号>`，如 `/search SSIS-405`\n"
            "也可以直接发送番号文本（无需命令）。")
        return
    await start_missav_search(message, " ".join(parts[1:]))


async def route_code_search(message):
    """batch.py 纯文本路径：非 URL 的番号直接进搜索卡片流程。"""
    code = _normalize_video_code(getattr(message, "text", "") or "")
    if not code:
        return
    await start_missav_search(message, code)


def discard_search_prompts(uid=None):
    """Drop open search cards (/stop wiring + sweeper entry point)."""
    if uid is None:
        return len(_SEARCH_PROMPTS.clear() or _SEARCH_PROMPTS)
    return 1 if _SEARCH_PROMPTS.pop(uid, None) is not None else 0


async def _sweep_search_prompts(now=None):
    if now is None:
        now = time.time()
    for uid, prompt in list(_SEARCH_PROMPTS.items()):
        if now - prompt["created_at"] > _GETAV_PROMPT_TTL:
            _SEARCH_PROMPTS.pop(uid, None)


try:
    from plugins.tasks import register_sweep_hook
    register_sweep_hook(_sweep_search_prompts)
except Exception:
    pass  # test stubs may not expose the hook


async def run_dl(message, url, want_subtitle=False, task_id=None, source_url=None):
    """Site routing for a queued /dl task (yt-dlp / missav / getav)."""

    missav_hosts = MISSAV_MIRRORS or list(_MISSAV_DEFAULT_MIRRORS)
    getav_hosts = GETAV_MIRRORS or list(_GETAV_DEFAULT_MIRRORS)

    if is_getav_url(url, getav_hosts):
        await process_getav(message, url, getav_hosts, want_subtitle,
                            task_id=task_id, source_url=source_url)
    elif is_avsea_url(url):
        await process_avsea(message, url, task_id=task_id, want_subtitle=want_subtitle)
    elif is_missav_url(url, missav_hosts):
        await process_missav(message, url, missav_hosts, task_id=task_id,
                             want_subtitle=want_subtitle)
    elif _host_in(url, "instagram.com"):
        await process_video(message, url, INSTA_COOKIES, check_duration_and_size=False, task_id=task_id)
    elif _host_in(url, "youtube.com", "youtu.be"):
        await process_video(message, url, YT_COOKIES, check_duration_and_size=True, task_id=task_id)
    elif _host_in(url, *X_HOSTS):
        if want_subtitle:
            await message.reply_text("**__-sub 仅支持 getav/missav/avsea 视频页，X 视频忽略该参数__**")
        await process_twitter(message, url, task_id=task_id)
    else:
        if want_subtitle:
            await message.reply_text("**__-sub 仅支持 getav/missav/avsea 视频页，忽略该参数__**")
        await process_video(message, url, None, check_duration_and_size=False, task_id=task_id)

def build_ytdlp_caption(info, title, width=0, height=0, duration=0,
                        filesize=0, max_len=1024):
    """Caption for generic yt-dlp sites (xvideos & friends), mirroring the
    missav five-block skeleton with the metadata yt-dlp actually exposes:

        **title**\n\n<uploader | 1080p | 12:34 | 129 MB>\n\n标签：#tag #tag\n类别：#cat

    tags/categories become hashtags (deduped, capped at 10 each); blocks
    with no data are omitted; overlong captions trim hashtag tails then
    hard-truncate. Falls back to the legacy bold title when info is empty
    (identical to the pre-2026-09-04 behavior).
    """
    title = (title or "").strip()
    if not isinstance(info, dict):
        info = {}

    def pick_str(key):
        value = info.get(key)
        return str(value).strip() if isinstance(value, (str, int)) and str(value).strip() else ""

    uploader = pick_str("uploader") or pick_str("channel") or pick_str("uploader_id")
    res = f"{height}p" if height and height > 0 else ""
    if duration and duration > 0:
        mins, secs = divmod(int(duration), 60)
        hours, mins = divmod(mins, 60)
        dur = f"{hours}:{mins:02d}:{secs:02d}" if hours else f"{mins}:{secs:02d}"
    else:
        dur = ""
    size = f"{filesize / (1024 * 1024):.0f} MB" if filesize and filesize > 0 else ""

    info_bits = [b for b in (uploader, res, dur, size) if b]
    info_line = " | ".join(info_bits)

    def hashtags(key, cap=10):
        raw = info.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        seen, out = set(), []
        for item in raw[:50]:
            tag = _hashtag(str(item))
            if tag and tag.lower() not in seen:
                seen.add(tag.lower())
                out.append(tag)
            if len(out) >= cap:
                break
        return out

    from utils.versions import split_tags
    content, versions = split_tags(hashtags("tags") + hashtags("categories"))
    tags = ["#" + t for t in content[:10]]
    cats = ["#" + v for v in versions]

    blocks = []
    if title:
        blocks.append(f"**{title[:500]}**")
    if info_line:
        blocks.append(info_line)
    tag_lines = []
    if tags:
        tag_lines.append("标签：" + " ".join(tags))
    if cats:
        tag_lines.append("类别：" + " ".join(cats))
    if tag_lines:
        blocks.append("\n".join(tag_lines))
    if not blocks:
        return f"**{title[:500]}**" if title else ""

    rendered = "\n\n".join(blocks)
    # trim hashtag tails first, then hard-truncate
    while len(rendered) > max_len and tag_lines:
        for i in reversed(range(len(tag_lines))):
            parts = tag_lines[i].split(" ")
            if len(parts) > 2:
                tag_lines[i] = " ".join(parts[:-1])
                break
        else:
            break
        if tag_lines[-1] and len(tag_lines[-1].split(" ")) <= 1 and len(tag_lines) > 1:
            tag_lines.pop()
        blocks[-1] = "\n".join(tag_lines)
        rendered = "\n\n".join(blocks)
    return rendered[:max_len]


def _extract_x_status_id(url):
    if not url:
        return None
    normalized = url if "://" in url else "https://" + url.lstrip()
    match = X_STATUS_RE.search(normalized.replace("\\", "/"))
    return match.group("id") if match else None


def _write_x_cookie_file(cookies):
    if not cookies or not str(cookies).strip():
        return None
    with tempfile.NamedTemporaryFile(
        delete=False, mode="w", suffix=".txt", encoding="utf-8"
    ) as cookie_file:
        cookie_file.write(str(cookies))
        return cookie_file.name


def _download_x_info(url, ydl_opts):
    with _require_yt_dlp().YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(url, download=True)


def _x_is_video_entry(entry):
    if not isinstance(entry, dict):
        return False
    if str(entry.get("ext") or "").lower() in ("mp4", "m4v", "mov", "webm", "mkv"):
        return True
    if entry.get("vcodec") not in (None, "none"):
        return True
    for fmt in entry.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("vcodec") not in (None, "none"):
            return True
    return False


def _x_entries(info):
    if not isinstance(info, dict):
        return []
    raw_entries = info.get("entries")
    if raw_entries is None:
        return [info] if _x_is_video_entry(info) else []
    return [
        entry for entry in raw_entries
        if entry and _x_is_video_entry(entry)
    ]


def _x_thumbnail(info):
    if not isinstance(info, dict):
        return None
    thumbnail = info.get("thumbnail")
    if thumbnail:
        return thumbnail
    thumbnails = info.get("thumbnails") or []
    candidates = [
        item for item in thumbnails
        if isinstance(item, dict) and item.get("url")
    ]
    if not candidates:
        return None
    best = max(
        candidates,
        key=lambda item: (item.get("width") or 0) * (item.get("height") or 0),
    )
    return best.get("url")


def _x_entry_meta(parent, entry):
    meta = {key: value for key, value in parent.items() if key != "entries"}
    for key, value in entry.items():
        if value not in (None, [], {}, ""):
            meta[key] = value
    return meta


def _x_local_file(download_dir, tweet_key, entry):
    entry_id = str(entry.get("id") or "")
    pattern = (
        os.path.join(download_dir, f"x_{tweet_key}_{entry_id}.*")
        if entry_id else os.path.join(download_dir, f"x_{tweet_key}_*")
    )
    candidates = [
        path for path in glob.glob(pattern)
        if os.path.isfile(path)
        and os.path.splitext(path)[1].lower() in (".mp4", ".m4v", ".mov", ".webm", ".mkv")
    ]
    return candidates[0] if candidates else None


def _x_cookie_hint(error_text):
    if X_COOKIES and str(X_COOKIES).strip():
        return ""
    lowered = (error_text or "").lower()
    if any(word in lowered for word in ("login", "authentication", "cookie", "nsfw", "age-restricted")):
        return "\n\n该推文可能需要登录态：配置 X_COOKIES（浏览器导出的 Netscape 格式 Cookie）后重试。"
    return ""


async def process_twitter(message, url, task_id=None):
    """Download an X/Twitter post through yt-dlp.

    yt-dlp's Twitter extractor already handles public tweets, t.co short
    links, GIFs and multi-video posts.  It needs a logged-in cookie for
    sensitive posts and some protected accounts, so X_COOKIES is passed as
    a temporary cookie jar rather than a browser profile.  A tweet with
    several videos is a yt-dlp playlist; each entry is uploaded as its own
    video so Telegram's media-group ordering and duration rules cannot
    turn the result into one confusing, non-playable file.
    """
    logger.info("Received X link: %s", url)
    if task_id:
        download_dir = task_downloads_dir(task_id)
    else:
        download_dir = os.path.join(_WORKDIR, "downloads")
        os.makedirs(download_dir, exist_ok=True)

    tweet_key = _extract_x_status_id(url) or get_random_string(10)
    temp_cookie_path = _write_x_cookie_file(X_COOKIES)
    outtmpl = os.path.join(download_dir, f"x_{tweet_key}_%(id)s.%(ext)s")
    if X_MAX_HEIGHT:
        format_selector = f"best[height<={X_MAX_HEIGHT}]/best"
    else:
        format_selector = "best"
    ydl_opts = {
        "format": format_selector,
        "outtmpl": outtmpl,
        "merge_output_format": "mp4",
        "cookiefile": temp_cookie_path,
        "quiet": True,
        "no_warnings": True,
        "overwrites": True,
    }

    progress_message = None
    uploaded = 0
    try:
        progress_message = await message.reply_text("**__正在解析 X 视频...__**")
        _report_task(task_id, "X 视频解析中...")
        info = await asyncio.to_thread(_download_x_info, url, ydl_opts)
        entries = _x_entries(info)
        if not entries:
            await message.reply_text("**__这条推文没有可下载的视频（可能只有图片或已被删除）。__**")
            _task_result(task_id, "❌ 推文没有可下载的视频")
            return

        if len(entries) > 1:
            try:
                await progress_message.edit_text(
                    f"**__检测到 {len(entries)} 个视频，正在下载...__**"
                )
            except Exception:
                pass
        _report_task(task_id, f"X 视频下载完成，准备上传 {len(entries)} 个...")
        try:
            await progress_message.edit_text(
                f"**__X 视频已下载，开始上传（共 {len(entries)} 个）...__**"
            )
        except Exception:
            pass

        for index, entry in enumerate(entries, 1):
            local_file = _x_local_file(download_dir, tweet_key, entry)
            if not local_file:
                logger.warning("X video file missing for entry %s", entry.get("id"))
                continue
            meta = _x_entry_meta(info, entry)
            title = entry.get("title") or info.get("title") or f"X 视频 {index}"
            thumbnail_url = _x_thumbnail(entry) or _x_thumbnail(info)
            if len(entries) > 1:
                _report_task(task_id, f"X 上传中 {index}/{len(entries)}...")
            await _finalize_and_upload(
                message,
                local_file,
                title,
                thumbnail_url,
                progress_message if index == 1 else None,
                extra_meta=meta,
                task_id=task_id,
            )
            uploaded += 1

        if uploaded == 0:
            raise RuntimeError("下载完成后没有找到可上传的视频文件")
        if len(entries) > 1:
            _task_result(task_id, f"✅ X 视频上传完成（{uploaded}/{len(entries)} 个）")
    except Exception as error:
        logger.exception("X video download failed")
        hint = _x_cookie_hint(str(error))
        await message.reply_text(f"**__X 视频下载失败：{str(error)[:400]}{hint}__**")
        _task_result(task_id, f"❌ X 视频失败：{str(error)[:80]}")
    finally:
        await _safe_delete(progress_message)
        if temp_cookie_path and os.path.exists(temp_cookie_path):
            os.remove(temp_cookie_path)
        for leftover in glob.glob(os.path.join(download_dir, f"x_{tweet_key}_*")):
            if os.path.isfile(leftover):
                _remove_quiet(leftover)


async def _finalize_and_upload(message, download_path, title, thumbnail_url,
                               progress_message, extra_meta=None, task_id=None):
    """Probe metadata, resolve a thumbnail (download → screenshot fallback),
    then upload (splitting first when >2 GB).

    Owns and cleans its thumbnail/screenshot temp files; the caller owns
    ``download_path``.
    """
    chat_id = message.chat.id
    # Delivery routing (2026-09-04 xvideos incident): generic yt-dlp sites
    # used to upload straight to the requesting private chat, ignoring the
    # user's designated channel. Route through the same resolver the
    # missav/getav path uses: settings chat -> LOG_GROUP -> requesting chat,
    # channel targets served by the /setbot custom bot when available.
    target_chat, sender, reply_to_message_id = await _resolve_delivery(message)
    download_dir = os.path.dirname(download_path)
    extra = extra_meta or {}
    thumbnail_file = None
    thumbnail_path = None
    screenshot_file = None
    try:
        k = await get_video_metadata(download_path)
        duration = int(extra.get('duration') or 0) or k['duration']
        width = extra.get('width') or k['width']
        height = extra.get('height') or k['height']

        THUMB = None
        if thumbnail_url:
            thumbnail_path = os.path.join(download_dir, get_random_string() + ".jpg")
            thumbnail_file = await asyncio.to_thread(d_thumbnail, thumbnail_url, thumbnail_path)
            if thumbnail_file:
                logger.info(f"Thumbnail saved at: {thumbnail_file}")
            else:
                thumbnail_file = None

        if thumbnail_file:
            THUMB = thumbnail_file
        else:
            thumbnail_path = None
            async with screenshot_lock:
                previous_cwd = os.getcwd()
                try:
                    os.chdir(download_dir)
                    THUMB = await screenshot(download_path, duration, message.from_user.id)
                    if THUMB and not os.path.isabs(THUMB):
                        THUMB = os.path.join(download_dir, THUMB)
                finally:
                    os.chdir(previous_cwd)
            screenshot_file = THUMB

        # five-block caption from the page's own metadata (tags/categories
        # as hashtags); clamped internally to Telegram's 1024-char caption
        # limit so a hostile og:title cannot fail the upload post-download
        filesize = os.path.getsize(download_path) if os.path.exists(download_path) else 0
        caption = build_ytdlp_caption(
            extra, title, width=width, height=height,
            duration=duration, filesize=filesize,
        )
        # Telegram bot API single-file limit is 2 GB; larger files are split.
        SIZE = 2 * 1024 * 1024 * 1024
        if filesize > SIZE:
            prog = await app.send_message(chat_id, "**__开始上传...__**")
            _report_task(task_id, '上传中（>2GB 分片）...')
            await split_and_upload_file(
                sender, target_chat, download_path, caption,
                progress_client=app, progress_chat=chat_id,
                reply_to_message_id=reply_to_message_id,
            )
            await prog.delete()
            await _safe_delete(progress_message)
            _task_result(task_id, '✅ 上传完成（>2GB 分片）')
            return

        if os.path.exists(download_path):
            prog = await app.send_message(chat_id, "**__开始上传...__**")
            _report_task(task_id, '上传中...')
            if target_chat != chat_id:
                logger.info(
                    "site download delivering to target %s via %s",
                    target_chat, getattr(sender, 'name', sender))
            send_kwargs = {}
            if reply_to_message_id is not None:
                send_kwargs['reply_to_message_id'] = reply_to_message_id
            try:
                await sender.send_video(
                    target_chat,
                    video=download_path,
                    caption=caption,
                    duration=duration,
                    width=width,
                    height=height,
                    supports_streaming=True,
                    thumb=THUMB if THUMB else None,
                    progress=progress_bar,
                    progress_args=(UPLOAD_HEADER, prog, time.time(), download_path),
                    **send_kwargs,
                )
            except Exception:
                # A configured channel is an explicit destination. Do not turn
                # a permission failure into a private-chat delivery.
                if sender is app or target_chat == chat_id:
                    raise
                logger.warning(
                    "custom-bot channel delivery failed; retrying via main bot",
                    exc_info=True,
                )
                await app.send_video(
                    target_chat,
                    video=download_path,
                    caption=caption,
                    duration=duration,
                    width=width,
                    height=height,
                    supports_streaming=True,
                    thumb=THUMB if THUMB else None,
                    progress=progress_bar,
                    progress_args=(UPLOAD_HEADER, prog, time.time(), download_path),
                    **send_kwargs,
                )
            if prog:
                await prog.delete()
            _task_result(task_id, '✅ 上传完成')
        else:
            await message.reply_text("**__下载后未找到文件。出现了问题！__**")
            _task_result(task_id, '❌ 下载后未找到文件')
    finally:
        for temp_path in (thumbnail_file, screenshot_file):
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)


async def process_avsea(message, url, task_id=None, want_subtitle=False):
    """avsea.site 结果：线路提取后走通用 HLS 核心（复用 missav 队列语义）。"""
    await _process_hls_site(message, url, (AVSEA_HOST,), download_avsea, "avsea",
                            extra_dl_kwargs={"want_subtitle": want_subtitle}, task_id=task_id)


async def process_missav(message, url, hosts, task_id=None, want_subtitle=False):
    """Download a missav.ai video page via the dedicated HLS pipeline and
    upload it back through the shared finalize/upload tail.

    ``want_subtitle`` (``/dl -sub``) burns the page's HLS Chinese
    subtitle track (official getav VTT by code as fallback); default is
    a plain fast remux — same semantics as the getav flow."""
    extra = {"want_subtitle": True} if want_subtitle else None
    await _process_hls_site(message, url, hosts, download_missav, "missav",
                            extra_dl_kwargs=extra, task_id=task_id)


async def process_getav(message, url, hosts, want_subtitle=False, task_id=None,
                        source_url=None):
    """Same pipeline for getav.net: movie API -> HLS -> album upload.

    ``want_subtitle`` (``/dl -sub``) burns the site's Chinese VTT into
    the frame; default is a plain fast remux. ``source_url`` pins the
    version chosen on the /dl selection card (None = auto-best)."""
    extra = {"want_subtitle": want_subtitle} if want_subtitle else {}
    if source_url:
        extra["source_url"] = source_url
    await _process_hls_site(
        message, url, hosts, download_getav, "getav", task_id=task_id,
        extra_dl_kwargs=extra or None,
    )


async def _process_hls_site(message, url, hosts, downloader, site,
                            extra_dl_kwargs=None, task_id=None):
    logger.info(f"Received {site} link: {url}")
    sem = _get_missav_jobs_sem()
    if sem.locked():
        await message.reply_text(
            f"**__当前 {site} 下载任务已满（最多 {MISSAV_MAX_JOBS} 个），请稍后再试__**")
        _task_result(task_id, f'❌ {site} 下载任务已满，请稍后再试')
        return
    progress_message = await message.reply_text(f"**__开始下载 {site} 视频...__**")
    _report_task(task_id, f'{site} 下载中...')

    await sem.acquire()
    job_slot = {'sem': sem, 'released': False}
    try:
        await _run_hls_download(
            message, url, hosts, progress_message, downloader, site,
            extra_dl_kwargs or {}, task_id=task_id, job_slot=job_slot,
        )
    finally:
        # 慢车道在烧录阶段已提前释放过就不再补：双重 release 会把
        # 信号量撑到超过 MISSAV_MAX_JOBS。
        if not job_slot['released']:
            sem.release()


def _release_job_slot(job_slot):
    """慢车道（issue #20，规格 §7.2）：下载+合并完成、进入烧录阶段即
    释放 missav job 信号量。

    烧录在 utils.missav 的 BURN 信号量（BURN_CONCURRENCY，默认 1）上
    自行排队，完成后仍由同一协程继续上传——只是不再占用 job 槽，
    新的下载任务得以立刻进入，根治「-sub 任务空占槽、新请求被误拒」。
    """
    if not job_slot or job_slot.get('released'):
        return
    job_slot['released'] = True
    sem = job_slot.get('sem')
    if sem is not None:
        sem.release()


async def _run_hls_download(message, url, hosts, progress_message, downloader, site,
                            extra_dl_kwargs=None, task_id=None, job_slot=None):


    # Task-scoped scratch dir (plan §5.2): the whole download lives in
    # downloads/task_<id>/ and the worker's finally-rmtree removes the dir
    # even if this coroutine dies mid-upload.
    if task_id:
        download_dir = task_downloads_dir(task_id)
    else:
        download_dir = os.path.join(_WORKDIR, 'downloads')
        os.makedirs(download_dir, exist_ok=True)
    download_path = os.path.join(download_dir, f"{get_random_string()}.mp4")

    async def progress(done, total, stage):
        if stage == "mux":
            _report_task(task_id, "正在封装中文字幕轨…")
            return
        if stage == "burn":
            # 慢车道：下载+合并已完成，烧录改在独立 BURN 信号量上排队，
            # job 槽即刻让出（幂等，_burn_notified 只管一次文案提示）。
            _release_job_slot(job_slot)
            if not progress._burn_notified:
                progress._burn_notified = True
                _report_task(task_id, '烧录中文字幕中（约 30-60 分钟）...')
                try:
                    await progress_message.edit_text(
                        "**__下载完成，正在烧录中文字幕到画面（需完整重编码，约 30-60 分钟）...__**"
                    )
                except Exception:
                    pass
            return
        if stage != "segments" or total <= 0:
            return
        final = done >= total
        if not final and (time.time() - progress._last_edit) < PROGRESS_MIN_INTERVAL:
            return
        progress._last_edit = time.time()
        pct = int(done * 100 / total)
        _report_task(task_id, f'{site} 下载中 {pct}%（{done}/{total} 段）' if not final else f'{site} 下载完成，封装中...')
        try:
            await progress_message.edit_text(
                f"**__{site} 下载中 {pct}%（{done}/{total} 段）...__**"
            )
        except Exception:
            pass  # message deleted / flood-limited: progress display is best-effort

    progress._last_edit = 0.0
    progress._burn_notified = False
    cover_file = None

    try:
        info = await downloader(
            url,
            download_path,
            hosts=hosts,
            concurrency=MISSAV_SEGMENT_CONCURRENCY,
            progress=progress,
            task_id=task_id,
            **(extra_dl_kwargs or {}),
        )
        # issue #21 D4/D5 元数据补全（javbus 片商/发行日期 + 演员 CN/JP
        # 双名）：尽力而为，任何失败都不影响本次下载与投递。
        details = info.get('details') or {}
        try:
            await asyncio.to_thread(enrich_details, details, url)
            from utils.catalog import enrich_official
            await asyncio.to_thread(enrich_official, details)
        except Exception as enrich_err:
            logger.info("%s metadata enrichment skipped: %s", site, enrich_err)
        caption = build_caption(details) or f"**{info.get('title') or f'{site} 视频'}**"

        k = await get_video_metadata(download_path)
        duration, width, height = k['duration'], k['width'], k['height']
        cover_file = await _resolve_cover(
            url, info.get('thumbnail'), details, download_dir
        )

        await _safe_delete(progress_message)
        _report_task(task_id, f'{site} 下载完成，上传相册中...')
        target_chat, sender, reply_to_message_id = await _resolve_delivery(message)
        try:
            await _upload_missav_album(
                sender, target_chat, message.chat.id, download_path,
                cover_file, caption, duration, width, height,
                reply_to_message_id=reply_to_message_id,
            )
        except Exception as e:
            if sender is app or target_chat == message.chat.id:
                raise
            # The destination is explicit. Retry with the main bot, but never
            # hide a permission error by silently sending content back to DM.
            logger.warning("%s channel delivery failed (%s); retrying via main bot", site, e)
            try:
                await _upload_missav_album(
                    app, target_chat, message.chat.id, download_path,
                    cover_file, caption, duration, width, height,
                    reply_to_message_id=reply_to_message_id,
                )
            except Exception as e2:
                raise RuntimeError(
                    f"目标频道上传失败：{e2}。请确认机器人已加入目标频道/话题并发帖权限。"
                ) from e2
        note = '（字幕时间轴超出视频，已跳过）' if details.get('subtitle_skipped') else ''
        _task_result(task_id, f'✅ {site} 上传完成{note}')
    except MissAVError as e:
        logger.warning("%s download failed: %s", site, e)
        await _safe_delete(progress_message)
        await message.reply_text(f"**__{site} 下载失败：{e}__**")
        _task_result(task_id, f'❌ {site} 下载失败：{str(e)[:80]}')
    except Exception as e:
        logger.exception("%s download/upload failed.", site)
        await _safe_delete(progress_message)
        await message.reply_text(f"**__发生错误：{e}__**")
        _task_result(task_id, f'❌ 错误：{str(e)[:80]}')
    finally:
        for temp_path in (download_path, cover_file, cover_file and cover_file + ".thumb.jpg"):
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)


async def _resolve_cover(page, thumbnail, details, download_dir):
    from utils.posters import save_poster
    path = os.path.join(download_dir, get_random_string() + ".jpg")
    return await asyncio.to_thread(save_poster, page, thumbnail, details, path)


def _segment_times(total_bytes, total_duration, part_size, max_parts):
    """Keyframe-split points (seconds) targeting ``part_size`` per part.

    Byte-chunked MP4 "parts" are not playable videos: only one chunk can
    hold the moov atom and every chunk truncates mdat mid-GOP. ffmpeg's
    segment muxer instead cuts at keyframes with ``-c copy`` and gives
    every part a complete, self-contained MP4 (observed live 2026-08-15:
    blank 0-second parts). Split times derive from the mean bitrate so
    each part stays under the Telegram upload ceiling."""
    if total_duration <= 0 or total_bytes <= 0 or max_parts < 1:
        return []
    rate = total_bytes / total_duration          # bytes per second
    if rate <= 0:
        return []
    seg_seconds = part_size / rate
    n_parts = math.ceil(total_duration / seg_seconds)
    if n_parts > max_parts:
        seg_seconds = total_duration / max_parts
        n_parts = max_parts
    if n_parts <= 1:
        return []
    seg_seconds = max(seg_seconds, 1.0)          # never spam sub-second cuts
    return [round(seg_seconds * i, 3) for i in range(1, n_parts)]


async def _split_video_parts(video_path, duration, part_size=int(1.8 * 1024 * 1024 * 1024),
                             max_parts=9):
    """ffmpeg keyframe split into self-contained streamable MP4 parts.

    Every part gets its own moov atom (+faststart, moov before mdat →
    instant playback per Telegram streaming requirements) and starts at a
    keyframe with timestamps reset to 0, so Telegram shows it as a
    normal playable video with the correct duration. Parts land in
    _WORKDIR/tmp (never swept by the stale-download sweeper); the caller
    owns cleanup. Raises on ffmpeg failure or an oversize part."""
    size = os.path.getsize(video_path)
    times = _segment_times(size, duration, part_size, max_parts)
    if not times:
        raise RuntimeError(f"无法计算分片点（时长 {duration}s，大小 {size}），拒绝分片")

    base_dir = os.path.join(_WORKDIR, "tmp")
    os.makedirs(base_dir, exist_ok=True)
    part_dir = tempfile.mkdtemp(prefix="ytdl_split_", dir=base_dir)
    out_pattern = os.path.join(part_dir, "part%03d.mp4")
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", video_path,
            "-map", "0:v", "-map", "0:a?",
            *(["-map", "0:s?"] if os.getenv("SUBTITLE_MODE", "burn").lower() == "soft" else []),
            "-c", "copy",
            "-f", "segment",
            "-segment_times", ",".join(str(t) for t in times),
            "-reset_timestamps", "1",
            "-movflags", "+faststart",
            out_pattern,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 分片失败: {err.decode(errors='replace')[-300:]}")

        parts = sorted(
            os.path.join(part_dir, name)
            for name in os.listdir(part_dir) if name.startswith("part")
        )
        if len(parts) < 2:
            raise RuntimeError(f"ffmpeg 分片产出异常（{len(parts)} 段）")
        hard_cap = int(1.95 * 1024 * 1024 * 1024)
        oversize = [p for p in parts if os.path.getsize(p) > hard_cap]
        if oversize:
            raise RuntimeError(
                f"分片后仍有超 1.95GB 的段（{len(oversize)} 个，码率峰值过高），"
                "请降低 MISSAV 分片目标或改用更小 part_size 重试")
        touch_file(video_path)
        return parts
    except BaseException:
        shutil.rmtree(part_dir, ignore_errors=True)
        raise


def _build_album_group(cover_file, video_parts, caption, width, height):
    """Assemble the media-group items: cover photo first, then the video
    (or >2GB ffmpeg keyframe parts) as streamable videos. The caption
    rides the FIRST item — Telegram renders one caption for the whole
    album. ``video_parts`` is a list of ``(path, duration_seconds)``.

    duration/width/height must never be None: pyrofork serializes the
    video attribute duration as a TL Double and struct.pack('d', None)
    aborts the whole send with "required argument is not a float"
    (observed live 2026-08-15). Each part carries its OWN duration —
    ffmpeg segments are self-contained videos."""
    group = []
    if cover_file:
        group.append(InputMediaPhoto(cover_file, caption=caption))
    for i, (path, part_duration) in enumerate(video_parts):
        first = i == 0
        group.append(InputMediaVideo(
            path,
            caption=caption if first and not group else None,
            width=int(width) if first and width else 0,
            height=int(height) if first and height else 0,
            duration=int(part_duration) or 0,
            thumb=cover_file + ".thumb.jpg" if cover_file else None,
            supports_streaming=True,
        ))
    return group


async def _upload_missav_album(sender, dest_chat, notice_chat, video_path,
                               cover_file, caption, duration, width, height,
                               reply_to_message_id=None):
    """Deliver the missav result as ONE album (cover + video/parts).

    All progress notices go to ``notice_chat`` (the requesting chat);
    only the album itself lands in ``dest_chat``. >2GB videos are split
    by ffmpeg at keyframes into <2GB self-contained streamable parts so
    the whole result stays one media group of playable videos."""
    size = os.path.getsize(video_path)
    SIZE_LIMIT = 2 * 1024 * 1024 * 1024
    video_paths = None
    prog = None
    try:
        if size <= SIZE_LIMIT:
            video_paths = [video_path]
        else:
            notice = await app.send_message(
                notice_chat, "**__文件超过 2GB，ffmpeg 关键帧分片中...__**")
            try:
                video_paths = await _split_video_parts(video_path, duration)
            finally:
                await _safe_delete(notice)

        # each part is a standalone video: probe per-part duration so
        # Telegram shows real lengths (all parts share the same WxH)
        part_metas = []
        for path in video_paths:
            meta = await get_video_metadata(path)
            part_metas.append((path, meta.get("duration") or 0))

        group = _build_album_group(cover_file, part_metas, caption, width, height)
        prog = await app.send_message(
            notice_chat, f"**__开始上传相册（{len(group)} 项）...__**")
        target_kwargs = {}
        if reply_to_message_id is not None:
            target_kwargs["reply_to_message_id"] = reply_to_message_id
        if len(group) == 1 and not cover_file:
            await sender.send_video(
                dest_chat, video_path, caption=caption, supports_streaming=True,
                duration=int(part_metas[0][1]), width=int(width or 0), height=int(height or 0),
                progress=progress_bar,
                progress_args=(UPLOAD_HEADER, prog, time.time(), video_path),
                **target_kwargs)
            return
        try:
            await sender.send_media_group(
                dest_chat, group,
                progress=progress_bar,
                progress_args=(UPLOAD_HEADER, prog, time.time(), video_path),
                **target_kwargs,
            )
        except Exception as e:
            # media-group upload failed midway (flood/network): fall back to
            # item-by-item sends so the video still reaches the channel
            logger.warning("missav media group failed (%s); falling back to item sends", e)
            if cover_file:
                await sender.send_photo(
                    dest_chat, cover_file, caption=caption, **target_kwargs,
                )
            for i, (path, part_duration) in enumerate(part_metas):
                first = i == 0
                await sender.send_video(
                    dest_chat, path,
                    caption=caption if first and not cover_file else None,
                    thumb=cover_file + ".thumb.jpg" if cover_file else None,
                    duration=int(part_duration) or 0,
                    width=int(width) if first and width else 0,
                    height=int(height) if first and height else 0,
                    supports_streaming=True,
                    progress=progress_bar,
                    progress_args=(UPLOAD_HEADER, prog, time.time(), video_path),
                    **target_kwargs,
                )
    finally:
        if prog:
            await _safe_delete(prog)
        if video_paths and video_paths[0] != video_path:
            shutil.rmtree(os.path.dirname(video_paths[0]), ignore_errors=True)


async def _resolve_delivery(message):
    """Pick the delivery target/sender for site downloads (was missav-only):

    per-user settings chat -> LOG_GROUP -> the requesting chat. Channel
    targets are served by the user's /setbot bot when available (same
    membership rules as the fetch flow), else the main bot.

    Returns (chat_id, sender, reply_to_message_id); the reply ID preserves
    the optional topic suffix accepted by /settings.
    """
    try:
        from plugins.deliver import resolve_delivery
        from plugins.fetch import get_ubot
        from utils.func import get_user_settings

        settings = await get_user_settings(message.from_user.id) or {}
        tcid, rtmid, deliver_via_bot = await resolve_delivery(message.chat.id, settings)
        if deliver_via_bot and tcid != message.chat.id:
            ubot = None
            try:
                ubot = await get_ubot(message.from_user.id)
            except Exception as e:
                logger.info("get_ubot unavailable for missav delivery: %s", e)
            return tcid, (ubot or app), rtmid
        return tcid, app, rtmid
    except Exception as e:
        logger.exception("delivery target resolution failed")
        raise RuntimeError(
            f"投递目标无效：{e}。请用 /settings 重新设置频道 ID。"
        ) from e


async def _safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass


async def process_video(message, url, cookies, check_duration_and_size=False, task_id=None):
    logger.info(f"Received link: {url}")

    # Task-scoped scratch dir (plan §5.2): the whole download lives in
    # downloads/task_<id>/ and the worker's finally-rmtree removes the dir
    # even if this coroutine dies mid-upload.
    if task_id:
        download_dir = task_downloads_dir(task_id)
    else:
        download_dir = os.path.join(_WORKDIR, 'downloads')
        os.makedirs(download_dir, exist_ok=True)
    download_path = os.path.join(download_dir, f"{get_random_string()}.mp4")
    logger.info(f"Generated random download path: {download_path}")

    temp_cookie_path = None
    if cookies:
        with tempfile.NamedTemporaryFile(delete=False, mode='w', suffix='.txt') as temp_cookie_file:
            temp_cookie_file.write(cookies)
            temp_cookie_path = temp_cookie_file.name
        logger.info(f"Created temporary cookie file at: {temp_cookie_path}")

    ydl_opts = {
        'outtmpl': download_path,
        'format': 'best',
        'cookiefile': temp_cookie_path if temp_cookie_path else None,
        'writethumbnail': True,
        'verbose': True,
    }

    progress_message = await message.reply_text("**__开始下载...__**")
    _report_task(task_id, '下载中...')
    logger.info("Starting the download process...")
    try:
        info_dict = await fetch_video_info(url, ydl_opts, progress_message, check_duration_and_size)
        if not info_dict:
            _task_result(task_id, '❌ 已中止（时长/大小超限）')
            return

        await asyncio.to_thread(download_video, url, ydl_opts)
        await _finalize_and_upload(
            message,
            download_path,
            info_dict.get('title', '未命名视频'),
            info_dict.get('thumbnail', None),
            progress_message,
            extra_meta=info_dict,
            task_id=task_id,
        )
    except Exception as e:
        logger.exception("An error occurred during download or upload.")
        await message.reply_text(f"**__发生错误：{e}__**")
        _task_result(task_id, f'❌ 错误：{str(e)[:80]}')
    finally:
        cleanup_paths = {
            download_path,
            os.path.splitext(download_path)[0] + ".jpg",
            os.path.splitext(download_path)[0] + ".webp",
        }
        for output_path in cleanup_paths:
            if output_path and os.path.exists(output_path):
                os.remove(output_path)
        if temp_cookie_path and os.path.exists(temp_cookie_path):
            os.remove(temp_cookie_path)


async def split_and_upload_file(upload_client, upload_chat, file_path, caption,
                                progress_client=None, progress_chat=None,
                                reply_to_message_id=None):
    """Split >2GB files into playable parts and send each to upload_chat.

    ``upload_client`` may be the user's /setbot bot when the target is a
    channel; progress messages go to progress_chat (default: same chat) via
    progress_client so the user's private chat stays clean when delivering
    to a channel.
    """
    pclient = progress_client or upload_client
    pchat = progress_chat if progress_chat is not None else upload_chat
    if not os.path.exists(file_path):
        await pclient.send_message(pchat, "❌ 未找到文件！")
        return

    file_size = os.path.getsize(file_path)
    start = await pclient.send_message(pchat, f"ℹ️ 文件大小：{file_size / (1024 * 1024):.2f} MB")
    PART_SIZE = int(1.9 * 1024 * 1024 * 1024)
    CHUNK_SIZE = 8 * 1024 * 1024

    part_number = 0
    base_name, file_ext = os.path.splitext(file_path)
    async with aiofiles.open(file_path, mode="rb") as f:
        while True:
            part_file = f"{base_name}.part{str(part_number).zfill(3)}{file_ext}"
            bytes_written = 0
            try:
                async with aiofiles.open(part_file, mode="wb") as part_f:
                    while bytes_written < PART_SIZE:
                        chunk = await f.read(min(CHUNK_SIZE, PART_SIZE - bytes_written))
                        if not chunk:
                            break
                        await part_f.write(chunk)
                        bytes_written += len(chunk)

                if bytes_written == 0:
                    break

                edit = None
                try:
                    edit = await pclient.send_message(pchat, f"⬆️ 正在上传第 {part_number + 1} 部分...")
                    part_caption = f"{caption} \n\n**第 {part_number + 1} 部分：**"
                    await upload_client.send_document(
                        upload_chat, document=part_file, caption=part_caption,
                        reply_to_message_id=reply_to_message_id,
                        progress=progress_bar,
                        progress_args=(UPLOAD_HEADER, edit, time.time(), part_file)
                    )
                    # The source file outlives every part upload; keep its mtime
                    # fresh so the sweeper cannot delete it mid-split.
                    touch_file(file_path)
                finally:
                    if edit:
                        try:
                            await edit.delete()
                        except Exception:
                            logger.warning("Failed to delete part upload progress message", exc_info=True)
            finally:
                if os.path.exists(part_file):
                    os.remove(part_file)

            part_number += 1

    await start.delete()
    os.remove(file_path)


PROGRESS_BAR = ("{0}%\n已完成：{1} / {2}\n速度：{3}/秒\n预计剩余：{4}")

async def get_seconds(time_string: str) -> int:
    """
    Converts a time string (e.g., '5min', '2hour') into seconds.
    """
    def extract_value_and_unit(ts: str):
        value = ''.join(filter(str.isdigit, ts))
        unit = ts[len(value):].strip()
        return int(value) if value else 0, unit
    
    value, unit = extract_value_and_unit(time_string)
    time_units = {
        's': 1,
        'min': 60,
        'hour': 3600,
        'day': 86400,
        'month': 86400 * 30,
        'year': 86400 * 365
    }
    
    return value * time_units.get(unit, 0)

async def progress_bar(current: int, total: int, ud_type: str, message, start: float, fp=None):
    """
    Updates the progress bar for an ongoing process.
    """
    if fp:
        # Upload heartbeat: keep source mtime fresh against the stale-file sweeper.
        touch_file(fp)
    now = time.time()
    diff = now - start
    
    if round(diff % 10) == 0 or current == total:
        percentage = (current * 100) / total
        speed = current / diff if diff else 0
        elapsed_time = round(diff * 1000)
        time_to_completion = round((total - current) / speed) * 1000 if speed else 0
        estimated_total_time = elapsed_time + time_to_completion

        elapsed_time_str = TimeFormatter(elapsed_time)
        estimated_total_time_str = TimeFormatter(estimated_total_time)

        progress = "".join(["♦" for _ in range(math.floor(percentage / 10))]) + \
                   "".join(["◇" for _ in range(10 - math.floor(percentage / 10))])
        
        progress_text = progress + PROGRESS_BAR.format(
            round(percentage, 2),
            humanbytes(current),
            humanbytes(total),
            humanbytes(speed),
            estimated_total_time_str if estimated_total_time_str else "0 s"
        )
        try:
            await message.edit(text=f"{ud_type}\n{progress_text}")
        except:
            pass

def humanbytes(size: int) -> str:
    """
    Converts bytes into a human-readable format.
    """
    if not size:
        return ""
    
    power = 2**10
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    n = 0
    while size > power and n < len(units) - 1:
        size /= power
        n += 1
    
    return f"{round(size, 2)} {units[n]}"

def TimeFormatter(milliseconds: int) -> str:
    """
    Formats milliseconds into a human-readable duration.
    """
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    
    parts = []
    if days: parts.append(f"{days}d")
    if hours: parts.append(f"{hours}h")
    if minutes: parts.append(f"{minutes}m")
    if seconds: parts.append(f"{seconds}s")
    if milliseconds: parts.append(f"{milliseconds}ms")
    
    return ', '.join(parts)

def convert(seconds: int) -> str:
    """
    Converts seconds into HH:MM:SS format.
    """
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"
