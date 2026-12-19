import os
import re
import gzip
import time
import json
import uuid
import asyncio
import hashlib
import logging
import traceback
import mimetypes
import urllib.parse
import server
import folder_paths
from aiohttp import web
from aiohttp.web_response import StreamResponse

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

logger = logging.getLogger(__name__)

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(CURRENT_DIR, "config.json")

DEFAULT_CONFIG = {
    "enabled": True,
    "max_cache": True,
    "ext_cache": True
}

def load_config():
    config = DEFAULT_CONFIG.copy()
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                config.update(loaded)
        except Exception as e:
            logger.error(f"[FastLoad] Failed to read config.json: {e}")
    return config

def save_config(config):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4)
    except Exception as e:
        logger.error(f"[FastLoad] Failed to save config.json: {e}")
        
current_config = load_config()
ENABLE_FASTLOAD = current_config.get("enabled", True)
ENABLE_EXTENSIONS_CACHE = current_config.get("ext_cache", False)
ENABLE_EXPERIMENTAL_STATIC_CACHE = current_config.get("max_cache", False)

_API_CACHE_STORE = {}
_API_LOCKS = {}
_BOOT_SIGNATURE = uuid.uuid4().hex  # 重启即变的唯一签名
_ENV_HASH_TTL = 30.0
_env_hash_cache = (0.0, None)
_env_hash_refresh_task = None
_env_hash_lock = asyncio.Lock()
HASHED_ASSET_RE = re.compile(r'-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$')

EXTS = {".js"}
IGNORE = {".git", "__pycache__", "node_modules"}
TARGET_CACHE_ROUTES = {
    "/object_info", "/api/object_info",
    "/extensions", "/api/extensions"
}
ALLOWED_API_CACHE_PREFIXES = (
    "/api/global_subgraphs", "/global_subgraphs",
    "/api/pysssss/autocomplete", "/api/i18n"
)
SWR_CACHE_CONTROL = "private, max-age=300, stale-while-revalidate=86400"
NO_CACHE_API_LIST = (
    "/api/userdata", "/apps", "/appbuilder/fast_object_info"
)
COMPRESSIBLE_TYPES = {
    "text/plain", "text/css", "text/html",
    "text/javascript", "application/javascript", "application/x-javascript",
    "application/json", "application/xml", "image/svg+xml"
}

STATIC_EXTS = {".js", ".css", ".html", ".svg", ".json", ".xml", ".txt"}

def scan_dir(path, file_list):
    try:
        for entry in os.scandir(path):
            name = entry.name
            if name.startswith('.') or name in IGNORE:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    scan_dir(entry.path, file_list)
                else:
                    ext = os.path.splitext(name)[1]
                    if ext in EXTS:
                        stat = entry.stat(follow_symlinks=False)
                        file_list.append(f"{entry.path}_{stat.st_mtime_ns}_{stat.st_size}")
            except OSError:
                continue
    except OSError:
        pass

def _compute_nodes_environment_hash():
    hasher = hashlib.md5()
    hasher.update(_BOOT_SIGNATURE.encode())
    file_list = []
    
    try:
        custom_node_paths = folder_paths.get_folder_paths("custom_nodes")
    except Exception:
        custom_node_paths = []
        
    for custom_dir in custom_node_paths:
        if os.path.isdir(custom_dir):
            scan_dir(custom_dir, file_list)
            
    visited_dirs = set()
    for type_name, paths_tuple in folder_paths.folder_names_and_paths.items():
        for base_path in paths_tuple[0]:
            if not os.path.isdir(base_path):
                continue
            for root, dirs, _ in os.walk(base_path, followlinks=True):
                real_root = os.path.realpath(root)
                if real_root in visited_dirs:
                    dirs[:] = []
                    continue
                visited_dirs.add(real_root)
                try:
                    stat = os.stat(root)
                    file_list.append(f"dir_{root}_{stat.st_mtime_ns}")
                except OSError:
                    pass
            
    for item in sorted(file_list):
        hasher.update(item.encode())
        
    return hasher.hexdigest()


async def _refresh_env_hash():
    global _env_hash_cache, _env_hash_refresh_task
    try:
        async with _env_hash_lock:
            value = await asyncio.to_thread(_compute_nodes_environment_hash)
            _env_hash_cache = (time.monotonic() + _ENV_HASH_TTL, value)
    except Exception as e:
        logger.error(f"[FastLoad] Failed to refresh environment hash: {e}")
    finally:
        _env_hash_refresh_task = None


