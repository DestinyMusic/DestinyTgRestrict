# ==============================================================================
# --- DATABASE ---
# ==============================================================================

from pymongo import ReadPreference

class Database:
    def __init__(self, uri, database_name):
        client_kwargs = {
            "serverSelectionTimeoutMS": 30000,
            "connectTimeoutMS": 25000,
            "socketTimeoutMS": 90000,
            "maxIdleTimeMS": 45000,
            "retryWrites": True,
            "retryReads": True,
            "readPreference": "primaryPreferred",
            "maxPoolSize": 15,
            "compressors": ["zlib"],
        }
        if uri.startswith("mongodb+srv://") or "tls=true" in uri.lower() or "ssl=true" in uri.lower():
            try:
                import certifi
                client_kwargs["tlsCAFile"] = certifi.where()
            except ImportError:
                pass

        self._client = motor.motor_asyncio.AsyncIOMotorClient(uri, **client_kwargs)
        self.db = self._client[database_name]
        self.col = self.db.users
        self._access_cache = None
        self._access_cache_time = 0

    async def ensure_connected(self, retries=5, delay=3):
        """Waits for replica-set discovery/failover before startup queries run."""
        for attempt in range(1, retries + 1):
            try:
                await self.db.command("ping", read_preference=ReadPreference.PRIMARY_PREFERRED)
                return True
            except Exception as e:
                logger.warning(f"MongoDB not ready (attempt {attempt}/{retries}): {e}")
                if attempt < retries:
                    await asyncio.sleep(delay * attempt)
        return False

    def new_user(self, id, name):
        return dict(
            id = id,
            name = name,
            session = None,
            api_id = None,
            api_hash = None,
        )

    async def add_user(self, id, name):
        user = self.new_user(id, name)
        await self.col.update_one(
            {'id': int(id)},
            {'$setOnInsert': user},
            upsert=True
        )

    async def is_user_exist(self, id):
        user = await self.col.find_one({'id':int(id)})
        return bool(user)

    async def total_users_count(self):
        count = await self.col.count_documents({})
        return count

    async def get_all_users(self):
        cursor = self.col.find({})
        return cursor

    async def delete_user(self, user_id):
        await self.col.delete_many({'id': int(user_id)})

    async def set_session(self, id, session):
        await self.col.update_one({'id': int(id)}, {'$set': {'session': session}})

    async def get_session(self, id):
        user = await self.col.find_one({'id': int(id)})
        return user.get('session') if user else None

    async def set_api_id(self, id, api_id):
        await self.col.update_one({'id': int(id)}, {'$set': {'api_id': api_id}})

    async def get_api_id(self, id):
        user = await self.col.find_one({'id': int(id)})
        return user.get('api_id') if user else None

    async def set_api_hash(self, id, api_hash):
        await self.col.update_one({'id': int(id)}, {'$set': {'api_hash': api_hash}})

    async def get_api_hash(self, id):
        user = await self.col.find_one({'id': int(id)})
        return user.get('api_hash') if user else None

    async def total_session_users_count(self):
        count = await self.col.count_documents({"session": {"$ne": None}})
        return count

    async def get_monthly_bandwidth(self):
        """Tracks, persists, and auto-resets monthly bandwidth usage in MongoDB across server reboots."""
        current_month = datetime.datetime.now().strftime("%Y-%m")
        month_display = datetime.datetime.now().strftime("%B %Y")
        
        net = psutil.net_io_counters()
        cur_raw_rx = net.bytes_recv
        cur_raw_tx = net.bytes_sent
        
        doc = await self.db.config.find_one({"_id": "monthly_bandwidth"})
        
        if not doc or doc.get("month") != current_month:
            new_data = {
                "month": current_month,
                "rx_bytes": 0,
                "tx_bytes": 0,
                "last_raw_rx": cur_raw_rx,
                "last_raw_tx": cur_raw_tx
            }
            await self.db.config.update_one({"_id": "monthly_bandwidth"}, {"$set": new_data}, upsert=True)
            return 0, 0, 0, month_display
            
        last_raw_rx = doc.get("last_raw_rx", cur_raw_rx)
        last_raw_tx = doc.get("last_raw_tx", cur_raw_tx)
        
        delta_rx = cur_raw_rx if cur_raw_rx < last_raw_rx else (cur_raw_rx - last_raw_rx)
        delta_tx = cur_raw_tx if cur_raw_tx < last_raw_tx else (cur_raw_tx - last_raw_tx)
        
        rx_total = doc.get("rx_bytes", 0) + max(0, delta_rx)
        tx_total = doc.get("tx_bytes", 0) + max(0, delta_tx)
        
        await self.db.config.update_one(
            {"_id": "monthly_bandwidth"},
            {"$set": {
                "rx_bytes": rx_total,
                "tx_bytes": tx_total,
                "last_raw_rx": cur_raw_rx,
                "last_raw_tx": cur_raw_tx
            }}
        )
        return rx_total, tx_total, (rx_total + tx_total), month_display
        
    # --- WATCHER METHODS ---
    async def add_watcher(
        self,
        user_id,
        source_id,
        dest_id,
        source_thread=None,
        dest_thread=None,
        delay=3,
        is_restricted=False,
        source_title=None,
        dest_title=None,
        allowed_types=None,
        include_keywords=None,
        exclude_keywords=None,
        cleanup_keywords=None, # 🟢 NEW
        thumb_file_id=None,
        thumb_b64=None,
        dashboard_chat=None,
        dashboard_msg=None,
        last_msg_id=0
    ):
        if allowed_types is None:
            allowed_types = ["Video", "Document"]
        if include_keywords is None:
            include_keywords = []
        if exclude_keywords is None:
            exclude_keywords = []
        if cleanup_keywords is None:
            cleanup_keywords = [] # 🟢 NEW

        query = {
            "user_id": int(user_id),
            "source_id": int(source_id),
            "source_thread": int(source_thread) if source_thread is not None else None,
            "dest_id": int(dest_id),                                             # <-- ADDED
            "dest_thread": int(dest_thread) if dest_thread is not None else None # <-- ADDED
        }
        
        update_data = {
            "user_id": int(user_id),
            "source_id": int(source_id),
            "dest_id": int(dest_id),
            "source_thread": int(source_thread) if source_thread is not None else None,
            "dest_thread": int(dest_thread) if dest_thread is not None else None,
            "delay": int(delay),
            "is_restricted": bool(is_restricted),
            "source_title": source_title,
            "dest_title": dest_title,
            "allowed_types": allowed_types,
            "include_keywords": include_keywords,
            "exclude_keywords": exclude_keywords,
            "cleanup_keywords": cleanup_keywords, # 🟢 NEW
            "thumb_file_id": thumb_file_id,
            "thumb_b64": thumb_b64,
            "dashboard_chat": dashboard_chat,
            "dashboard_msg": dashboard_msg,
            "created_at": datetime.datetime.now()
        }

        # $setOnInsert ensures stats are created only on the first run and not reset on updates
        await self.db.watchers.update_one(
            query, 
            {
                "$set": update_data,
                "$setOnInsert": {
                    "stats": {"detected": 0, "success": 0, "skipped": 0, "failed": 0},
                    "last_msg_id": last_msg_id   # 🟢 SAVE THE STARTING ID
                }
            }, 
            upsert=True
        )

    async def get_user_watchers(self, user_id):
        return self.db.watchers.find({"user_id": int(user_id)})

    async def get_watchers_for_source(self, source_id, source_thread=None):
        query = {"source_id": int(source_id)}
        if source_thread is None:
            query["source_thread"] = None
        else:
            query["source_thread"] = int(source_thread)
        return self.db.watchers.find(query)

    async def get_all_watchers(self):
        return self.db.watchers.find({})

    async def remove_watcher(self, user_id, source_id, source_thread=None):
        query = {
            "user_id": int(user_id),
            "source_id": int(source_id)
        }

        if source_thread is None:
            result = await self.db.watchers.delete_many({
                "$or": [
                    {**query, "source_thread": None},
                    {**query, "source_thread": {"$exists": False}}
                ]
            })
        else:
            query["source_thread"] = int(source_thread)
            result = await self.db.watchers.delete_many(query)

        return result.deleted_count > 0

    # ==========================================
    # --- BATCH TASKS (AUTO-RESUME) METHODS ---
    # ==========================================
    async def add_active_task(self, task_uuid, user_id, link, dest_chat_id, dest_thread_id, dest_title, delay, is_restricted, allowed_types, source_title, current_msg_id, to_id, include_keywords=None, exclude_keywords=None, cleanup_keywords=None, thumb_file_id=None, thumb_b64=None):
        task_data = {
            "task_uuid": task_uuid, "user_id": user_id, "link": link,
            "dest_chat_id": dest_chat_id, "dest_thread_id": dest_thread_id,
            "dest_title": dest_title, "delay": delay, "is_restricted": is_restricted,
            "allowed_types": allowed_types, "source_title": source_title,
            "current_msg_id": current_msg_id, "to_id": to_id,
            "include_keywords": include_keywords or [],
            "exclude_keywords": exclude_keywords or [],
            "cleanup_keywords": cleanup_keywords or [], # 🟢 NEW
            "thumb_file_id": thumb_file_id,
            "thumb_b64": thumb_b64,
        }
        await self.db.active_tasks.update_one({"task_uuid": task_uuid}, {"$set": task_data}, upsert=True)

    async def update_task_progress(self, task_uuid, current_msg_id):
        await self.db.active_tasks.update_one({"task_uuid": task_uuid}, {"$set": {"current_msg_id": current_msg_id}})

    async def remove_active_task(self, task_uuid):
        await self.db.active_tasks.delete_one({"task_uuid": task_uuid})

    async def get_all_active_tasks(self):
        return self.db.active_tasks.find({})

    async def get_access_control(self):
        now = time.time()
        # 🟢 Return memory cache if less than 60 seconds old
        if self._access_cache and (now - self._access_cache_time) < 60:
            return self._access_cache

        try:
            doc = await self.db.config.find_one({"_id": "access_control"}) or {}
        except Exception as e:
            logger.warning(f"⚠️ MongoDB access_control refresh failed ({e}); using fallback cache.")
            if self._access_cache:
                self._access_cache_time = now - 45  # Retry in 15s instead of stalling every message
                return self._access_cache
            return (list(ADMINS), list(SUDOS), [], [])

        revoked = doc.get("revoked_users", [])
        approved = doc.get("approved_users", [])
        dyn_admins = doc.get("dynamic_admins", [])
        dyn_sudos = doc.get("dynamic_sudos", [])
        
        # Calculate effective roles (combining .env hardcoded + MongoDB dynamic, filtering revoked)
        effective_admins = list(set([x for x in ADMINS if x not in revoked] + [x for x in dyn_admins if x not in revoked]))
        effective_sudos = list(set([x for x in SUDOS if x not in revoked] + [x for x in dyn_sudos if x not in revoked]))
        
        # 🟢 Save to Cache before returning
        self._access_cache = (effective_admins, effective_sudos, approved, revoked)
        self._access_cache_time = now
        
        return self._access_cache

    async def is_user_approved(self, user_id):
        user_id = int(user_id)
        effective_admins, effective_sudos, approved, _ = await self.get_access_control()
        if user_id in effective_admins or user_id in effective_sudos:
            return True
        return user_id in approved

    async def is_user_admin(self, user_id):
        user_id = int(user_id)
        effective_admins, effective_sudos, _, _ = await self.get_access_control()
        return user_id in effective_admins or user_id in effective_sudos

    async def add_approved_user(self, user_id, role="User"):
        user_id = int(user_id)
        # 1. Safely remove user from ALL groups to prevent overlapping roles
        await self.db.config.update_one(
            {"_id": "access_control"},
            {"$pull": {
                "revoked_users": user_id,
                "approved_users": user_id,
                "dynamic_admins": user_id,
                "dynamic_sudos": user_id
            }},
            upsert=True
        )
        
        # 2. Add them to the specifically requested role array
        target_array = "approved_users"
        if role == "Admin": target_array = "dynamic_admins"
        elif role == "Sudo": target_array = "dynamic_sudos"
        
        await self.db.config.update_one(
            {"_id": "access_control"},
            {"$addToSet": {target_array: user_id}},
            upsert=True
        )

    async def remove_user_access(self, user_id):
        user_id = int(user_id)
        await self.db.config.update_one(
            {"_id": "access_control"},
            {
                "$addToSet": {"revoked_users": user_id},
                "$pull": {
                    "approved_users": user_id,
                    "dynamic_admins": user_id,
                    "dynamic_sudos": user_id
                }
            },
            upsert=True
        )

    async def save_cookie_file(self, site_name: str, cookie_text: str):
        """Persists uploaded Netscape cookie content across server reboots."""
        await self.db.config.update_one(
            {"_id": "cookies_manager"},
            {"$set": {site_name: cookie_text}},
            upsert=True
        )

    async def get_all_cookies(self):
        """Fetches all stored cookie files from MongoDB."""
        doc = await self.db.config.find_one({"_id": "cookies_manager"})
        return doc if doc else {}

    async def delete_cookie_file(self, site_name: str):
        """Removes a cookie entry from MongoDB."""
        await self.db.config.update_one(
            {"_id": "cookies_manager"},
            {"$unset": {site_name: ""}}
        )

    async def get_app_branding(self):
        """Fetches saved custom app name and logo settings from MongoDB."""
        doc = await self.db.config.find_one({"_id": "app_branding"}) or {}
        return {
            "app_name": (doc.get("app_name") or "").strip(),
            "logo_style": (doc.get("logo_style") or "portal").strip().lower(),
            "logo_url": (doc.get("logo_url") or "").strip(),
        }

    async def set_app_branding(self, app_name="", logo_style="portal", logo_url=""):
        """Saves custom app name and logo settings to MongoDB."""
        await self.db.config.update_one(
            {"_id": "app_branding"},
            {
                "$set": {
                    "app_name": (app_name or "").strip()[:40],
                    "logo_style": (logo_style or "portal").strip().lower(),
                    "logo_url": (logo_url or "").strip(),
                }
            },
            upsert=True,
        )

    # --- MUSIC ADDON & CHECKPOINT PERSISTENCE ---
    async def get_music_addon_config(self):
        doc = await self.db.config.find_one({"_id": "music_addon_config"}) or {}
        doc.pop("_id", None)
        return doc

    async def set_music_addon_config(self, cfg: dict):
        clean = {k: v for k, v in cfg.items() if k != "_id"}
        await self.db.config.replace_one({"_id": "music_addon_config"}, {"_id": "music_addon_config", **clean}, upsert=True)

    async def _find_all_paginated(self, collection, page_size=4000, retries=4):
        docs = []
        last_oid = None
        while True:
            query = {"_id": {"$gt": last_oid}} if last_oid is not None else {}
            batch = None
            for attempt in range(1, retries + 1):
                try:
                    cursor = (
                        collection.find(query)
                        .sort("_id", 1)
                        .limit(page_size)
                        .batch_size(2000)
                    )
                    batch = await cursor.to_list(length=page_size)
                    break
                except Exception as exc:
                    if attempt == retries:
                        raise
                    logger.warning(f"MongoDB read retry {attempt}/{retries} on {collection.name}: {exc}")
                    await asyncio.sleep(2 * attempt)
            if not batch:
                break
            last_oid = batch[-1]["_id"]
            for doc in batch:
                doc.pop("_id", None)
                docs.append(doc)
            if len(batch) < page_size:
                break
            await asyncio.sleep(0)  # Yield to asyncio so Pyrogram sockets never starve
        return docs

    async def get_all_music_tracks(self):
        return await self._find_all_paginated(self.db.music_tracks)

    async def upsert_music_track(self, track: dict):
        clean = {k: v for k, v in track.items() if k != "_id"}
        await self.db.music_tracks.update_one({"id": str(clean["id"])}, {"$set": clean}, upsert=True)

    async def bulk_upsert_music_tracks(self, tracks: list):
        from pymongo import UpdateOne
        ops = [
            UpdateOne({"id": str(t["id"])}, {"$set": {k: v for k, v in t.items() if k != "_id"}}, upsert=True)
            for t in tracks
        ]
        if ops:
            await self.db.music_tracks.bulk_write(ops, ordered=False)

    async def ensure_music_indexes(self):
        try:
            await self.db.music_tracks.create_index("id", unique=True, background=True)
            await self.db.music_tracks.create_index("source_key", background=True)
            await self.db.music_tracks.create_index("tagged", background=True)
        except Exception as exc:
            logger.warning(f"[MusicAddon] Index creation warning: {exc}")

    async def delete_music_tracks(self, ids: list):
        if ids:
            await self.db.music_tracks.delete_many({"id": {"$in": [str(x) for x in ids]}})

    async def delete_music_tracks_by_source(self, source_key: str):
        if source_key:
            await self.db.music_tracks.delete_many({"source_key": str(source_key)})

    async def clear_music_tracks(self):
        await self.db.music_tracks.delete_many({})

    # --- VIDEO / STREMIO ADDON PERSISTENCE ---
    async def get_video_addon_config(self):
        doc = await self.db.config.find_one({"_id": "video_addon_config"}) or {}
        doc.pop("_id", None)
        return doc

    async def set_video_addon_config(self, cfg: dict):
        clean = {k: v for k, v in cfg.items() if k != "_id"}
        await self.db.config.replace_one({"_id": "video_addon_config"}, {"_id": "video_addon_config", **clean}, upsert=True)

    async def get_all_video_items(self):
        return await self._find_all_paginated(self.db.video_items)

    async def upsert_video_item(self, item: dict):
        clean = {k: v for k, v in item.items() if k != "_id"}
        await self.db.video_items.replace_one({"id": str(clean["id"])}, clean, upsert=True)

    async def bulk_upsert_video_items(self, items: list):
        from pymongo import ReplaceOne
        ops = [
            ReplaceOne({"id": str(it["id"])}, {k: v for k, v in it.items() if k != "_id"}, upsert=True)
            for it in items
        ]
        if ops:
            await self.db.video_items.bulk_write(ops, ordered=False)

    async def ensure_video_indexes(self):
        try:
            await self.db.video_items.create_index("id", unique=True, background=True)
            await self.db.video_items.create_index("source_key", background=True)
            await self.db.video_items.create_index("canonical_id", background=True)
            await self.db.video_meta_cache.create_index("key", unique=True, background=True)
            await self.db.video_subtitles.create_index("id", unique=True, background=True)
            await self.db.video_subtitles.create_index("canonical_id", background=True)
            await self.db.video_subtitles.create_index("source_key", background=True)
        except Exception as exc:
            logger.warning(f"[VideoAddon] Index creation warning: {exc}")

    async def delete_video_items(self, ids: list):
        if ids:
            await self.db.video_items.delete_many({"id": {"$in": [str(x) for x in ids]}})

    async def delete_video_items_by_source(self, source_key: str):
        if source_key:
            await self.db.video_items.delete_many({"source_key": str(source_key)})

    async def clear_video_items(self):
        await self.db.video_items.delete_many({})

    async def get_video_meta_cache(self, key: str):
        doc = await self.db.video_meta_cache.find_one({"key": str(key)})
        return doc.get("meta") if doc else None

    async def set_video_meta_cache(self, key: str, meta: dict):
        await self.db.video_meta_cache.update_one(
            {"key": str(key)},
            {"$set": {"key": str(key), "meta": meta, "updated_at": int(time.time())}},
            upsert=True,
        )

    async def clear_video_meta_cache(self):
        await self.db.video_meta_cache.delete_many({})

    async def get_all_video_meta_cache(self):
        docs = []
        async for doc in self.db.video_meta_cache.find({}):
            doc.pop("_id", None)
            docs.append(doc)
        return docs

    async def bulk_upsert_video_meta_cache(self, docs: list):
        from pymongo import UpdateOne
        ops = [
            UpdateOne({"key": str(d["key"])}, {"$set": {k: v for k, v in d.items() if k != "_id"}}, upsert=True)
            for d in docs if isinstance(d, dict) and d.get("key")
        ]
        if ops:
            await self.db.video_meta_cache.bulk_write(ops, ordered=False)

    async def get_all_video_subtitles(self):
        subs = []
        async for doc in self.db.video_subtitles.find({}):
            doc.pop("_id", None)
            subs.append(doc)
        return subs

    async def upsert_video_subtitle(self, sub: dict):
        clean = {k: v for k, v in sub.items() if k != "_id"}
        await self.db.video_subtitles.update_one({"id": str(clean["id"])}, {"$set": clean}, upsert=True)

    async def bulk_upsert_video_subtitles(self, subs: list):
        from pymongo import UpdateOne
        ops = [
            UpdateOne({"id": str(s["id"])}, {"$set": {k: v for k, v in s.items() if k != "_id"}}, upsert=True)
            for s in subs if isinstance(s, dict) and s.get("id")
        ]
        if ops:
            await self.db.video_subtitles.bulk_write(ops, ordered=False)

    async def delete_video_subtitles_by_source(self, source_key: str):
        if source_key:
            await self.db.video_subtitles.delete_many({"source_key": str(source_key)})

    async def clear_video_subtitles(self):
        await self.db.video_subtitles.delete_many({})

    # --- GOOGLE DRIVE MULTI-ACCOUNT & CATALOG PERSISTENCE ---
    async def ensure_gdrive_indexes(self):
        try:
            await self.db.gdrive_accounts.create_index("id", unique=True, background=True)
        except Exception as exc:
            logger.warning(f"[GDrive] Index creation warning: {exc}")

    async def get_gdrive_addon_config(self):
        doc = await self.db.config.find_one({"_id": "gdrive_addon_config"}) or {}
        doc.pop("_id", None)
        return {
            "enabled": bool(doc.get("enabled", True)),
            "show_separate_catalogs": bool(doc.get("show_separate_catalogs", True)),
            "merge_into_streams": bool(doc.get("merge_into_streams", True)),
            "proxied_playback": bool(doc.get("proxied_playback", False)),
            "auto_sync_interval_min": int(doc.get("auto_sync_interval_min", 60)),
            "catalog_prefix": (doc.get("catalog_prefix") or "GDrive").strip(),
        }

    async def set_gdrive_addon_config(self, cfg: dict):
        clean = {k: v for k, v in cfg.items() if k != "_id"}
        await self.db.config.update_one(
            {"_id": "gdrive_addon_config"},
            {"$set": clean},
            upsert=True,
        )

    async def add_gdrive_account(self, account: dict) -> dict:
        import uuid
        from bson.binary import Binary

        acc_id = str(account.get("id") or f"gd_{uuid.uuid4().hex[:12]}")
        raw_pickle = account.get("pickle_data")
        if isinstance(raw_pickle, (bytes, bytearray)):
            raw_pickle = Binary(bytes(raw_pickle))

        doc = {
            "id": acc_id,
            "label": (account.get("label") or account.get("original_filename") or acc_id).strip()[:80],
            "original_filename": (account.get("original_filename") or "token.pickle").strip()[:120],
            "email": (account.get("email") or "").strip(),
            "client_id": (account.get("client_id") or "").strip(),
            "client_secret": (account.get("client_secret") or "").strip(),
            "refresh_token": (account.get("refresh_token") or "").strip(),
            "token_uri": (account.get("token_uri") or "https://oauth2.googleapis.com/token").strip(),
            "scopes": list(account.get("scopes") or ["https://www.googleapis.com/auth/drive.readonly"]),
            "pickle_data": raw_pickle,
            "enabled": bool(account.get("enabled", True)),
            "include_my_drive": bool(account.get("include_my_drive", True)),
            "include_shared_drives": bool(account.get("include_shared_drives", True)),
            "include_starred": bool(account.get("include_starred", False)),
            "folder_ids": list(account.get("folder_ids") or []),
            "shared_drive_ids": list(account.get("shared_drive_ids") or []),
            "proxied_playback": account.get("proxied_playback", None),  # None = inherit global
            "item_count": int(account.get("item_count", 0)),
            "last_sync_at": int(account.get("last_sync_at", 0)),
            "last_error": str(account.get("last_error") or ""),
            "created_at": int(account.get("created_at") or time.time()),
        }
        await self.db.gdrive_accounts.replace_one({"id": acc_id}, doc, upsert=True)
        out = dict(doc)
        out.pop("pickle_data", None)
        out["has_pickle"] = raw_pickle is not None
        return out

    async def update_gdrive_account(self, account_id: str, updates: dict) -> bool:
        from bson.binary import Binary

        clean = {k: v for k, v in updates.items() if k not in ("_id", "id")}
        if "pickle_data" in clean and isinstance(clean["pickle_data"], (bytes, bytearray)):
            clean["pickle_data"] = Binary(bytes(clean["pickle_data"]))
        if not clean:
            return False
        res = await self.db.gdrive_accounts.update_one(
            {"id": str(account_id)},
            {"$set": clean},
        )
        return res.matched_count > 0

    async def get_gdrive_account(self, account_id: str, include_pickle: bool = False):
        proj = None if include_pickle else {"pickle_data": 0}
        doc = await self.db.gdrive_accounts.find_one({"id": str(account_id)}, proj)
        if not doc:
            return None
        doc.pop("_id", None)
        if include_pickle and doc.get("pickle_data") is not None:
            doc["pickle_data"] = bytes(doc["pickle_data"])
        return doc

    async def get_all_gdrive_accounts(self, include_pickle: bool = False):
        proj = None if include_pickle else {"pickle_data": 0}
        accounts = []
        cursor = self.db.gdrive_accounts.find({}, proj).sort("created_at", 1)
        async for doc in cursor:
            doc.pop("_id", None)
            if include_pickle and doc.get("pickle_data") is not None:
                doc["pickle_data"] = bytes(doc["pickle_data"])
            accounts.append(doc)
        return accounts

    async def get_gdrive_account_pickle(self, account_id: str):
        doc = await self.db.gdrive_accounts.find_one(
            {"id": str(account_id)},
            {"original_filename": 1, "label": 1, "pickle_data": 1},
        )
        if not doc or not doc.get("pickle_data"):
            return None, None
        fname = (doc.get("original_filename") or f"{doc.get('label') or account_id}.pickle").strip()
        if not fname.endswith(".pickle"):
            fname += ".pickle"
        return fname, bytes(doc["pickle_data"])

    async def delete_gdrive_account(self, account_id: str) -> bool:
        acc_id = str(account_id)
        res = await self.db.gdrive_accounts.delete_one({"id": acc_id})
        source_key = f"gdrive:{acc_id}"
        await self.delete_video_items_by_source(source_key)
        await self.delete_video_subtitles_by_source(source_key)
        return res.deleted_count > 0

    # --- HTTP OPEN-DIRECTORY INDEX ENGINE PERSISTENCE ---
    async def get_http_index_config(self):
        doc = await self.db.config.find_one({"_id": "http_index_config"}) or {}
        doc.pop("_id", None)
        sources = doc.get("sources")
        if not isinstance(sources, list):
            sources = []
        return {
            "enabled": bool(doc.get("enabled", False)),
            "proxied_playback": bool(doc.get("proxied_playback", False)),
            "index_ttl_min": max(30, min(1440, int(doc.get("index_ttl_min", 360)))),
            "max_streams_per_query": max(1, min(40, int(doc.get("max_streams_per_query", 15)))),
            "sources": sources,
        }

    async def set_http_index_config(self, cfg: dict):
        clean = {k: v for k, v in cfg.items() if k != "_id"}
        await self.db.config.replace_one(
            {"_id": "http_index_config"},
            {"_id": "http_index_config", **clean},
            upsert=True,
        )

db = Database(DB_URI, DB_NAME)
