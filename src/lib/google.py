import os
import random
import time
import pickle
import mimetypes
import requests
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
import json
from google_auth_oauthlib.flow import Flow
from google_auth_oauthlib.flow import InstalledAppFlow
import logging

from utils.alert import notify_admin

logging.basicConfig(filename="error.log", level=logging.ERROR, format="%(asctime)s - %(levelname)s - %(message)s")

SCOPES = [
    "https://www.googleapis.com/auth/photoslibrary.sharing",
    "https://www.googleapis.com/auth/photoslibrary.edit.appcreateddata",
    "https://www.googleapis.com/auth/photoslibrary.appendonly",
    "https://www.googleapis.com/auth/photoslibrary.readonly",
    "https://www.googleapis.com/auth/photoslibrary",
    "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata",
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
]

API_BASE_URL = 'https://photoslibrary.googleapis.com/v1/'
UPLOAD_PHOTO_BYTES_ENDPOINT = f'{API_BASE_URL}uploads'
ADD_MEDIA_ITEMS_TO_ALBUM_ENDPOINT = f'{API_BASE_URL}mediaItems:batchCreate'
UPLOAD_PHOTO_NUM = 10
# (連線, 讀取) 秒。注意：requests/urllib3 在「送出 request body」的階段套用的是第一個值，
# 不是讀取 timeout。舊版設 10 秒，多張大圖同時上傳把上行頻寬塞滿時，寫入一停頓超過 10 秒就斷線
# （2026-11-23 第 145 批：200 張裡 17 張 'The write operation timed out'）。
UPLOAD_TIMEOUT = (60, 300)
API_TIMEOUT = (10, 60)
# 上傳 bytes 的重試：逾時、連線中斷、429、5xx 才重試；其餘 4xx 重試也沒用
UPLOAD_ATTEMPTS = 3
UPLOAD_BACKOFF_SECONDS = 5  # 第 n 次重試前等 5 * 2**(n-1) 秒（再加一點 jitter）

# 可由環境變數覆寫（k8s 中 token 放在可寫的 PVC，client_secret 來自 Secret）；預設維持 NAS 上的路徑
TOKEN_PATH = os.getenv("GOOGLE_TOKEN_PATH", "/app/token.pickle")
CLIENT_SECRET_PATH = os.getenv("GOOGLE_CLIENT_SECRET_PATH", "/app/client_secret.json")


def get_mime(file_path):
    return str(mimetypes.guess_type(file_path)[0])

class GoogleAuthError(Exception):
    """Google OAuth token 無法使用（需要人工重新授權）。"""


REAUTH_HINT = (
    "重新授權：在有瀏覽器的機器跑 photo_syncer 的 tools/get_cred.py 產生 token.pickle，"
    "再用臨時 pod 複製進 PVC photo-syncer-tokens（見 k3s-cluster deploy/base/apps/photo-syncer/CLAUDE.md）"
)


def _auth_failed(reason):
    logging.error("Google OAuth 失效：%s", reason)
    notify_admin(f"🔑 photo-syncer Google OAuth 失效，上傳與相簿功能都無法使用\n原因：{reason}\n{REAUTH_HINT}",
                 dedup_key="google-oauth")
    raise GoogleAuthError(reason)


def _refresh(creds):
    try:
        creds.refresh(Request())
    except Exception as e:
        _auth_failed(f"refresh token 失敗（{type(e).__name__}: {e}）")


def authenticate(interactive=False):
    """讀 token.pickle，過期就 refresh。

    interactive=True（只給 tools/get_cred.py 用）才會跑瀏覽器授權流程；
    服務內沒有瀏覽器，舊版在這裡呼叫 run_local_server 會讓 request 永遠卡住，改成告警並拋 GoogleAuthError。
    """
    creds = None
    if os.path.exists(TOKEN_PATH):
        with open(TOKEN_PATH, "rb") as tokenFile:
            creds = pickle.load(tokenFile)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        _refresh(creds)
    elif interactive:
        flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_PATH, SCOPES)
        creds = flow.run_local_server(port=0, open_browser=False)
    else:
        _auth_failed(f"{TOKEN_PATH} 不存在或沒有 refresh token")
    with open(TOKEN_PATH, "wb") as tokenFile:
        pickle.dump(creds, tokenFile)
    return creds

def get_service(creds):
    if creds and creds.expired and creds.refresh_token:
        _refresh(creds)
    return build('photoslibrary', 'v1', credentials=creds, static_discovery=False)

def get_or_create_album(service, album_name="My New Album"):
    results = service.albums().list(pageSize=50, fields="albums(id,title)").execute()
    albums = results.get('albums', [])
    for album in albums:
        if album['title'] == album_name:
            return album['id']

    new_album = {"album": {"title": album_name}}
    created_album = service.albums().create(body=new_album).execute()
    return created_album['id']