async def get_nodes_environment_hash():
    global _env_hash_cache, _env_hash_refresh_task
    now = time.monotonic()
    expires, value = _env_hash_cache
    if value is not None:
        if now >= expires and _env_hash_refresh_task is None:
            _env_hash_refresh_task = asyncio.create_task(_refresh_env_hash())
        return value
    async with _env_hash_lock:
        now = time.monotonic()
        expires, value = _env_hash_cache
        if value is not None:
            return value
        value = await asyncio.to_thread(_compute_nodes_environment_hash)
        _env_hash_cache = (time.monotonic() + _ENV_HASH_TTL, value)
        return value


# ======================================================================
# 核心劫持 1：全局中间件 (静态资源极致 304 + 307 URL 规范化重定向)
# ======================================================================
@web.middleware
async def global_gzip_middleware(request: web.Request, handler):
    if not ENABLE_FASTLOAD:
        return await handler(request)
    
    if ENABLE_EXPERIMENTAL_STATIC_CACHE and request.method == "GET":
        path = request.path
        is_nocache = ("nocache" in request.query) or any(path.startswith(x) for x in NO_CACHE_API_LIST)
        if is_nocache:
            return await handler(request)
        
        if path.startswith(ALLOWED_API_CACHE_PREFIXES):
            if request.headers.get("If-None-Match") == _BOOT_SIGNATURE:
                return web.Response(status=304, headers={'ETag': _BOOT_SIGNATURE, 'Cache-Control': SWR_CACHE_CONTROL})
        
    response = await handler(request)
    
    if ENABLE_EXPERIMENTAL_STATIC_CACHE and request.method == "GET" and response.status == 200:
        path = request.path
        if path.startswith(ALLOWED_API_CACHE_PREFIXES):
            response.headers.setdefault('ETag', _BOOT_SIGNATURE)
            response.headers.setdefault('Cache-Control', SWR_CACHE_CONTROL)
        elif path in ("/view", "/api/view"):
            filename = request.query.get("filename", "")
            if filename.startswith("blake3:"):
                response.headers.setdefault("Cache-Control", "private, max-age=31536000, immutable")
            elif isinstance(response, web.FileResponse):
                response.headers.setdefault("Cache-Control", "private, no-cache")
        elif path == "/" and not isinstance(response, web.FileResponse):
            response.headers['Cache-Control'] = 'no-cache'
            response.headers.pop('Pragma', None)
            response.headers.pop('Expires', None)
            body = getattr(response, 'body', None)
            if body is not None:
                if isinstance(body, str):
                    body = body.encode('utf-8')
                etag = hashlib.md5(body).hexdigest()
                if request.headers.get('If-None-Match') == etag:
                    return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': 'no-cache'})
                response.headers['ETag'] = etag

    # 劫持 1：精准篡改补全词库的 no-store 行为
    if ENABLE_EXPERIMENTAL_STATIC_CACHE and ("comfyui-custom-scripts/js/autocompleter.js" in request.path.lower()):
        if isinstance(response, web.FileResponse):
            filepath = getattr(response, '_path', None)
            if filepath and os.path.exists(filepath):
                if request.headers.get("If-None-Match") == _BOOT_SIGNATURE:
                    return web.Response(status=304, headers={'ETag': _BOOT_SIGNATURE, 'Cache-Control': SWR_CACHE_CONTROL})
                with open(filepath, 'r', encoding='utf-8') as f:
                    js_content = f.read()
                js_content = js_content.replace('"no-store"', '"no-cache"').replace("'no-store'", "'no-cache'")
                new_resp = web.Response(
                    text=js_content, 
                    content_type='application/javascript',
                    headers={'ETag': _BOOT_SIGNATURE, 'Cache-Control': SWR_CACHE_CONTROL}
                )
                if "gzip" in request.headers.get("Accept-Encoding", "").lower():
                    new_resp.enable_compression()
                return new_resp
            
    # 劫持 2：处理静态资源 FileResponse
    if request.method == "GET" and isinstance(response, web.FileResponse):
        filepath = getattr(response, '_path', None)
        if filepath:
            filepath_str = str(filepath)
            is_view = request.path in ("/view", "/api/view")
            is_extension_asset = (
                request.path.startswith(("/extensions/", "/scripts/"))
                or "/extensions/" in filepath_str
                or "custom_nodes" in filepath_str
            )
            is_nocache = ("nocache" in request.query) or any(request.path.startswith(x) for x in NO_CACHE_API_LIST)
            
            if (not ENABLE_EXTENSIONS_CACHE and is_extension_asset) or is_nocache:
                return response
            
            if os.path.exists(filepath):
                try:
                    if ENABLE_EXPERIMENTAL_STATIC_CACHE and not is_view:
                        if is_extension_asset:
                            response.headers['Cache-Control'] = SWR_CACHE_CONTROL
                        elif request.path.startswith("/assets/") and HASHED_ASSET_RE.search(request.path):
                            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
                        else:
                            response.headers['Cache-Control'] = 'no-cache'
                        
                    content_type, _ = mimetypes.guess_type(filepath_str)
                    if not content_type:
                        content_type = response.content_type or 'application/octet-stream'
                        
                    if content_type and ';' in content_type:
                        content_type = content_type.split(';')[0].strip()
                            
                    is_compressible = (content_type in COMPRESSIBLE_TYPES) or any(filepath_str.lower().endswith(ext) for ext in STATIC_EXTS)
                    
                    if is_compressible:
                        accept_encoding = request.headers.get("Accept-Encoding", "").lower()
                        if "gzip" in accept_encoding:
                            response.enable_compression()
                            
                    return response
                except Exception as e:
                    logger.error(f"[FastLoad] Dynamic gzip failed for static asset {filepath}: {e}")
                    
    # 劫持 3：标准 StreamResponse 兜底逻辑
    if not isinstance(response, web.StreamResponse):
        return response
    
    if "Content-Encoding" in response.headers:
        return response
    
    is_compressible = (response.content_type in COMPRESSIBLE_TYPES) or (request.path.lower().endswith(tuple(STATIC_EXTS)))
    if is_compressible:
        accept_encoding = request.headers.get("Accept-Encoding", "").lower()
        if "gzip" in accept_encoding:
            if isinstance(response, web.Response) and getattr(response, "body", None) is not None:
                response.enable_compression()
                
    return response

