import mimetypes
import math
import re
import asyncio
import time

async def get_client_msg(client, chat_id, msg_id):
    """Cache Telegram messages and coalesce simultaneous metadata requests."""
    key = (id(client), chat_id, int(msg_id))
    cached = CLIENT_MSG_CACHE.get(key)
    if cached is not None:
        return cached
    lock = CLIENT_MSG_LOCKS[key]
    async with lock:
        cached = CLIENT_MSG_CACHE.get(key)
        if cached is not None:
            return cached
        msg = await client.get_messages(chat_id, msg_id)
        if getattr(msg, "empty", True) or not (msg.document or msg.video or msg.audio):
            raise ValueError(f"Empty Message for client {getattr(client, 'name', 'Unknown')}")
        CLIENT_MSG_CACHE[key] = msg
        if len(CLIENT_MSG_CACHE) > CLIENT_MSG_CACHE_MAX:
            try:
                CLIENT_MSG_CACHE.pop(next(iter(CLIENT_MSG_CACHE)))
            except Exception:
                pass
        return msg

from collections import deque as _tg_deque
from pyrogram import raw as _tg_raw
from pyrogram.file_id import FileId as _TgFileId, FileType as _TgFileType
from pyrogram.session import Auth as _TgAuth, Session as _TgSession
from pyrogram.errors import AuthBytesInvalid as _TgAuthBytesInvalid, FloodWait as _TgFloodWait

_TG_MEDIA_SESSION_LOCKS = {}
_TG_FILE_LOC_CACHE = {}
_TG_FILE_LOC_CACHE_MAX = 4096


def _tg_session_alive(sess) -> bool:
    if sess is None:
        return False
    started = getattr(sess, "is_started", None)
    if started is not None:
        if callable(getattr(started, "is_set", None)):
            if not started.is_set():
                return False
        elif not started:
            return False
    if getattr(sess, "is_connected", True) is False:
        return False
    return True


async def _tg_safe_stop_session(sess):
    try:
        await sess.stop()
    except Exception:
        pass


async def _tg_get_media_session(client, dc_id: int):
    """Persistent DC media session cache (matches Telegram-Stremio ByteStreamer)."""
    if not getattr(client, "is_connected", False):
        await client.connect()

    sessions = getattr(client, "media_sessions", None)
    if sessions is None:
        sessions = {}
        client.media_sessions = sessions

    sess = sessions.get(dc_id)
    if _tg_session_alive(sess):
        return sess

    lock = _TG_MEDIA_SESSION_LOCKS.setdefault((id(client), dc_id), asyncio.Lock())
    async with lock:
        sess = sessions.get(dc_id)
        if _tg_session_alive(sess):
            return sess

        current_dc = await client.storage.dc_id()
        test_mode = await client.storage.test_mode()

        if dc_id != current_dc:
            auth_key = await _TgAuth(client, dc_id, test_mode).create()
            sess = _TgSession(client, dc_id, auth_key, test_mode, is_media=True)
            await sess.start()
            send_fn = getattr(sess, "send", None) or sess.invoke
            for _ in range(6):
                exported = await client.invoke(_tg_raw.functions.auth.ExportAuthorization(dc_id=dc_id))
                try:
                    await send_fn(
                        _tg_raw.functions.auth.ImportAuthorization(id=exported.id, bytes=exported.bytes)
                    )
                    break
                except _TgAuthBytesInvalid:
                    continue
            else:
                await _tg_safe_stop_session(sess)
                raise RuntimeError(f"Failed to import auth for DC {dc_id}")
        else:
            auth_key = await client.storage.auth_key()
            sess = _TgSession(client, dc_id, auth_key, test_mode, is_media=True)
            await sess.start()

        sessions[dc_id] = sess
        return sess


async def _tg_get_file_location(client, chat_id, msg_id, force_refresh: bool = False):
    """Cached (dc_id, InputFileLocation) per (client, chat_id, msg_id)."""
    key = (id(client), chat_id, int(msg_id))
    if not force_refresh:
        cached = _TG_FILE_LOC_CACHE.get(key)
        if cached is not None:
            return cached
    else:
        _TG_FILE_LOC_CACHE.pop(key, None)
        CLIENT_MSG_CACHE.pop(key, None)

    msg = await get_client_msg(client, chat_id, msg_id)
    media = (
        msg.document
        or msg.video
        or msg.audio
        or getattr(msg, "voice", None)
        or getattr(msg, "animation", None)
        or getattr(msg, "photo", None)
    )
    if not media:
        raise ValueError(f"Empty Message for client {getattr(client, 'name', 'Unknown')}")

    fid = _TgFileId.decode(media.file_id)
    if not fid:
        raise ValueError("Unable to decode FileId")

    if fid.file_type in (_TgFileType.PHOTO, _TgFileType.THUMBNAIL):
        loc = _tg_raw.types.InputPhotoFileLocation(
            id=fid.media_id,
            access_hash=fid.access_hash,
            file_reference=fid.file_reference,
            thumb_size=fid.thumbnail_size or "",
        )
    else:
        loc = _tg_raw.types.InputDocumentFileLocation(
            id=fid.media_id,
            access_hash=fid.access_hash,
            file_reference=fid.file_reference,
            thumb_size=fid.thumbnail_size or "",
        )

    res = (int(fid.dc_id), loc)
    _TG_FILE_LOC_CACHE[key] = res
    if len(_TG_FILE_LOC_CACHE) > _TG_FILE_LOC_CACHE_MAX:
        try:
            _TG_FILE_LOC_CACHE.pop(next(iter(_TG_FILE_LOC_CACHE)))
        except Exception:
            pass
    return res