def get_albums_with_cover_urls(service):
    albums_with_covers = []
    next_page_token = None

    while True:
        response = service.albums().list(
            pageSize=50,
            pageToken=next_page_token,
            fields="albums(id,title,coverPhotoMediaItemId),nextPageToken"
        ).execute()

        albums = response.get("albums", [])

        for album in albums:
            cover_url = ""
            media_item_id = album.get("coverPhotoMediaItemId")
            if media_item_id:
                try:
                    item = service.mediaItems().get(mediaItemId=media_item_id).execute()
                    cover_url = item.get("baseUrl", "") + "=w512-h384"
                except Exception as e:
                    print(f"⚠️ 無法取得封面圖: {e}")

            albums_with_covers.append({
                "id": album["id"],
                "title": album["title"],
                "cover_url": cover_url
            })
            # cover_url 是有時效的簽章網址（持有者可直接看照片），不寫進 log
            logging.info(f"Album: {album['title']}, has cover: {bool(cover_url)}")

        next_page_token = response.get("nextPageToken")
        if not next_page_token:
            break

    return albums_with_covers


def get_media_items_in_album(service, album_id):
    media_item_ids = []
    next_page_token = None

    while True:
        body = {"albumId": album_id}
        if next_page_token:
            body["pageToken"] = next_page_token

        response = service.mediaItems().search(body=body).execute()

        if "mediaItems" in response:
            for item in response["mediaItems"]:
                media_item_ids.append(item["id"])

        next_page_token = response.get("nextPageToken")
        if not next_page_token:
            break

    return media_item_ids

def list_media_items_in_album(service, album_id):
    media_items = []
    next_page_token = None

    while True:
        body = {"albumId": album_id}
        if next_page_token:
            body["pageToken"] = next_page_token

        response = service.mediaItems().search(body=body).execute()

        items = response.get("mediaItems", [])
        media_items.extend(items)

        next_page_token = response.get("nextPageToken")
        if not next_page_token:
            break

    return media_items

def find_media_item_ids_by_filenames(media_items, filenames):
    filename_set = set(filenames)
    found_ids = []

    for item in media_items:
        fname = item.get("mediaMetadata", {}).get("filename") or item.get("filename")
        if fname in filename_set:
            found_ids.append(item["id"])

    return found_ids

TRASH_ALBUM_NAME = "待刪除照片"
# Google Photos 的 batchAddMediaItems 限制：「Request must have less than 50 items.」
ALBUM_BATCH_SIZE = 49

def move_items_to_trash_album(service, album_id):
    """把相簿內所有照片加入『待刪除照片』相簿（照片仍留在原相簿）。

    Library API 不能刪除照片，只能讓使用者之後在 Google 相簿中從這本相簿一次刪除。
    回傳 True 表示全部加入成功（或相簿本來就是空的），呼叫端才可以把照片移出原相簿；
    回傳 False 時不要移除，否則照片會變成不在任何相簿的孤兒。
    """
    headers = {
        "Content-Type": "application/json"
    }

    media_item_ids = get_media_items_in_album(service, album_id)

    if not media_item_ids:
        logging.warning(f"⚠️ 相簿 {album_id} 中無媒體項目，略過移動至『{TRASH_ALBUM_NAME}』相簿")
        return True

    deleted_album_id = get_or_create_album(service, TRASH_ALBUM_NAME)
    add_url = f"{API_BASE_URL}albums/{deleted_album_id}:batchAddMediaItems"

    for i in range(0, len(media_item_ids), ALBUM_BATCH_SIZE):
        batch = media_item_ids[i:i + ALBUM_BATCH_SIZE]
        response, content = service._http.request(
            uri=add_url,
            method="POST",
            body=json.dumps({"mediaItemIds": batch}),
            headers=headers
        )
        if response.status != 200:
            logging.error(f"❌ 加入『{TRASH_ALBUM_NAME}』失敗（第 {i // ALBUM_BATCH_SIZE + 1} 批）：{response.status} {content.decode()}")
            return False

    logging.info(f"✅ 已將 {len(media_item_ids)} 個項目加入『{TRASH_ALBUM_NAME}』相簿")
    return True

def remove_all_items_from_album(service, album_id, media_item_ids):
    url = f"{API_BASE_URL}albums/{album_id}:batchRemoveMediaItems"

    headers = {
        "Content-Type": "application/json"
    }

    get_or_create_album(service, "待刪除照片")
    batch_size = 49
    for i in range(0, len(media_item_ids), batch_size):
        batch = media_item_ids[i:i + batch_size]
        body = json.dumps({
            "mediaItemIds": batch
        })

        response, content = service._http.request(
            uri=url,
            method="POST",
            body=body,
            headers=headers
        )

        if response.status == 200:
            logging.error(f"成功移除媒體項目")
        else:
            logging.error("移除媒體項目失敗：%s %s", response.status, content.decode())
            break

def list_photos(service):
    photos = []
    nextPageToken = None
    while True:
        response = service.mediaItems().list(pageSize=50, pageToken=nextPageToken).execute()
        items = response.get('mediaItems', [])
        photos.extend(items)
        nextPageToken = response.get('nextPageToken')
        if not nextPageToken:
            break
    return photos