# ======================================================================
# 核心劫持 2：底层响应准备
# ======================================================================
original_stream_prepare = StreamResponse.prepare

async def patched_stream_prepare(self, request):
    if not ENABLE_FASTLOAD:
        return await original_stream_prepare(self, request)
    
    try:
        if self.status in (204, 205, 304) or request.method == "HEAD":
            self._compression = False
        elif "Content-Encoding" not in self.headers:
            content_type = getattr(self, 'content_type', '')
            if content_type in COMPRESSIBLE_TYPES:
                accept_encoding = request.headers.get("Accept-Encoding", "").lower()
                if "gzip" in accept_encoding:
                    self.enable_compression()
    except Exception:
        pass 
    
    return await original_stream_prepare(self, request)

StreamResponse.prepare = patched_stream_prepare
logger.info("[FastLoad] Ultimate Session-Based Static Cache successfully loaded!")

original_add_routes = server.PromptServer.add_routes

def patched_add_routes(self, *args, **kwargs):
    original_add_routes(self, *args, **kwargs)
    
    try:
        if global_gzip_middleware not in self.app.middlewares:
            self.app.middlewares.insert(0, global_gzip_middleware)
            logger.info("[FastLoad] Global Gzip & Redirect middleware injected!")

        patched_count = 0
        for route in self.app.router.routes():
            route_path = route.resource.canonical if route.resource else None
            
            if route_path in TARGET_CACHE_ROUTES and route.method == "GET":
                original_handler = route.handler
                
                def create_cached_handler(handler_opt, path_key):
                    async def cached_handler(request):
                        if not ENABLE_FASTLOAD:
                            return await handler_opt(request)
                                                
                        start_time = time.time()
                        accept_encoding = request.headers.get("Accept-Encoding", "").lower()
                        supports_gzip = "gzip" in accept_encoding
                        if_none_match = request.headers.get('If-None-Match')
                        current_hash = await get_nodes_environment_hash()

                        def build_cached_response(cache_entry):
                            headers = {'ETag': current_hash, 'Cache-Control': 'no-cache', 'Vary': 'Accept-Encoding'}
                            if supports_gzip and cache_entry["gzip"] is not None:
                                logger.info(f"[FastLoad] Hit Gzip cache for {path_key} ({(time.time() - start_time)*1000:.2f}ms)")
                                headers['Content-Encoding'] = 'gzip'
                                return web.Response(
                                    body=cache_entry["gzip"],
                                    content_type='application/json',
                                    headers=headers
                                )
                            elif cache_entry["raw"] is not None:
                                logger.info(f"[FastLoad] Hit RAW cache for {path_key} ({(time.time() - start_time)*1000:.2f}ms)")
                                return web.Response(
                                    body=cache_entry["raw"],
                                    content_type='application/json',
                                    headers=headers
                                )
                            return None
                        
                        if if_none_match == current_hash:
                            logger.info(f"[FastLoad] Hit browser ETag for {path_key} ({(time.time() - start_time)*1000:.2f}ms)")
                            return web.Response(status=304, headers={'ETag': current_hash, 'Cache-Control': 'no-cache'})
                        
                        cache_entry = _API_CACHE_STORE.get(path_key)
                        if cache_entry and cache_entry["hash"] == current_hash:
                            cached_resp = build_cached_response(cache_entry)
                            if cached_resp is not None:
                                return cached_resp

                        lock = _API_LOCKS.setdefault(path_key, asyncio.Lock())
                        async with lock:
                            current_hash = await get_nodes_environment_hash()
                            if if_none_match == current_hash:
                                logger.info(f"[FastLoad] Hit browser ETag for {path_key} ({(time.time() - start_time)*1000:.2f}ms)")
                                return web.Response(status=304, headers={'ETag': current_hash, 'Cache-Control': 'no-cache'})

                            cache_entry = _API_CACHE_STORE.get(path_key)
                            if cache_entry and cache_entry["hash"] == current_hash:
                                cached_resp = build_cached_response(cache_entry)
                                if cached_resp is not None:
                                    return cached_resp

                            logger.warning(f"[FastLoad] Cache miss for {path_key}. Generating...")
                            response = await handler_opt(request)
                            
                            if response.status != 200:
                                return response

                            raw_data = None
                            if hasattr(response, 'body') and response.body is not None:
                                raw_data = response.body
                                if isinstance(raw_data, str):
                                    raw_data = raw_data.encode('utf-8')
                                    
                            elif isinstance(response, web.FileResponse):
                                filepath = getattr(response, '_path', None)
                                if filepath and os.path.exists(filepath):
                                    try:
                                        with open(filepath, 'rb') as f:
                                            raw_data = f.read()
                                    except Exception as e:
                                        logger.error(f"[FastLoad] Failed to read FileResponse path {filepath}: {e}")
                                        
                            if raw_data is None:
                                response.headers.setdefault('ETag', current_hash)
                                response.headers.setdefault('Cache-Control', 'no-cache')
                                return response

                            gzipped_data = gzip.compress(raw_data, compresslevel=6)
                            content_type = getattr(response, 'content_type', 'application/json')

                            _API_CACHE_STORE[path_key] = {
                                "raw": raw_data,
                                "gzip": gzipped_data,
                                "hash": current_hash,
                                "content_type": content_type
                            }
                            
                            raw_mb = len(raw_data) / 1024 / 1024
                            zip_mb = len(gzipped_data) / 1024 / 1024
                            logger.info(f"[FastLoad] {path_key} cached! RAW: {raw_mb:.2f}MB -> GZIP: {zip_mb:.2f}MB")
                            
                            if supports_gzip:
                                return web.Response(
                                    body=gzipped_data,
                                    content_type='application/json',
                                    headers={'ETag': current_hash, 'Cache-Control': 'no-cache', 'Vary': 'Accept-Encoding', 'Content-Encoding': 'gzip'}
                                )
                            else:
                                response.headers['ETag'] = current_hash
                                response.headers['Cache-Control'] = 'no-cache'
                                response.headers['Vary'] = 'Accept-Encoding'
                                return response
                    return cached_handler
                
                route._handler = create_cached_handler(original_handler, route_path)
                patched_count += 1
                
        if patched_count > 0:
            logger.info(f"[FastLoad] Success! {patched_count} API routes have been hijacked!")
        else:
            logger.warning("[FastLoad] Unable to hijack any API routes!")
        logger.info(f"[FastLoad] Current ETag: {_BOOT_SIGNATURE}")
            
    except Exception as e:
        logger.error(f"[FastLoad] Error: {e}")
        traceback.print_exc()
        
server.PromptServer.add_routes = patched_add_routes

@server.PromptServer.instance.routes.post("/fastload/config")
async def update_config_api(request):
    global ENABLE_FASTLOAD, ENABLE_EXTENSIONS_CACHE, ENABLE_EXPERIMENTAL_STATIC_CACHE, current_config
    try:
        data = await request.json()
        
        if "enabled" in data:
            current_config["enabled"] = bool(data["enabled"])
            ENABLE_FASTLOAD = current_config["enabled"]
            
        if "max_cache" in data:
            current_config["max_cache"] = bool(data["max_cache"])
            ENABLE_EXPERIMENTAL_STATIC_CACHE = current_config["max_cache"]
            
        if "ext_cache" in data:
            current_config["ext_cache"] = bool(data["ext_cache"])
            ENABLE_EXTENSIONS_CACHE = current_config["ext_cache"]
            
        save_config(current_config)
        return web.json_response({"status": "success", "config": current_config})
    
    except Exception as e:
        logger.error(f"[FastLoad] Failed to update config: {e}")
        return web.json_response({"status": "error", "message": str(e)}, status=500)
    
WEB_DIRECTORY = "./web"