async def _tg_raw_get_file(client, chat_id, msg_id, aligned_offset: int, chunk_limit: int, timeout_sec: float = 12.0) -> bytes:
    """Direct raw upload.GetFile RPC over a persistent DC media session."""
    refreshed = False
    override_dc = None

    for attempt in range(2):
        dc_id, loc = await _tg_get_file_location(client, chat_id, msg_id, force_refresh=refreshed)
        if override_dc is not None:
            dc_id = override_dc
        sess = await _tg_get_media_session(client, dc_id)
        send_fn = getattr(sess, "send", None) or sess.invoke
        try:
            r = await asyncio.wait_for(
                send_fn(
                    _tg_raw.functions.upload.GetFile(
                        location=loc,
                        offset=aligned_offset,
                        limit=chunk_limit,
                    )
                ),
                timeout=timeout_sec,
            )
            return getattr(r, "bytes", b"") or b""
        except _TgFloodWait as e:
            if e.value <= 4 and attempt == 0:
                await asyncio.sleep(e.value + 0.5)
                continue
            raise
        except Exception as e:
            err_u = str(e).upper()
            if "FILE_REFERENCE" in err_u and not refreshed:
                refreshed = True
                continue
            if "FILE_MIGRATE" in err_u:
                new_dc = getattr(e, "value", None)
                if not isinstance(new_dc, int):
                    m = re.search(r"FILE_MIGRATE_(\d+)", err_u)
                    new_dc = int(m.group(1)) if m else None
                if new_dc and attempt == 0:
                    override_dc = int(new_dc)
                    continue
            if any(x in err_u for x in ("AUTH_KEY", "CONNECTION", "BROKEN PIPE", "RESET BY PEER", "CLOSED", "EOF")):
                sessions = getattr(client, "media_sessions", None)
                if isinstance(sessions, dict) and sessions.get(dc_id) is sess:
                    sessions.pop(dc_id, None)
                asyncio.create_task(_tg_safe_stop_session(sess))
                if attempt == 0:
                    continue
            raise
    return b""