def upload_photo_bytes(creds, photo_path):
    mime_type = get_mime(photo_path)
    headers = {
        "Authorization": f"Bearer {creds.token}",
        "Content-type": "application/octet-stream",
        "X-Goog-Upload-Content-Type": mime_type,
        "X-Goog-Upload-Protocol": "raw"
    }
    with open(photo_path, "rb") as file:
        binary_data = file.read()

    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            response = requests.post(UPLOAD_PHOTO_BYTES_ENDPOINT, headers=headers, data=binary_data, timeout=UPLOAD_TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as e:
            error = e
        else:
            if response.status_code == 200:
                if attempt > 1:
                    logging.info("上傳 %s 第 %s 次嘗試成功", os.path.basename(photo_path), attempt)
                return response.text
            error = Exception(f"Upload failed: {response.status_code} - {response.text[:200]}")
            if response.status_code != 429 and response.status_code < 500:
                raise error
        if attempt == UPLOAD_ATTEMPTS:
            raise error
        wait = UPLOAD_BACKOFF_SECONDS * 2 ** (attempt - 1) + random.uniform(0, 1)
        logging.warning("上傳 %s 第 %s 次失敗（%s），%.0f 秒後重試",
                        os.path.basename(photo_path), attempt, describe_error(error), wait)
        time.sleep(wait)


def describe_error(e):
    """把例外整理成一行、可以分組的原因，給 log、告警與 DB 用（不含 URL、token）。"""
    text = str(e)
    if isinstance(e, requests.Timeout) or "timed out" in text:
        return "逾時（timeout）"
    if isinstance(e, requests.ConnectionError):
        return "連線中斷（ConnectionError）"
    if text.startswith("Upload failed: "):
        return "Google 回應 HTTP " + text.split()[2]
    return f"{type(e).__name__}: {text[:120]}"


def add_photos_to_album(creds, album_id, filename_token_mapping, file_names=None):
    """batchCreate 把已上傳的 bytes 建成照片並加進相簿。

    filename_token_mapping：{key: upload token}。key 預設就是檔名；檔名會重複時（iPhone 編號到 9999 會重來，
    同一批可能有兩張 IMG_9776.HEIC）改用不會重複的 key（例如 Synology item id），再用 file_names {key: 檔名}
    告訴 Google 檔名。

    回傳失敗清單 [(檔名, 原因)]。HTTP 200 不代表每張都成功：Google 會在
    newMediaItemResults 裡逐張回報 status，舊版只看 HTTP 狀態碼，個別失敗會被當成成功。
    """
    batch_size = 45
    headers = {
        "Content-type": "application/json",
        "Authorization": f"Bearer {creds.token}"
    }

    file_names = file_names or {}
    token_to_filename = {t: file_names.get(key, key) for key, t in filename_token_mapping.items()}
    tokens = list(token_to_filename)
    failures = []

    for i in range(0, len(tokens), batch_size):
        batch_tokens = tokens[i:i + batch_size]
        new_media_items = [{
            "description": "Uploaded via API",
            "simpleMediaItem": {
                "fileName": token_to_filename[token],
                "uploadToken": token
            }
        } for token in batch_tokens]

        request_body = {
            "albumId": album_id,
            "newMediaItems": new_media_items
        }

        response = requests.post(ADD_MEDIA_ITEMS_TO_ALBUM_ENDPOINT, json=request_body, headers=headers, timeout=API_TIMEOUT)
        if response.status_code != 200:
            raise Exception(f"Failed to add media items: {response.status_code} - {response.text}")

        results = response.json().get("newMediaItemResults", [])
        for result in results:
            status = result.get("status", {})
            # 成功時 status 是 {"message": "Success"}（沒有 code 或 code == 0）
            if status.get("code", 0) != 0:
                filename = token_to_filename.get(result.get("uploadToken"), "?")
                failures.append((filename, f"加進相簿失敗：{status.get('message', status.get('code'))}"))
    return failures

def delete_all_photos_from_album(creds, google_album_id):
    service = get_service(creds)
    media_ids = get_media_items_in_album(service, google_album_id)

    if media_ids:
        remove_all_items_from_album(service, google_album_id, media_ids)
        logging.error(f"✅ 已從相簿中移除所有媒體項目")
    else:
        logging.error("相簿已是空的。")

# def delete_photos_by_filename(creds, album_id, filenames):
#     service = get_service(creds)
#     photos = []
#     next_page_token = None

#     while True:
#         response = service.mediaItems().search(body={
#             "albumId": album_id,
#             "pageSize": 100,
#             "pageToken": next_page_token
#         }).execute()

#         items = response.get("mediaItems", [])
#         for item in items:
#             filename = item.get("filename")
#             media_id = item.get("id")
#             if filename in filenames:
#                 photos.append(media_id)

#         next_page_token = response.get("nextPageToken")
#         if not next_page_token:
#             break

#     logging.error(f"🗑️ 符合條件要刪除的照片ID數量：{len(photos)}")

#     for photo_id in photos:
#         try:
#             service.mediaItems().delete(mediaItemId=photo_id).execute()
#             logging.error(f"✅ 已刪除：{photo_id}")
#         except Exception as e:
#             logging.error(f"❌ 刪除失敗：{photo_id} - {e}")
