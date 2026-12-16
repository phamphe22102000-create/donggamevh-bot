import atexit
import csv
import hashlib
import hmac
import html
import io
import json
import os
import signal
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
QR_PATH = BASE_DIR / "assets" / "qr_donate.jpg"
DEFAULT_SHEET_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1F6RAR9lnbfTe4sq1YlQoQ3rumX6CYK04FOUZS9pR0IQ/export?format=csv&gid=262283105"
)
PAGE_SIZE = 8


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.replace("đ", "d").replace("Đ", "D").lower().strip()


@dataclass
class GameEntry:
    stt: str
    name: str
    link_slow: str
    link_fast: str
    note: str
    tag: str


class SheetCatalog:
    def __init__(self, csv_url: str, ttl_seconds: int = 60) -> None:
        self.csv_url = csv_url
        self.ttl_seconds = ttl_seconds
        self._items: list[GameEntry] = []
        self._last_fetch: float = 0.0

    def get_all(self, force: bool = False) -> list[GameEntry]:
        now = time.monotonic()
        if not force and self._items and (now - self._last_fetch) < self.ttl_seconds:
            return self._items
        try:
            req = urllib.request.Request(
                self.csv_url,
                headers={"User-Agent": "DongGameVHBot/1.0"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_csv = resp.read().decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(raw_csv))
            parsed: list[GameEntry] = []
            for idx, row in enumerate(reader, start=1):
                name = (row.get("Tên game") or "").strip()
                if not name:
                    continue
                stt = (row.get("STT") or str(idx)).strip()
                parsed.append(
                    GameEntry(
                        stt=stt,
                        name=name,
                        link_slow=(row.get("link_tai_cham") or "").strip(),
                        link_fast=(row.get("link_tai_nhanh") or "").strip(),
                        note=(row.get("ghi_chu") or "").strip(),
                        tag=(row.get("tag") or "").strip().lower(),
                    )
                )
            self._items = parsed
            self._last_fetch = now
        except Exception as exc:
            print(f"sheet fetch failed: {exc}")
            if not self._items:
                raise
        return self._items

    def filter_items(self, mode: str) -> list[GameEntry]:
        items = self.get_all()
        if mode == "hot":
            return [g for g in items if g.tag == "hot"]
        if mode == "new":
            tagged = [g for g in items if g.tag == "new"]
            return tagged if tagged else list(reversed(items[-5:]))
        return items

    def find_by_stt(self, stt: str) -> GameEntry | None:
        for g in self.get_all():
            if g.stt == stt:
                return g
        return None

    def search(self, query: str) -> list[GameEntry]:
        q = norm_text(query)
        if not q:
            return []
        return [g for g in self.get_all() if q in norm_text(g.name)]


class TgClient:
    def __init__(self, token: str) -> None:
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict | None = None, timeout: int = 35) -> dict:
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send_photo(
        self,
        chat_id: int,
        photo_path: Path,
        caption: str = "",
        reply_markup: dict | None = None,
    ) -> dict:
        boundary = f"----TgBoundary{uuid.uuid4().hex}"
        parts: list[bytes] = []

        def add_field(name: str, value: str) -> None:
            parts.append(f"--{boundary}\r\n".encode())
            parts.append(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            )

        add_field("chat_id", str(chat_id))
        if caption:
            add_field("caption", caption)
            add_field("parse_mode", "HTML")
        if reply_markup:
            add_field("reply_markup", json.dumps(reply_markup))

        parts.append(f"--{boundary}\r\n".encode())
        parts.append(
            f'Content-Disposition: form-data; name="photo"; filename="{photo_path.name}"\r\n'
            f"Content-Type: image/jpeg\r\n\r\n".encode()
        )
        parts.append(photo_path.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())

        body = b"".join(parts)
        req = urllib.request.Request(
            f"{self.base}/sendPhoto",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def log_line(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with (DATA_DIR / "bot.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class GistBackup:
    def __init__(self, token: str, gist_id: str) -> None:
        self.token = token.strip()
        self.gist_id = gist_id.strip()
        self.enabled = bool(self.token and self.gist_id)
        self._lock = threading.Lock()
        self._dirty = False
        self._last_flush = 0.0
        self._loaded_ok = False
        self._stats_ref: dict | None = None
        self._fmap_ref: dict | None = None

    def _request(self, method: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "DongGameVHBot/1.0",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"https://api.github.com/gists/{self.gist_id}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def load_all(self) -> tuple[dict | None, dict | None]:
        if not self.enabled:
            return None, None
        try:
            res = self._request("GET")
            files = res.get("files") or {}
            stats_data = None
            fmap_data = None
            if "stats.json" in files and files["stats.json"].get("content"):
                stats_data = json.loads(files["stats.json"]["content"])
            if "forward_map.json" in files and files["forward_map.json"].get("content"):
                fmap_data = json.loads(files["forward_map.json"]["content"])
            self._loaded_ok = True
            return stats_data, fmap_data
        except Exception as exc:
            log_line(f"gist load failed: {exc}")
            return None, None

    def bind(self, stats: dict, forward_map: dict) -> None:
        self._stats_ref = stats
        self._fmap_ref = forward_map
        if self.enabled:
            threading.Thread(target=self._loop, daemon=True).start()

    def mark_dirty(self) -> None:
        if self.enabled:
            with self._lock:
                self._dirty = True

    def flush_now(self) -> bool:
        if not self.enabled or self._stats_ref is None or self._fmap_ref is None:
            return False
        if not self._loaded_ok and not self._stats_ref.get("users"):
            return False
        with self._lock:
            stats_snap = json.dumps(self._stats_ref, ensure_ascii=False, indent=2)
            fmap_snap = json.dumps(self._fmap_ref, ensure_ascii=False, indent=2)
            self._dirty = False
            self._last_flush = time.monotonic()
        try:
            self._request(
                "PATCH",
                {
                    "files": {
                        "stats.json": {"content": stats_snap},
                        "forward_map.json": {"content": fmap_snap},
                    }
                },
            )
            return True
        except Exception as exc:
            log_line(f"gist flush failed: {exc}")
            with self._lock:
                self._dirty = True
            return False

    def _loop(self) -> None:
        while True:
            time.sleep(5)
            with self._lock:
                should_flush = self._dirty and (time.monotonic() - self._last_flush) >= 15
            if should_flush:
                self.flush_now()


AUTO_REPLIES: list[tuple[tuple[str, ...], str]] = [
    (
        ("cach cai", "huong dan cai", "cai dat", "cai sao", "ap patch", "file obb"),
        "📖 <b>HƯỚNG DẪN CÀI ĐẶT NHANH</b>\n\n"
        "1. Bấm vào game bạn cần trong Menu để lấy link tải (Google Drive hoặc TeraBox).\n"
        "2. Tải về, giải nén (nếu là file nén) và làm theo file hướng dẫn kèm bên trong.\n"
        "3. Nếu gặp lỗi cài đặt, hãy chụp màn hình và nhắn vào nhóm Zalo hoặc mục Báo lỗi.",
    ),
    (
        ("mat khau", "pass giai nen", "password"),
        "🔑 <b>MẬT KHẨU GIẢI NÉN</b>\n\n"
        "Nếu file có đặt mật khẩu, mật khẩu sẽ được ghi sẵn trong tệp hướng dẫn kèm file tải về "
        "hoặc trong thông báo của nhóm Zalo.",
    ),
    (
        ("mien phi", "mat tien", "gia bao nhieu", "thu phi", "co phi"),
        "🎁 Tất cả bản Việt hóa trên <b>Động Game VH</b> đều chia sẻ <b>miễn phí 100%</b>.\n"
        "Nếu thấy hay bạn có thể bấm <b>☕ Ủng hộ tùy tâm</b> trong Menu nhé!",
    ),
    (
        ("qua luot tai", "het luot", "gioi han drive", "terabox cham", "khong tai duoc"),
        "⚡ <b>MẸO TẢI FILE NHANH</b>\n\n"
        "• Nếu link Google Drive báo quá lượt tải: đăng nhập tài khoản Google → tạo bản sao về Drive của bạn rồi tải.\n"
        "• Hoặc thử dùng nút link dự phòng (TeraBox / Drive) còn lại trong trang chi tiết game.",
    ),
    (
        ("xin chao", "hello", "ad oi", "admin oi"),
        "👋 Chào bạn! Bấm Menu bên dưới để xem danh sách game, hoặc gõ thẳng <b>tên game</b> bạn muốn tìm nhé.",
    ),
]


def match_auto_reply(text: str) -> str | None:
    norm = norm_text(text)
    if norm in {"hi", "chao", "alo"}:
        return AUTO_REPLIES[-1][1]
    for keywords, reply in AUTO_REPLIES:
        if any(kw in norm for kw in keywords):
            return reply
    return None


class DongGameBot:
    def __init__(self, tg: TgClient, catalog: SheetCatalog, backup: GistBackup) -> None:
        self.tg = tg
        self.catalog = catalog
        self.backup = backup
        self.admin_chat_id = os.environ.get("ADMIN_CHAT_ID", "").strip()
        self.admin_username = os.environ.get("ADMIN_USERNAME", "").strip()
        self.zalo_url = os.environ.get("ZALO_URL", "").strip()
        self.user_state: dict[int, dict] = {}
        self.stats_path = DATA_DIR / "stats.json"
        self.forward_map_path = DATA_DIR / "forward_map.json"
        self.stats = load_json(
            self.stats_path,
            {"users": {}, "game_clicks": {}, "likes": {}, "reports": 0, "suggests": 0},
        )
        self.forward_map: dict[str, dict] = load_json(self.forward_map_path, {})
        remote_stats, remote_fmap = self.backup.load_all()
        if isinstance(remote_stats, dict):
            self._merge_stats(remote_stats)
            save_json(self.stats_path, self.stats)
        if isinstance(remote_fmap, dict):
            merged_fmap = {**remote_fmap, **self.forward_map}
            self.forward_map.clear()
            self.forward_map.update(merged_fmap)
            save_json(self.forward_map_path, self.forward_map)
        self.backup.bind(self.stats, self.forward_map)
        self.last_submit_ts: dict[int, float] = {}

    def _merge_stats(self, remote: dict) -> None:
        local_users = self.stats.setdefault("users", {})
        for uid, info in (remote.get("users") or {}).items():
            if uid not in local_users:
                local_users[uid] = info
        local_clicks = self.stats.setdefault("game_clicks", {})
        for gname, cnt in (remote.get("game_clicks") or {}).items():
            local_clicks[gname] = max(local_clicks.get(gname, 0), int(cnt))
        local_likes = self.stats.setdefault("likes", {})
        for gname, uids in (remote.get("likes") or {}).items():
            merged = list(dict.fromkeys(local_likes.get(gname, []) + list(uids)))
            local_likes[gname] = merged
        self.stats["reports"] = max(self.stats.get("reports", 0), int(remote.get("reports", 0)))
        self.stats["suggests"] = max(self.stats.get("suggests", 0), int(remote.get("suggests", 0)))

    def _persist_stats(self) -> None:
        save_json(self.stats_path, self.stats)
        self.backup.mark_dirty()

    def record_user(self, chat_id: int, first_name: str, username: str) -> None:
        users = self.stats.setdefault("users", {})
        uid = str(chat_id)
        now_ts = int(time.time())
        prev = users.get(uid)
        if (
            prev
            and prev.get("name") == first_name
            and prev.get("username") == username
            and (now_ts - int(prev.get("last_seen", 0))) < 3600
        ):
            return
        users[uid] = {
            "name": first_name,
            "username": username,
            "last_seen": now_ts,
        }
        self._persist_stats()

    def record_game_click(self, game_name: str) -> None:
        clicks = self.stats.setdefault("game_clicks", {})
        clicks[game_name] = clicks.get(game_name, 0) + 1
        self._persist_stats()

    def like_count(self, game_name: str) -> int:
        return len(self.stats.setdefault("likes", {}).get(game_name, []))

    def toggle_like(self, chat_id: int, game_name: str) -> tuple[bool, int]:
        likes_map = self.stats.setdefault("likes", {})
        users: list[int] = likes_map.setdefault(game_name, [])
        if chat_id in users:
            users.remove(chat_id)
            liked = False
        else:
            users.append(chat_id)
            liked = True
        self._persist_stats()
        return liked, len(users)

    def setup_commands(self) -> None:
        user_cmds = [
            {"command": "start", "description": "Mở Menu chính"},
            {"command": "hot", "description": "Game Việt hóa nổi bật"},
            {"command": "new", "description": "Game mới thêm"},
            {"command": "all", "description": "Tất cả game Việt hóa"},
            {"command": "search", "description": "Tìm game theo tên"},
            {"command": "donate", "description": "Ủng hộ tùy tâm"},
            {"command": "help", "description": "Hướng dẫn sử dụng"},
        ]
        admin_cmds = user_cmds + [
            {"command": "stats", "description": "[Admin] Xem thống kê bot"},
            {"command": "broadcast", "description": "[Admin] Gửi thông báo tới tất cả"},
            {"command": "reload", "description": "[Admin] Đồng bộ lại Google Sheet"},
        ]
        try:
            self.tg.call("setMyCommands", {"commands": user_cmds})
            if self.admin_chat_id:
                self.tg.call(
                    "setMyCommands",
                    {
                        "commands": admin_cmds,
                        "scope": {"type": "chat", "chat_id": int(self.admin_chat_id)},
                    },
                )
        except Exception as exc:
            log_line(f"setMyCommands failed: {exc}")

    def main_menu_payload(self, first_name: str) -> tuple[str, dict]:
        total = len(self.catalog.get_all())
        safe_name = html.escape(first_name or "bạn")
        text = (
            "🎮 <b>ĐỘNG GAME VIỆT HÓA ANDROID</b>\n\n"
            f"Xin chào <b>{safe_name}</b>!\n"
            f"📦 Hiện có <b>{total}</b> bản Việt hóa chia sẻ <b>miễn phí 100%</b>.\n\n"
            "Chọn mục bên dưới để xem danh sách game (hoặc gõ tên game để tìm):"
        )
        zalo_btn = (
            {"text": "👥 Nhóm Zalo", "url": self.zalo_url}
            if self.zalo_url.startswith("http")
            else {"text": "👥 Nhóm Zalo", "callback_data": "act:zalo"}
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "🆕 Mới thêm", "callback_data": "list:new:0"},
                    {"text": "🔥 Nổi bật", "callback_data": "list:hot:0"},
                    {"text": f"📚 Tất cả ({total})", "callback_data": "list:all:0"},
                ],
                [
                    {"text": "🔍 Tìm game", "callback_data": "act:search"},
                    {"text": "📝 Đề xuất game", "callback_data": "act:suggest"},
                    zalo_btn,
                ],
                [
                    {"text": "☕ Ủng hộ tùy tâm", "callback_data": "act:donate"},
                    {"text": "⚖️ Bản quyền / Gỡ bỏ", "callback_data": "act:dmca"},
                ],
                [
                    {"text": "💬 Báo link lỗi / Liên hệ Admin", "callback_data": "act:report"},
                ],
            ]
        }
        return text, keyboard

    def send_or_edit(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict,
        message_id: int | None = None,
    ) -> None:
        payload: dict = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": reply_markup,
            "disable_web_page_preview": True,
        }
        if message_id is not None:
            payload["message_id"] = message_id
            try:
                self.tg.call("editMessageText", payload)
                return
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", "ignore")
                if "message is not modified" in err_body:
                    return
                # Fallback to sendMessage (e.g., when previous message was a photo)
        self.tg.call("sendMessage", payload)

    def show_list(
        self, chat_id: int, mode: str, page: int, message_id: int | None = None
    ) -> None:
        titles = {
            "new": "🆕 <b>GAME MỚI THÊM</b>",
            "hot": "🔥 <b>GAME NỔI BẬT</b>",
            "all": "📚 <b>TẤT CẢ GAME VIỆT HÓA</b>",
        }
        items = self.catalog.filter_items(mode)
        total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        rows: list[list[dict]] = []
        for g in chunk:
            badge = "🔥 " if g.tag == "hot" else ("🆕 " if g.tag == "new" else "🎮 ")
            rows.append(
                [{"text": f"{badge}{g.name}", "callback_data": f"game:{g.stt}:{mode}:{page}"}]
            )

        nav: list[dict] = []
        if page > 0:
            nav.append({"text": "⬅️ Trước", "callback_data": f"list:{mode}:{page - 1}"})
        if page + 1 < total_pages:
            nav.append({"text": "Tiếp ➡️", "callback_data": f"list:{mode}:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}])

        header = titles.get(mode, "📚 <b>DANH SÁCH GAME</b>")
        body = (
            f"{header}\n"
            f"Tìm thấy <b>{len(items)}</b> game (trang {page + 1}/{total_pages}).\n\n"
            "Bấm vào tên game để xem chi tiết & link tải:"
        )
        self.send_or_edit(chat_id, body, {"inline_keyboard": rows}, message_id)

    def show_game(
        self,
        chat_id: int,
        stt: str,
        back_mode: str,
        back_page: int,
        message_id: int | None = None,
    ) -> None:
        g = self.catalog.find_by_stt(stt)
        if not g:
            self.send_or_edit(
                chat_id,
                "❌ Không tìm thấy game này (có thể vừa được cập nhật trên bảng).",
                {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
                message_id,
            )
            return

        self.record_game_click(g.name)
        likes = self.like_count(g.name)
        tag_label = "🔥 Nổi bật" if g.tag == "hot" else ("🆕 Mới thêm" if g.tag == "new" else "🎮 Phổ thông")
        text = (
            f"🎮 <b>{html.escape(g.name)}</b>\n"
            f"🏷️ Phân loại: <b>{tag_label}</b>   |   ❤️ <b>{likes}</b> thích\n\n"
            "Chọn link tải bên dưới. Cảm ơn bạn đã đồng hành!"
        )
        rows: list[list[dict]] = []
        if g.link_fast.startswith("http"):
            rows.append([{"text": "⚡ Tải nhanh (Google Drive)", "url": g.link_fast}])
        if g.link_slow.startswith("http"):
            rows.append([{"text": "🐢 Tải chậm (TeraBox)", "url": g.link_slow}])
        rows.append(
            [
                {"text": f"❤️ Thích ({likes})", "callback_data": f"like:{g.stt}:{back_mode}:{back_page}"},
                {"text": "💬 Báo link lỗi", "callback_data": f"report_game:{g.stt}"},
            ]
        )
        rows.append(
            [
                {"text": "⬅️ Danh sách", "callback_data": f"list:{back_mode}:{back_page}"},
                {"text": "🏠 Menu chính", "callback_data": "menu"},
            ]
        )
        self.send_or_edit(chat_id, text, {"inline_keyboard": rows}, message_id)

    def notify_admin(
        self,
        text: str,
        reply_target: dict | None = None,
    ) -> None:
        if not self.admin_chat_id:
            return
        try:
            res = self.tg.call(
                "sendMessage",
                {"chat_id": int(self.admin_chat_id), "text": text, "parse_mode": "HTML"},
            )
            admin_msg_id = res.get("result", {}).get("message_id")
            if admin_msg_id and reply_target:
                self.forward_map[str(admin_msg_id)] = reply_target
                if len(self.forward_map) > 500:
                    oldest = list(self.forward_map.keys())[:-500]
                    for k in oldest:
                        self.forward_map.pop(k, None)
                save_json(self.forward_map_path, self.forward_map)
                self.backup.mark_dirty()
        except Exception as exc:
            log_line(f"admin notify failed: {exc}")

    def is_admin(self, chat_id: int) -> bool:
        return bool(self.admin_chat_id and str(chat_id) == self.admin_chat_id)

    def handle_admin_reply(self, msg: dict, text: str) -> bool:
        reply_to = msg.get("reply_to_message")
        if not reply_to:
            return False
        target = self.forward_map.get(str(reply_to.get("message_id", "")))
        if not target:
            return False
        user_chat_id = target["chat_id"]
        user_name = html.escape(target.get("user", "người dùng"))
        try:
            self.tg.call(
                "sendMessage",
                {
                    "chat_id": user_chat_id,
                    "text": f"💬 <b>Phản hồi từ Admin:</b>\n\n{html.escape(text)}",
                    "parse_mode": "HTML",
                    "reply_markup": {
                        "inline_keyboard": [
                            [
                                {"text": "💬 Trả lời lại Admin", "callback_data": "act:reply_admin"},
                                {"text": "🏠 Menu chính", "callback_data": "menu"},
                            ]
                        ]
                    },
                },
            )
            self.tg.call(
                "sendMessage",
                {
                    "chat_id": msg["chat"]["id"],
                    "text": f"✅ Đã gửi phản hồi tới {user_name}.",
                },
            )
        except Exception as exc:
            log_line(f"admin reply failed: {exc}")
            self.tg.call(
                "sendMessage",
                {"chat_id": msg["chat"]["id"], "text": f"❌ Không gửi được: {exc}"},
            )
        return True

    def run_broadcast(self, admin_chat_id: int, msg_body: str) -> None:
        users = list(self.stats.get("users", {}).keys())
        ok = 0
        fail = 0
        for uid in users:
            try:
                self.tg.call(
                    "sendMessage",
                    {
                        "chat_id": int(uid),
                        "text": f"📢 <b>THÔNG BÁO TỪ ĐỘNG GAME VH</b>\n\n{html.escape(msg_body)}",
                        "parse_mode": "HTML",
                        "reply_markup": {
                            "inline_keyboard": [
                                [{"text": "🎮 Mở Menu Game", "callback_data": "menu"}]
                            ]
                        },
                    },
                )
                ok += 1
            except Exception:
                fail += 1
        self.tg.call(
            "sendMessage",
            {"chat_id": admin_chat_id, "text": f"📢 Broadcast xong: thành công {ok}/{len(users)}, lỗi {fail}."},
        )

    def handle_message(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        user = msg.get("from") or {}
        first_name = user.get("first_name") or user.get("username") or "bạn"
        username = user.get("username") or ""
        text = (msg.get("text") or "").strip()
        if not text:
            return

        self.record_user(chat_id, first_name, username)

        if self.is_admin(chat_id) and self.handle_admin_reply(msg, text):
            return

        if text.startswith("/start") or text.startswith("/menu"):
            self.user_state.pop(chat_id, None)
            body, kb = self.main_menu_payload(first_name)
            self.send_or_edit(chat_id, body, kb)
            return

        if text == "/hot":
            self.user_state.pop(chat_id, None)
            self.show_list(chat_id, "hot", 0)
            return

        if text == "/new":
            self.user_state.pop(chat_id, None)
            self.show_list(chat_id, "new", 0)
            return

        if text == "/all":
            self.user_state.pop(chat_id, None)
            self.show_list(chat_id, "all", 0)
            return

        if text == "/donate":
            kb = {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]}
            caption = (
                "☕ <b>ỦNG HỘ TÙY TÂM</b>\n\n"
                "Mọi đóng góp đều giúp duy trì kho Việt hóa miễn phí 100%. Cảm ơn bạn đã đồng hành!"
            )
            if QR_PATH.exists():
                self.tg.send_photo(chat_id, QR_PATH, caption=caption, reply_markup=kb)
            else:
                self.send_or_edit(chat_id, caption, kb)
            return

        if text == "/help":
            self.send_or_edit(
                chat_id,
                "❓ <b>HƯỚNG DẪN SỬ DỤNG</b>\n\n"
                "• Bấm <b>Menu</b> hoặc gõ <code>/start</code> để mở danh sách game.\n"
                "• Gõ thẳng <b>tên game</b> bất kỳ để tìm kiếm nhanh.\n"
                "• Dùng <code>/hot</code>, <code>/new</code>, <code>/all</code> để lọc nhanh.\n"
                "• Gõ <code>@donggamevh_bot tên_game</code> ở bất kỳ chat nào để chia sẻ nhanh.",
                {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
            )
            return

        if text.startswith("/search") or text.startswith("/s "):
            q = text.split(None, 1)[1].strip() if " " in text else ""
            if not q:
                self.send_or_edit(
                    chat_id,
                    "🔍 Gõ tên game bạn muốn tìm (ví dụ: <code>Naruto</code> hoặc <code>/search naruto</code>):",
                    {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
                )
                return
            text = q  # fall through to text search

        if text == "/id":
            self.tg.call("sendMessage", {"chat_id": chat_id, "text": f"chat_id: {chat_id}"})
            return

        if (text == "/broadcast" or text.startswith("/broadcast ")) and self.is_admin(chat_id):
            msg_body = text[len("/broadcast") :].strip()
            if not msg_body:
                self.user_state[chat_id] = {"type": "broadcast"}
                total_u = len(self.stats.get("users", {}))
                self.send_or_edit(
                    chat_id,
                    f"📢 <b>GỬI THÔNG BÁO TỚI {total_u} NGƯỜI DÙNG</b>\n\n"
                    "Hãy nhắn nội dung thông báo bạn muốn gửi (hoặc bấm Hủy):",
                    {"inline_keyboard": [[{"text": "❌ Hủy / Menu chính", "callback_data": "menu"}]]},
                )
                return
            self.run_broadcast(chat_id, msg_body)
            return

        if text == "/backup" and self.is_admin(chat_id):
            ok = self.backup.flush_now()
            total_u = len(self.stats.get("users", {}))
            msg_txt = (
                f"✅ Đã sao lưu {total_u} người dùng lên GitHub Gist."
                if ok
                else "⚠️ Chưa cấu hình GITHUB_TOKEN / GIST_ID hoặc sao lưu thất bại."
            )
            self.tg.call("sendMessage", {"chat_id": chat_id, "text": msg_txt})
            return

        if text == "/stats" and self.is_admin(chat_id):
            users_count = len(self.stats.get("users", {}))
            clicks: dict[str, int] = self.stats.get("game_clicks", {})
            total_clicks = sum(clicks.values())
            top_games = sorted(clicks.items(), key=lambda x: x[1], reverse=True)[:5]
            top_lines = "\n".join(
                f"  • {html.escape(name)}: <b>{cnt}</b> lượt" for name, cnt in top_games
            ) or "  (chưa có lượt bấm)"
            body = (
                "📊 <b>THỐNG KÊ BOT ĐỘNG GAME VH</b>\n\n"
                f"👥 Tổng người dùng: <b>{users_count}</b>\n"
                f"🎮 Tổng lượt xem game: <b>{total_clicks}</b>\n"
                f"📝 Đề xuất game: <b>{self.stats.get('suggests', 0)}</b>\n"
                f"🚨 Báo link lỗi: <b>{self.stats.get('reports', 0)}</b>\n\n"
                f"🔥 <b>Top game được bấm nhiều:</b>\n{top_lines}"
            )
            self.tg.call(
                "sendMessage",
                {"chat_id": chat_id, "text": body, "parse_mode": "HTML"},
            )
            return

        if text == "/reload":
            items = self.catalog.get_all(force=True)
            self.tg.call(
                "sendMessage",
                {"chat_id": chat_id, "text": f"Đã đồng bộ lại Google Sheet: {len(items)} game."},
            )
            return

        # User replies directly to an Admin message in Telegram
        reply_to = msg.get("reply_to_message")
        if (
            not self.is_admin(chat_id)
            and reply_to
            and (reply_to.get("text") or "").startswith("💬 Phản hồi từ Admin:")
        ):
            self.user_state[chat_id] = {"type": "chat_admin", "expires": time.monotonic() + 900}

        state = self.user_state.get(chat_id)
        if state and state.get("expires", float("inf")) < time.monotonic():
            self.user_state.pop(chat_id, None)
            state = None

        if state:
            kind = state["type"]
            if kind == "broadcast" and self.is_admin(chat_id):
                self.user_state.pop(chat_id, None)
                self.run_broadcast(chat_id, text)
                return
            now = time.monotonic()
            last = self.last_submit_ts.get(chat_id, 0.0)
            cooldown = 2 if kind == "chat_admin" else 30
            if not self.is_admin(chat_id) and (now - last) < cooldown:
                wait_s = max(1, int(cooldown - (now - last)))
                self.send_or_edit(
                    chat_id,
                    f"⏳ Vui lòng đợi <b>{wait_s}s</b> rồi gửi tiếp.",
                    {"inline_keyboard": [[{"text": "✅ Kết thúc chat / Menu", "callback_data": "menu"}]]},
                )
                return
            self.last_submit_ts[chat_id] = now

            if kind == "chat_admin":
                state["expires"] = now + 900
            else:
                self.user_state.pop(chat_id, None)

            game_name = state.get("game_name", "")
            record = {
                "ts": int(time.time()),
                "chat_id": chat_id,
                "user": first_name,
                "username": username,
                "type": kind,
                "game_name": game_name,
                "content": text,
            }
            target_file = DATA_DIR / ("requests.jsonl" if kind == "suggest" else "reports.jsonl")
            append_jsonl(target_file, record)
            if kind in ("suggest", "report"):
                stat_key = "suggests" if kind == "suggest" else "reports"
                self.stats[stat_key] = self.stats.get(stat_key, 0) + 1
                self._persist_stats()

            prefix = (
                "📝 ĐỀ XUẤT GAME MỚI"
                if kind == "suggest"
                else ("💬 TIN NHẮN HỖ TRỢ" if kind == "chat_admin" else "🚨 BÁO LINK LỖI / LIÊN HỆ")
            )
            game_line = f"\n🎮 Game: <b>{html.escape(game_name)}</b>" if game_name else ""
            user_tag = f"@{username}" if username else f"id:{chat_id}"
            self.notify_admin(
                f"<b>{prefix}</b>{game_line}\n"
                f"👤 Từ: {html.escape(first_name)} ({html.escape(user_tag)})\n"
                f"💬 Nội dung: {html.escape(text)}\n\n"
                "<i>(Reply trực tiếp tin nhắn này để trả lời người dùng)</i>",
                reply_target={"chat_id": chat_id, "user": first_name, "game_name": game_name},
            )
            tip = ""
            if kind == "report" and any(
                k in norm_text(text) for k in ("die", "loi", "khong tai", "drive", "terabox")
            ):
                tip = (
                    "\n\n💡 <i>Mẹo: Trong lúc chờ Admin kiểm tra, nếu 1 link gặp sự cố "
                    "bạn hãy thử link còn lại (Google Drive / TeraBox) nhé.</i>"
                )
            if kind == "chat_admin":
                self.send_or_edit(
                    chat_id,
                    "✅ Đã chuyển tới Admin. Bạn có thể nhắn tiếp hoặc bấm nút bên dưới để quay lại Menu:",
                    {"inline_keyboard": [[{"text": "✅ Kết thúc chat / Menu chính", "callback_data": "menu"}]]},
                )
            else:
                self.send_or_edit(
                    chat_id,
                    f"✅ Đã ghi nhận và gửi tới Admin. Cảm ơn bạn!{tip}",
                    {
                        "inline_keyboard": [
                            [
                                {"text": "💬 Nhắn tiếp cho Admin", "callback_data": "act:reply_admin"},
                                {"text": "🏠 Menu chính", "callback_data": "menu"},
                            ]
                        ]
                    },
                )
            return

        # Text search against game catalog first
        matches = self.catalog.search(text)
        if matches:
            rows = [
                [{"text": f"🎮 {g.name}", "callback_data": f"game:{g.stt}:all:0"}]
                for g in matches[:10]
            ]
            rows.append([{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}])
            self.send_or_edit(
                chat_id,
                f"🔍 Tìm thấy <b>{len(matches)}</b> game khớp với <code>{html.escape(text)}</code>:",
                {"inline_keyboard": rows},
            )
            return

        # Auto-reply by keyword FAQ
        auto_msg = match_auto_reply(text)
        if auto_msg:
            self.send_or_edit(
                chat_id,
                auto_msg,
                {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
            )
            return

        self.send_or_edit(
            chat_id,
            f"Không tìm thấy game nào tên <code>{html.escape(text)}</code>.\n"
            "Bạn có thể mở Menu để xem danh sách hoặc gửi đề xuất Việt hóa.",
            {
                "inline_keyboard": [
                    [{"text": "📝 Đề xuất game Việt Hóa", "callback_data": "act:suggest"}],
                    [{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}],
                ]
            },
        )

    def handle_callback(self, cb: dict) -> None:
        cb_id = cb["id"]
        msg = cb.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")
        user = cb.get("from") or {}
        first_name = user.get("first_name") or user.get("username") or "bạn"
        data = cb.get("data") or ""

        try:
            self.tg.call("answerCallbackQuery", {"callback_query_id": cb_id})
        except Exception:
            pass

        if not chat_id:
            return

        self.record_user(chat_id, first_name, user.get("username") or "")

        if data == "menu":
            self.user_state.pop(chat_id, None)
            body, kb = self.main_menu_payload(first_name)
            self.send_or_edit(chat_id, body, kb, message_id)
            return

        if data.startswith("list:"):
            _, mode, page_s = data.split(":", 2)
            self.show_list(chat_id, mode, int(page_s), message_id)
            return

        if data.startswith("game:"):
            _, stt, back_mode, back_page = data.split(":", 3)
            self.show_game(chat_id, stt, back_mode, int(back_page), message_id)
            return

        if data.startswith("like:"):
            _, stt, back_mode, back_page = data.split(":", 3)
            g = self.catalog.find_by_stt(stt)
            if g:
                liked, count = self.toggle_like(chat_id, g.name)
                try:
                    self.tg.call(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": cb_id,
                            "text": f"❤️ Đã thích ({count})" if liked else f"💔 Đã bỏ thích ({count})",
                        },
                    )
                except Exception:
                    pass
                self.show_game(chat_id, stt, back_mode, int(back_page), message_id)
            return

        if data == "act:search":
            self.user_state.pop(chat_id, None)
            self.send_or_edit(
                chat_id,
                "🔍 <b>TÌM KIẾM GAME</b>\n\n"
                "Hãy gõ <b>tên game</b> bạn muốn tìm thẳng vào khung chat (không phân biệt hoa thường hay dấu).\n"
                "Ví dụ: <code>naruto</code>, <code>dota</code>, <code>afk</code>...",
                {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
                message_id,
            )
            return

        if data == "act:suggest":
            self.user_state[chat_id] = {"type": "suggest"}
            self.send_or_edit(
                chat_id,
                "📝 <b>ĐỀ XUẤT GAME VIỆT HÓA</b>\n\n"
                "Hãy nhắn <b>tên game</b> (và link Google Play/APK nếu có) vào đây:",
                {"inline_keyboard": [[{"text": "❌ Hủy / Menu chính", "callback_data": "menu"}]]},
                message_id,
            )
            return

        if data == "act:reply_admin":
            self.user_state[chat_id] = {"type": "chat_admin", "expires": time.monotonic() + 900}
            self.send_or_edit(
                chat_id,
                "💬 <b>ĐANG CHAT VỚI ADMIN</b>\n\n"
                "Mọi tin nhắn bạn gửi bây giờ sẽ chuyển thẳng tới Admin (có thể nhắn nhiều tin liên tiếp).\n"
                "Bấm nút bên dưới khi muốn quay lại tìm game:",
                {"inline_keyboard": [[{"text": "✅ Kết thúc chat / Menu chính", "callback_data": "menu"}]]},
                message_id,
            )
            return

        if data == "act:report" or data.startswith("report_game:"):
            game_name = ""
            if data.startswith("report_game:"):
                g = self.catalog.find_by_stt(data.split(":", 1)[1])
                if g:
                    game_name = g.name
            self.user_state[chat_id] = {"type": "report", "game_name": game_name}
            admin_line = (
                f"\nHoặc nhắn trực tiếp: {html.escape(self.admin_username)}"
                if self.admin_username
                else ""
            )
            target_line = f" cho <b>{html.escape(game_name)}</b>" if game_name else ""
            self.send_or_edit(
                chat_id,
                f"💬 <b>BÁO LINK LỖI / LIÊN HỆ ADMIN</b>\n\n"
                f"Hãy mô tả lỗi{target_line} vào khung chat (ví dụ: link Drive/TeraBox bị die):{admin_line}",
                {"inline_keyboard": [[{"text": "❌ Hủy / Menu chính", "callback_data": "menu"}]]},
                message_id,
            )
            return

        if data == "act:zalo":
            self.send_or_edit(
                chat_id,
                "👥 <b>NHÓM ZALO</b>\n\nChưa cấu hình <code>ZALO_URL</code> trong file <code>.env</code>.",
                {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
                message_id,
            )
            return

        if data == "act:donate":
            kb = {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]}
            caption = (
                "☕ <b>ỦNG HỘ TÙY TÂM</b>\n\n"
                "Mọi đóng góp đều giúp duy trì kho Việt hóa miễn phí 100%. Cảm ơn bạn đã đồng hành!"
            )
            if QR_PATH.exists():
                self.tg.send_photo(chat_id, QR_PATH, caption=caption, reply_markup=kb)
            else:
                self.send_or_edit(chat_id, caption, kb, message_id)
            return

        if data == "act:dmca":
            self.send_or_edit(
                chat_id,
                "⚖️ <b>BẢN QUYỀN / GỠ BỎ (DMCA)</b>\n\n"
                "Các bản Việt hóa trên bot là bản dịch cộng đồng chia sẻ miễn phí, "
                "không thương mại hóa. Nếu bạn là chủ sở hữu bản quyền và muốn gỡ bỏ nội dung, "
                "vui lòng bấm <b>Báo link lỗi / Liên hệ Admin</b> để được xử lý trong 24h.",
                {"inline_keyboard": [[{"text": "🏠 Quay lại Menu chính", "callback_data": "menu"}]]},
                message_id,
            )


    def handle_inline_query(self, iq: dict) -> None:
        iq_id = iq["id"]
        query = (iq.get("query") or "").strip()
        items = self.catalog.search(query) if query else self.catalog.get_all()
        results: list[dict] = []
        for g in items[:15]:
            buttons: list[list[dict]] = []
            if g.link_fast.startswith("http"):
                buttons.append([{"text": "⚡ Tải nhanh (Google Drive)", "url": g.link_fast}])
            if g.link_slow.startswith("http"):
                buttons.append([{"text": "🐢 Tải chậm (TeraBox)", "url": g.link_slow}])
            tag_label = "🔥 Nổi bật" if g.tag == "hot" else ("🆕 Mới thêm" if g.tag == "new" else "🎮 Phổ thông")
            results.append(
                {
                    "type": "article",
                    "id": f"game_{g.stt}",
                    "title": g.name,
                    "description": f"{tag_label} • Chia sẻ miễn phí 100%",
                    "input_message_content": {
                        "message_text": (
                            f"🎮 <b>{html.escape(g.name)}</b>\n"
                            f"🏷️ Phân loại: <b>{tag_label}</b>\n"
                            "📦 Chia sẻ miễn phí tại @donggamevh_bot"
                        ),
                        "parse_mode": "HTML",
                    },
                    "reply_markup": {"inline_keyboard": buttons},
                }
            )
        try:
            self.tg.call(
                "answerInlineQuery",
                {"inline_query_id": iq_id, "results": results, "cache_time": 30},
            )
        except Exception as exc:
            log_line(f"inline query failed: {exc}")


def dispatch_update(bot: DongGameBot, upd: dict) -> None:
    if "callback_query" in upd:
        bot.handle_callback(upd["callback_query"])
    elif "inline_query" in upd:
        bot.handle_inline_query(upd["inline_query"])
    elif "message" in upd:
        bot.handle_message(upd["message"])


def run_webhook(
    tg: TgClient,
    bot: DongGameBot,
    webhook_base: str,
    port: int,
    secret: str,
) -> None:
    webhook_url = f"{webhook_base.rstrip('/')}/webhook"
    tg.call(
        "setWebhook",
        {
            "url": webhook_url,
            "secret_token": secret,
            "drop_pending_updates": False,
        },
    )
    log_line(f"webhook active: {webhook_url} on port {port}")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path in ("/", "/health", "/healthz"):
                payload = json.dumps({"ok": True, "games": len(bot.catalog.get_all())}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path != "/webhook":
                self.send_response(404)
                self.end_headers()
                return
            header_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(header_secret, secret):
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            self.send_response(200)
            self.end_headers()
            try:
                upd = json.loads(raw.decode("utf-8"))
                threading.Thread(target=dispatch_update, args=(bot, upd), daemon=True).start()
            except Exception as exc:
                log_line(f"webhook update error: {exc}")

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()


def main() -> None:
    load_env(BASE_DIR / ".env")
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN not set in .env or environment.")

    sheet_url = os.environ.get("SHEET_URL", "").strip() or DEFAULT_SHEET_URL
    ttl = int(os.environ.get("CACHE_TTL", "60") or "60")

    tg = TgClient(token)
    catalog = SheetCatalog(sheet_url, ttl_seconds=ttl)
    backup = GistBackup(
        os.environ.get("GITHUB_TOKEN", ""),
        os.environ.get("GIST_ID", ""),
    )
    bot = DongGameBot(tg, catalog, backup)
    atexit.register(backup.flush_now)

    def _on_sigterm(_signum: int, _frame: object) -> None:
        backup.flush_now()
        raise SystemExit(0)

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_sigterm)

    me = tg.call("getMe")["result"]
    bot.setup_commands()
    items = catalog.get_all(force=True)
    log_line(f"online: @{me['username']} (id={me['id']}) | loaded {len(items)} games from sheet")

    webhook_base = (
        os.environ.get("WEBHOOK_URL", "").strip()
        or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    )
    if webhook_base:
        port = int(os.environ.get("PORT", "10000") or "10000")
        secret = (
            os.environ.get("WEBHOOK_SECRET", "").strip()
            or hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
        )
        run_webhook(tg, bot, webhook_base, port, secret)
        return

    tg.call("deleteWebhook", {"drop_pending_updates": False})
    offset = 0
    while True:
        try:
            res = tg.call("getUpdates", {"offset": offset, "timeout": 30}, timeout=40)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                dispatch_update(bot, upd)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "ignore")
            log_line(f"http error {exc.code}: {body}")
            if exc.code == 429:
                try:
                    retry = json.loads(body).get("parameters", {}).get("retry_after", 5)
                    time.sleep(int(retry))
                    continue
                except Exception:
                    pass
            time.sleep(3)
        except Exception as exc:
            log_line(f"poll error: {exc}")
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback
        log_line(f"FATAL: {exc}\n{traceback.format_exc()}")
        raise
