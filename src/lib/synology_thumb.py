"""Synology Photos 縮圖（給 admin-ui 的黑名單頁顯示用）。

**用自己的 requests.Session**：lib/synology.py 整個模組共用一個 session，在這裡 login 會換掉它的 cookie，
正在跑的上傳（同一個 session 下載原圖）就會失效。

流程：SYNO.Foto.Browse.Item get（additional=thumbnail）拿 cache_key → SYNO.Foto.Thumbnail get。
登入一次沿用，失敗（session 過期）重登一次。縮圖放記憶體快取。"""
import json
import threading

import requests
import urllib3
from cachetools import TTLCache

from config.config import Config

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
TIMEOUT = (10, 30)
SIZES = {"sm", "m", "xl"}

_session = requests.Session()
_token = None
_lock = threading.Lock()
_cache = TTLCache(maxsize=300, ttl=24 * 3600)      # (item_id, size) → bytes；一張 sm 約 40 KB


def _base():
    return Config.SYNO_URL


def _login():
    global _token
    r = _session.post(f"{_base()}/webapi/entry.cgi", verify=False, timeout=TIMEOUT, data={
        "api": "SYNO.API.Auth", "version": "7", "method": "login", "session": "webui",
        "enable_syno_token": "yes", "account": Config.SYNO_ACCOUNT, "passwd": Config.SYNO_PASSWORD,
        "logintype": "local", "timezone": Config.SYNO_TIMEZONE, "client": "browser", "fid": Config.SYNO_FID})
    r.raise_for_status()
    d = r.json()
    if not d.get("success"):
        raise RuntimeError(f"Synology 登入失敗：{d.get('error')}")
    _token = d.get("data", {}).get("synotoken") or _session.cookies.get("synotoken")


def _cache_keys(ids):
    r = _session.post(f"{_base()}/webapi/entry.cgi", verify=False, timeout=TIMEOUT,
                      headers={"x-syno-token": _token or ""},
                      data={"api": "SYNO.Foto.Browse.Item", "method": "get", "version": "5",
                            "id": json.dumps(list(ids)), "additional": '["thumbnail"]'})
    r.raise_for_status()
    d = r.json()
    if not d.get("success"):
        raise PermissionError(f"Browse.Item 失敗：{d.get('error')}")
    return {it["id"]: (it.get("additional") or {}).get("thumbnail", {}).get("cache_key") for it in d["data"]["list"]}


def _fetch(item_id, size):
    keys = _cache_keys([item_id])
    ck = keys.get(item_id)
    if not ck:
        raise LookupError(f"Synology 找不到照片 {item_id}")
    r = _session.get(f"{_base()}/webapi/entry.cgi", verify=False, timeout=TIMEOUT,
                     params={"api": "SYNO.Foto.Thumbnail", "method": "get", "version": "2", "id": item_id,
                             "cache_key": ck, "type": "unit", "size": size, "SynoToken": _token or ""})
    r.raise_for_status()
    if not r.headers.get("Content-Type", "").startswith("image/"):
        raise PermissionError(f"縮圖回的不是圖片：{r.text[:100]}")
    return r.content


def get_thumbnail(item_id, size="sm"):
    """回 JPEG bytes。LookupError = Synology 上沒有這張（被刪了）。"""
    if size not in SIZES:
        size = "sm"
    key = (item_id, size)
    if key in _cache:
        return _cache[key]
    with _lock:                       # 一次一個，避免同時好幾個 login
        if key in _cache:
            return _cache[key]
        if _token is None:
            _login()
        try:
            data = _fetch(item_id, size)
        except PermissionError:       # session 過期 → 重登再試一次
            _login()
            data = _fetch(item_id, size)
        _cache[key] = data
        return data