async def fetch_single_chunk(client, chat_id, msg_id, offset, limit):
    """Fetches [offset, offset + limit) via aligned raw upload.GetFile calls."""
    if limit <= 0:
        return b""
    part_start = int(offset)
    part_end = part_start + int(limit)

    if limit <= 65536 and (part_start // 65536) == ((part_end - 1) // 65536):
        chunk_sz = 65536
    elif limit <= 262144 and (part_start // 262144) == ((part_end - 1) // 262144):
        chunk_sz = 262144
    else:
        chunk_sz = 1048576

    aligned_off = (part_start // chunk_sz) * chunk_sz
    out = bytearray()

    while aligned_off < part_end:
        raw_bytes = await _tg_raw_get_file(client, chat_id, msg_id, aligned_off, chunk_sz, timeout_sec=15.0)
        if not raw_bytes:
            break
        s_start = max(0, part_start - aligned_off)
        s_end = min(len(raw_bytes), part_end - aligned_off)
        if s_end > s_start:
            out.extend(raw_bytes[s_start:s_end])
        if len(raw_bytes) < chunk_sz:
            break
        aligned_off += chunk_sz

    if not out:
        raise ValueError("EOF Reached or Empty Chunk")
    return bytes(out[:limit])


async def parallel_stream_generator(fallback_client, chat_id, msg_parts, start_byte, total_length, chunk_size=1 * 1024 * 1024, concurrency=None, valid_pool=None):
    """Aligned raw upload.GetFile pipelined generator with multi-bot striping & persistent DC sessions."""
    if total_length <= 0:
        return

    working_pool = []
    user_id = 0
    for uid, candidate in USER_CLIENTS.items():
        if candidate is fallback_client:
            user_id = uid
            break
    if not user_id and fallback_client is not None:
        for pool_dict in (USER_STREAM_BOTS, globals().get("USER_TASK_BOTS") or {}):
            for uid, bots in pool_dict.items():
                if fallback_client in bots:
                    user_id = uid
                    break
            if user_id:
                break

    if valid_pool:
        for c in valid_pool:
            try:
                if getattr(c, "is_connected", False) and c not in working_pool:
                    working_pool.append(c)
            except Exception:
                pass
    else:
        for c in list(USER_STREAM_BOTS.get(user_id, [])):
            try:
                if getattr(c, "is_connected", False) and c not in working_pool:
                    working_pool.append(c)
            except Exception:
                pass
        if fallback_client:
            try:
                if getattr(fallback_client, "is_connected", False) and fallback_client not in working_pool:
                    working_pool.append(fallback_client)
            except Exception:
                pass

    if not working_pool:
        working_pool = [fallback_client] if fallback_client else [app]

    # Match Telegram-Stremio: max 1 concurrent 1MB GetFile per bot (cap 6) to avoid socket stalls & FloodWait
    target_conc = max(1, len(working_pool))
    if concurrency is not None:
        target_conc = min(max(1, int(concurrency)), target_conc)
    max_parallel = min(6, target_conc)
    logger.info(f"⚡ [TG RAW] chat={chat_id} bots={len(working_pool)} parallel={max_parallel} bytes={total_length}")

    range_start = int(start_byte)
    range_end = range_start + int(total_length)
    units = []

    for part in msg_parts:
        p_start = int(part["start"])
        p_end = int(part["end"])
        if p_end <= range_start or p_start >= range_end:
            continue

        part_start = max(range_start, p_start) - p_start
        part_end = min(range_end, p_end) - p_start
        part_need = part_end - part_start
        if part_need <= 0:
            continue

        # Small aligned blocks for header/tail probes (instant FLAC/MKV start); 1MB for bulk
        if part_need <= 65536 and (part_start // 65536) == ((part_end - 1) // 65536):
            unit_sz = 65536
        elif part_need <= 262144 and (part_start // 262144) == ((part_end - 1) // 262144):
            unit_sz = 262144
        else:
            unit_sz = 1048576

        # Align ONCE to unit_sz boundary so ZIP/seek offsets never double-fetch 2MB per 1MB
        aligned_off = (part_start // unit_sz) * unit_sz
        while aligned_off < part_end:
            s_start = max(0, part_start - aligned_off)
            s_end = min(unit_sz, part_end - aligned_off)
            units.append((part, aligned_off, unit_sz, s_start, s_end))
            aligned_off += unit_sz

    if not units:
        return

    n_bots = len(working_pool)
    bot_inflight = [0] * n_bots
    bot_cooldown = [0.0] * n_bots
    access_err_tokens = ("CHANNEL_PRIVATE", "CHANNEL_INVALID", "PEER_ID_INVALID", "USER_NOT_PARTICIPANT")

    def _pick_bot(tried_set, tie_break):
        now = time.monotonic()
        candidates = [i for i in range(n_bots) if i not in tried_set] or list(range(n_bots))
        return min(
            candidates,
            key=lambda i: (1 if bot_cooldown[i] > now else 0, bot_inflight[i], (i + tie_break) % n_bots),
        )

    async def _fetch_unit(unit_idx, unit):
        part, aligned_off, unit_sz, s_start, s_end = unit
        tried = set()
        last_exc = None

        for attempt in range(max(3, n_bots * 2)):
            bot_idx = _pick_bot(tried, unit_idx + attempt)
            tried.add(bot_idx)
            client = working_pool[bot_idx]
            bot_inflight[bot_idx] += 1
            try:
                raw_bytes = await _tg_raw_get_file(
                    client, chat_id, part["msg_id"], aligned_off, unit_sz, timeout_sec=20.0
                )
                if not raw_bytes:
                    return unit_idx, b""
                return unit_idx, raw_bytes[s_start:min(len(raw_bytes), s_end)]
            except _TgFloodWait as fw:
                last_exc = fw
                logger.warning(f"⚠️ [TG RAW] FloodWait {fw.value}s on bot#{bot_idx} chat={chat_id}")
                bot_cooldown[bot_idx] = time.monotonic() + min(fw.value + 1.0, 60.0)
                if n_bots == 1 or attempt >= n_bots:
                    await asyncio.sleep(min(fw.value + 0.5, 15.0))
            except Exception as exc:
                last_exc = exc
                logger.warning(f"⚠️ [TG RAW] Chunk err on bot#{bot_idx} chat={chat_id}: {type(exc).__name__}: {exc}")
                bot_cooldown[bot_idx] = time.monotonic() + 3.0
                err_u = str(exc).upper()
                if n_bots > 1 and user_id and "_invalidate_tg_access" in globals() and any(t in err_u for t in access_err_tokens):
                    await _invalidate_tg_access(user_id, chat_id, part["msg_id"], client)
                if attempt >= n_bots:
                    await asyncio.sleep(min(0.5 * (attempt - n_bots + 1), 3.0))
            finally:
                bot_inflight[bot_idx] = max(0, bot_inflight[bot_idx] - 1)

        raise last_exc or RuntimeError("Telegram chunk fetch failed across all bots")

    # Fast path for single-chunk probes (instant TTFB without queue overhead)
    if len(units) == 1:
        _, data = await _fetch_unit(0, units[0])
        if data:
            yield data
        return

    # Decoupled FIRST_COMPLETED producer + bounded asyncio.Queue (matches Telegram-Stremio without OOM risk)
    total_units = len(units)
    max_in_memory = max_parallel + 4
    q = asyncio.Queue(maxsize=4)
    scheduled = {}
    results_buffer = {}
    next_to_schedule = 0
    next_to_put = 0

    def _schedule_more():
        nonlocal next_to_schedule
        while (
            next_to_schedule < total_units
            and len(scheduled) < max_parallel
            and (len(scheduled) + len(results_buffer)) < max_in_memory
        ):
            seq = next_to_schedule
            next_to_schedule += 1
            scheduled[seq] = asyncio.create_task(_fetch_unit(seq, units[seq]))

    async def _producer():
        nonlocal next_to_put
        try:
            _schedule_more()
            while next_to_put < total_units:
                if not scheduled:
                    _schedule_more()
                    if not scheduled:
                        break
                done, _ = await asyncio.wait(scheduled.values(), return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    seq_idx, chunk_bytes = t.result()
                    scheduled.pop(seq_idx, None)
                    results_buffer[seq_idx] = chunk_bytes
                while next_to_put in results_buffer:
                    chunk_bytes = results_buffer.pop(next_to_put)
                    next_to_put += 1
                    if not chunk_bytes:
                        next_to_put = total_units
                        break
                    await q.put((chunk_bytes, None))
                _schedule_more()
            await q.put((None, None))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            while q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            await q.put((None, exc))
        finally:
            for t in scheduled.values():
                if not t.done():
                    t.cancel()
            scheduled.clear()
            results_buffer.clear()

    producer_task = asyncio.create_task(_producer())
    try:
        while True:
            chunk_bytes, err = await q.get()
            if err is not None:
                raise err
            if chunk_bytes is None:
                break
            yield chunk_bytes
    finally:
        if not producer_task.done():
            producer_task.cancel()
            try:
                await producer_task
            except (asyncio.CancelledError, Exception):
                pass

async def _api_tg_stream_handler(request):
    """High-speed Telegram Range proxy with multi-bot routing, user fallback, split files and ZIP extraction."""
    try:
        user_id = int(request.query.get("user_id", 0))
    except Exception:
        user_id = 0

    link = request.query.get("link")
    logger.info(f"🌐 [TG STREAM] Native Byte-Range Request | User: {user_id} | Link: {str(link)[:60]}...")
    msg_range = None
    if link:
        parsed = _parse_source_link(link)
        chat_id = parsed.get("chat_id")
        msg_id = parsed.get("msg_id")
        msg_range = parsed.get("msg_range")
    else:
        chat_id = request.query.get("chat_id")
        msg_id = request.query.get("msg_id")
        range_spec = request.query.get("range", "")
        if range_spec:
            rm = re.match(r"^(\d+)-(\d+)$", range_spec)
            if rm: msg_range = (int(rm.group(1)), int(rm.group(2)))

    if chat_id is None or msg_id is None:
        return web.Response(status=400, text="Missing chat_id/msg_id or link")

    msg_id = int(msg_id)
    chat_id = int(chat_id) if str(chat_id).lstrip('-').isdigit() else chat_id

    response = None
    temp_client = None
    try:
        working_pool, using_user_session = await _get_working_tg_pool(user_id, chat_id, msg_id)
        if not working_pool:
            return web.Response(status=403, text="Telegram file is not accessible")
        primary_client = working_pool[0]

        msg = await get_client_msg(primary_client, chat_id, msg_id)
        media = msg.document or msg.video or msg.audio
        if not media:
            return web.Response(status=404)

        filename = str(getattr(media, "file_name", "") or "").lower()
        mime_type = getattr(media, "mime_type", "application/octet-stream") or "application/octet-stream"

        parts_map = []
        global_offset = 0

        # 🟢 FIX: Fetch all msg_range parts concurrently instead of sequentially!
        if msg_range:
            start_id, end_id = msg_range[0], msg_range[1]
            mids = list(range(start_id, end_id + 1))
            fetched = await asyncio.gather(
                *(get_client_msg(primary_client, chat_id, mid) for mid in mids),
                return_exceptions=True,
            )
            for m in fetched:
                if isinstance(m, Exception) or m is None:
                    continue
                doc = m.document or m.video or m.audio
                if doc:
                    psz = int(doc.file_size or 0)
                    if psz > 0:
                        parts_map.append({"msg_id": m.id, "start": global_offset, "end": global_offset + psz, "size": psz})
                        global_offset += psz
        else:
            match = re.search(r'\.(\d{2,3})$', filename)
            if match and int(match.group(1)) == 1:
                current_id = msg_id
                while True:
                    try:
                        m = await get_client_msg(primary_client, chat_id, current_id)
                        doc = m.document or m.video
                        if not doc:
                            break
                        psz = int(doc.file_size or 0)
                        parts_map.append({"msg_id": m.id, "start": global_offset, "end": global_offset + psz, "size": psz})
                        global_offset += psz
                        current_id += 1
                        next_m = await get_client_msg(primary_client, chat_id, current_id)
                        next_doc = next_m.document or next_m.video
                        if not next_doc or not re.search(r'\.\d{2,3}$', next_doc.file_name or ""):
                            break
                    except Exception:
                        break
            else:
                part_size = int(getattr(media, "file_size", 0) or 0)
                if part_size <= 0:
                    return web.Response(status=502, text="Telegram media has no usable file size")
                # 🟢 FIX: Restored the missing "msg_id" string literal!
                parts_map.append({"msg_id": msg_id, "start": 0, "end": part_size, "size": part_size})
                global_offset = part_size
        if not parts_map:
            return web.Response(status=404, text="No readable media parts")

        virtual_size = global_offset
        virtual_data_offset = 0
        zip_method = 0
        zip_comp_size = 0
        zip_uncomp_size = 0
        zip_idx = request.query.get("zip_idx", "")
        
        # 🟢 FIX: Trigger your virtual concatenator perfectly for .zip AND .zip.001
        is_zip = bool(re.search(r'\.zip(\.\d{3})?$', filename.lower()))
        if is_zip:
            async def zip_read(off, length):
                buf = bytearray()
                async for chunk in parallel_stream_generator(primary_client, chat_id, parts_map, off, length, valid_pool=working_pool):
                    buf.extend(chunk)
                    if len(buf) >= length:
                        break
                return bytes(buf[:length])

            try:
                # 🟢 FAST MAGIC NUMBER CHECK: Prevent 30-second timeouts on fake ZIPs!
                # If an uploader renamed an MKV to .zip.001 to bypass copyright, this detects it instantly.
                magic_bytes = await zip_read(0, 4)
                
                # 'PK' is the universal standard header for actual ZIP files
                if magic_bytes.startswith(b'PK'):
                    playlist = await get_zip_playlist(zip_read, virtual_size)
                    if playlist:
                        target_entry = playlist[0]
                        if zip_idx.isdigit():
                            for track in playlist:
                                if track["original_index"] == int(zip_idx):
                                    target_entry = track
                                    break
                        zip_method = int(target_entry.get("method", 0) or 0)
                        entry = await resolve_specific_zip_entry(zip_read, target_entry)
                        if entry:
                            # 🟢 CRITICAL SPEED FIX: Narrow scope to specific track bytes
                            zip_comp_size = int(entry.get("comp_size") or 0)
                            zip_uncomp_size = int(entry.get("size") or zip_comp_size)
                            virtual_size = zip_uncomp_size if zip_method == 8 else zip_comp_size
                            virtual_data_offset = entry["data_offset"]
                            mime_type = mimetypes.guess_type(entry["name"])[0] or "application/octet-stream"
                            
                            # FORCE WEB-COMPATIBLE MIME TYPES
                            if entry["name"].lower().endswith('.mp3'): mime_type = "audio/mpeg"
                            elif entry["name"].lower().endswith(('.m4a', '.aac')): mime_type = "audio/mp4"
                            elif entry["name"].lower().endswith('.flac'): mime_type = "audio/flac"
                            elif entry["name"].lower().endswith('.ogg'): mime_type = "audio/ogg"
                            
                            filename = entry["name"]
                else:
                    logger.info("🎬 Fake ZIP detected (MKV/MP4 renamed to .zip.001). Bypassing ZIP Engine...")
                    mime_type = "video/x-matroska" # 🟢 FIX: Force MKV so FFprobe reads it!
                    
            except Exception as e:
                # 🟢 CATCH TIMEOUTS & BAD ZIPS: If Telegram rejects the ZIP probe, fallback gracefully!
                logger.warning(f"ZIP probe failed (Fallback to raw stream): {e}")

        # 🟢 FIX: Force MKV mime type ONLY for split ZIPs or split Videos. Protects Audio splits!
        if bool(re.search(r'\.(zip|mkv|mp4|avi|ts|m4v|mov|wmv|webm|flv|m2ts|mpg|mpeg)\.\d{2,3}$', filename.lower())):
            mime_type = "video/x-matroska"

        if virtual_size <= 0:
            return web.Response(status=502, text="Invalid virtual media size")

        range_header = request.headers.get("Range", "")
        start_byte = 0
        end_byte = virtual_size - 1
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if match:
                first, last = match.group(1), match.group(2)
                if first:
                    start_byte = int(first)
                    if last:
                        end_byte = min(int(last), virtual_size - 1)
                elif last:
                    suffix_len = int(last)
                    if suffix_len > 0:
                        start_byte = max(0, virtual_size - suffix_len)
                        end_byte = virtual_size - 1

        if start_byte < 0 or start_byte >= virtual_size or end_byte < start_byte:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{virtual_size}"})

        chunk_len = end_byte - start_byte + 1
        
        if "GLOBAL_STREAM_TASKS" not in globals():
            global GLOBAL_STREAM_TASKS
            GLOBAL_STREAM_TASKS = {}
            
        # 🟢 FIX: Make the lock key unique with a UUID so simultaneous parallel requests 
        # from VLC or FFmpeg don't aggressively cancel each other out, 
        # while still allowing the Web UI "Stop" button to kill them cleanly!
        import uuid
        client_ip = request.remote or "unknown_ip"
        lock_key = f"{user_id}_{chat_id}_{msg_id}_{client_ip}_{uuid.uuid4().hex}"
        
        GLOBAL_STREAM_TASKS[lock_key] = asyncio.current_task()

        is_large_deflate = (zip_method == 8 and virtual_size > 8 * 1024 * 1024)
        headers = {
            "Accept-Ranges": "none" if is_large_deflate else "bytes",
            "Content-Length": str(chunk_len),
            "Content-Type": mime_type,
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type",
            "Cache-Control": "no-store",
        }
        if range_header:
            headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{virtual_size}"

        if request.method == "HEAD":
            return web.Response(status=206 if range_header else 200, headers=headers)

        # Offload external player / browser TG streams (single, .001 splits, fake-ZIP splits, STORED & DEFLATE ZIPs)
        is_loopback = (
            request.remote in {"127.0.0.1", "::1"}
            or request.headers.get("X-Internal-Loopback") == "true"
        )
        if not is_loopback and request.query.get("no_worker") != "1":
            wp = globals().get("WORKER_POOL") or getattr(__import__("builtins"), "WORKER_POOL", None)
            if wp is not None:
                try:
                    worker_url = wp.build_tg_stream_url(
                        chat_id=chat_id,
                        message_id=msg_id,
                        file_size=virtual_size,
                        filename=filename or f"tg_{msg_id}",
                        mime=mime_type,
                        feature="stremio",
                        count_dispatch=(not range_header or start_byte == 0),
                        parts=parts_map if len(parts_map) > 1 else None,
                        inner_offset=virtual_data_offset,
                        compression_method=zip_method,
                        comp_size=zip_comp_size,
                    )
                    if worker_url:
                        return web.Response(
                            status=302,
                            headers={
                                "Location": worker_url,
                                "Access-Control-Allow-Origin": "*",
                                "Cache-Control": "no-store",
                            },
                        )
                except Exception as exc:
                    logger.debug(f"[TG STREAM] Worker offload fallback: {exc}")

        import aiohttp
        import zlib
        response = web.StreamResponse(status=206 if range_header else 200, headers=headers)

        if zip_method == 8 and zip_comp_size > 0:
            async def _deflate_gen():
                decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                to_skip = max(0, int(start_byte))
                rem = int(chunk_len)
                raw_gen = parallel_stream_generator(primary_client, chat_id, parts_map, virtual_data_offset, zip_comp_size, valid_pool=working_pool)
                try:
                    async for c_chunk in raw_gen:
                        if rem <= 0:
                            break
                        out = await asyncio.to_thread(decomp.decompress, c_chunk, 512 * 1024)
                        while out:
                            if to_skip > 0:
                                if len(out) <= to_skip:
                                    to_skip -= len(out)
                                    out = b""
                                else:
                                    out = out[to_skip:]
                                    to_skip = 0
                            if out:
                                if len(out) > rem:
                                    out = out[:rem]
                                yield out
                                rem -= len(out)
                                if rem <= 0:
                                    break
                            if decomp.unconsumed_tail and rem > 0:
                                out = await asyncio.to_thread(decomp.decompress, decomp.unconsumed_tail, 512 * 1024)
                            else:
                                break
                        if decomp.eof and not decomp.unconsumed_tail:
                            break
                    if rem > 0:
                        tail = await asyncio.to_thread(decomp.flush)
                        if tail:
                            if to_skip > 0:
                                tail = tail[to_skip:]
                            if tail:
                                yield tail[:rem]
                finally:
                    if hasattr(raw_gen, "aclose"):
                        try:
                            await asyncio.wait_for(raw_gen.aclose(), timeout=1.0)
                        except Exception:
                            pass
            gen = _deflate_gen()
        else:
            adjusted_start = start_byte + virtual_data_offset
            gen = parallel_stream_generator(primary_client, chat_id, parts_map, adjusted_start, chunk_len, valid_pool=working_pool)

        sid = _track_stream(request, filename, user_id)
        try:
            await response.prepare(request)
            async for chunk in gen:
                if request.transport is None or request.transport.is_closing():
                    break
                await response.write(chunk)
            await response.write_eof()
        except (ConnectionResetError, asyncio.CancelledError, aiohttp.client_exceptions.ClientConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass # Normal browser disconnects ignored
        except Exception as exc:
            if "Connection closed" not in str(exc) and "BrokenPipeError" not in str(exc):
                logger.debug(f"Telegram stream disconnect/error: {exc}")
        finally:
            GLOBAL_STREAM_TASKS.pop(lock_key, None)
            _untrack_stream(sid)
            if hasattr(gen, 'aclose'):
                try:
                    await asyncio.wait_for(gen.aclose(), timeout=1.0)
                except Exception:
                    pass
            
        if not response.prepared:
            return web.Response(status=499, text="Client Closed Request")
        return response

    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception(f"Telegram stream failed: {exc}")
        if response is None or not getattr(response, 'prepared', False):
            return web.Response(status=502, text="Telegram stream failed")
        return response
    finally:
        if temp_client is not None:
            try:
                await temp_client.disconnect()
            except Exception:
                pass

SUBTITLE_CACHE = {}
SUBTITLE_CACHE_TTL = 3600
SUBTITLE_LOCKS = defaultdict(asyncio.Lock)

async def _api_subtitles_handler(request):
    """Extract embedded subtitle once, cache the WebVTT, and serve it fast thereafter."""
    try:
        user_id = int(request.query.get("user_id", 0))
    except Exception:
        user_id = 0
    link = request.query.get("link", "").strip()
    
    # 🟢 CRITICAL FIX: Accept both 'sub_idx' and 'index' to ensure compatibility with all Javascript fetchers
    sub_idx = request.query.get("sub_idx", request.query.get("index", "0")).strip()
    
    zip_idx = request.query.get("zip_idx", "").strip()
    if not link or not sub_idx:
        return web.Response(status=400, text="Invalid Link or Subtitle Index")

    is_tg = _is_tg_link(link)
    logger.info(f"📝 [SUBTITLES] Extract Request | User: {user_id} | Is TG: {is_tg} | Sub_Idx: {sub_idx} | Link: {link[:60]}...")

    # 🟢 FIX: Include zip_idx in the cache key so different tracks in an album don't overwrite each other!
    cache_key = f"{user_id}:{link}:{sub_idx}:{zip_idx}"
    now = time.time()
    cached = SUBTITLE_CACHE.get(cache_key)
    if cached and cached[1] > now:
        body = cached[0]
        return web.Response(body=body, status=200, headers={
            "Content-Type": "text/vtt; charset=utf-8",
            "Content-Length": str(len(body)),
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        })

    actual_url = link
    if is_tg:
        parsed = _parse_source_link(link)
        chat_id = parsed.get("chat_id")
        msg_id = parsed.get("msg_id")
        msg_range = parsed.get("msg_range") # 🟢 Extract range
        if chat_id is None or msg_id is None:
            return web.Response(status=400, text="Invalid Telegram link")
        actual_url = f"http://127.0.0.1:{PORT}/api/tg_stream?user_id={user_id}&chat_id={chat_id}&msg_id={msg_id}"
        if msg_range:
            actual_url += f"&range={msg_range[0]}-{msg_range[1]}" 
        if zip_idx:
            actual_url += f"&zip_idx={zip_idx}" 
    else:
        # 🟢 CRITICAL FIX: Route FFmpeg through internal proxy so subtitle extraction doesn't stall on CDNs
        from urllib.parse import quote
        if zip_idx:
            actual_url = f"http://127.0.0.1:{PORT}/api/direct_stream?user_id={user_id}&url={quote(link, safe='')}&zip_idx={zip_idx}"
        else:
            actual_url = f"http://127.0.0.1:{PORT}/api/direct_stream?user_id={user_id}&url={quote(link, safe='')}"

    # 🟢 FIX: Extract Embedded Metadata Lyrics directly using Bulletproof JSON!
    if sub_idx == "metadata_lyrics":
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format_tags:stream_tags",
            "-of", "json",
            actual_url
        ]
            
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            stdout, _ = await proc.communicate()
            import json
            
            try:
                data = json.loads(stdout.decode('utf-8', errors='ignore') or '{}')
            except Exception:
                data = {}
                
            raw_text = ""
            
            # Combine format tags (Container) and stream tags (Audio Track)
            tags = data.get("format", {}).get("tags", {})
            for stream in data.get("streams", []):
                tags.update(stream.get("tags", {}))
                
            # Scan all keys to find standard and non-standard Lyrics identifiers
            for key, val in tags.items():
                k_upper = key.upper()
                if "LYRIC" in k_upper or k_upper in ["SYLT", "USLT", "UNSYNCEDLYRICS"]:
                    raw_text += str(val) + "\n"
            
            # Decode literal string newlines correctly
            raw_text = raw_text.replace('\\r\\n', '\n').replace('\\n', '\n')
            body = raw_text.encode('utf-8')
            
            if not body.strip():
                return web.Response(status=404, text="No lyrics found")
                
            SUBTITLE_CACHE[cache_key] = (bytes(body), time.time() + SUBTITLE_CACHE_TTL)
            return web.Response(body=body, status=200, headers={
                "Content-Type": "text/vtt; charset=utf-8",
                "Content-Length": str(len(body)),
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "public, max-age=3600",
            })
        except Exception as exc:
            return web.Response(status=502, text=str(exc))

    import sys
    
    # 🟢 FIX 1: Set 15MB probesize so files with 40+ tracks (like your 44-stream MKV) are completely indexed
    start_time = request.query.get("start", None)

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36", 
        "-rw_timeout", "60000000", 
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        "-seekable", "1", "-multiple_requests", "1",
        "-probesize", "2000000", "-analyzeduration", "2000000",
    ]

    # 🟢 CRITICAL SPEED FIX: Jump directly to the requested timestamp to prevent downloading gigabytes of MKV data!

    if start_time:
        try:
            start_f = max(0.0, float(start_time))
            if start_f > 0:
                cmd += ["-ss", f"{start_f:.3f}"]
        except Exception:
            pass

    cmd += [
        "-i", actual_url,
        "-map", f"0:{sub_idx}",
        "-vn", "-an",
        "-c:s", "webvtt",
        "-f", "webvtt",
        "pipe:1"
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL
        )
        
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/vtt; charset=utf-8",
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
                "Transfer-Encoding": "chunked"
            }
        )
        await response.prepare(request)

        buffer = bytearray()
        
        try:
            # Feed the Javascript frontend chunks instantly as FFmpeg parses them
            while True:
                chunk = await proc.stdout.read(8192)
                if not chunk:
                    break
                await response.write(chunk)
                buffer.extend(chunk)
                
            await response.write_eof()
            await proc.wait()
            
        except (ConnectionResetError, ConnectionAbortedError, asyncio.CancelledError):
            # 🟢 FIX: Normal disconnect when user closes the web player. Kill silently.
            logger.info(f"🛑 [SUBTITLES] Stream aborted by client (Track #{sub_idx})")
            try: proc.kill() 
            except: pass
            return response
        except Exception as e:
            if "closing transport" in str(e).lower() or "broken pipe" in str(e).lower():
                logger.info(f"🛑 [SUBTITLES] Client disconnected early (Track #{sub_idx})")
                try: proc.kill() 
                except: pass
                return response
            raise e

        # Catch if the track was empty or failed
        if proc.returncode != 0 and not buffer:
            logger.error(f"❌ [SUBTITLES STATUS] Track #{sub_idx} | Loaded: NO | Error: Empty stream")
            return response

        logger.info(f"✅ [SUBTITLES STATUS] Track #{sub_idx} | Loaded: YES | Bytes: {len(buffer)} | Status: STREAMED LIVE")

        # Save the fully collected buffer to RAM so rewinds and replays are instant
        if buffer:
            SUBTITLE_CACHE[cache_key] = (bytes(buffer), time.time() + SUBTITLE_CACHE_TTL)
            if len(SUBTITLE_CACHE) > 128:
                oldest = min(SUBTITLE_CACHE.items(), key=lambda kv: kv[1][1])[0]
                SUBTITLE_CACHE.pop(oldest, None)
                
        return response
        
    except Exception as exc:
        try: proc.kill()
        except: pass
        logger.error(f"❌ [SUBTITLES STATUS] Track #{sub_idx} | Loaded: NO | Exception: {exc}")
        return web.Response(status=502, text=str(exc))
