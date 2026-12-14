"""Fetch and cache App Store artwork via public iTunes Lookup API (no Apple ID)."""

from __future__ import annotations

import hashlib
import os
import json
import re
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from apprestore_core import __version__, public_http
from PySide6.QtCore import Property, QByteArray, QBuffer, QIODevice, QObject, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPixmap

USER_AGENT = f"AppRestoreGUI/{__version__} (+https://github.com/J3ckJ/AppRestore)"
LOOKUP = "https://itunes.apple.com/lookup"


def _valid_image(data: bytes) -> bool:
    # Inspect the header before allowing Qt to allocate the decoded image.
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        return False
    reader = QImageReader(buffer)
    size = reader.size()
    return (bytes(reader.format()).lower() in (b"png", b"jpeg", b"webp")
            and 0 < size.width() <= 2048 and 0 < size.height() <= 2048)


def _cached_image(path: Path) -> bool:
    try:
        return (not path.is_symlink() and path.is_file() and 64 < path.stat().st_size <= 4 * 1024 * 1024
                and _valid_image(path.read_bytes()))
    except OSError:
        return False


def default_cache_dir() -> Path:
    try:
        from apprestore_core.paths import cache_dir

        root = cache_dir() / "artwork"
    except Exception:
        root = Path.home() / ".cache" / "apprestore" / "artwork"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_key(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:180]


class ArtworkCache:
    def __init__(self, cache_dir: Path | None = None, timeout: float = 12.0) -> None:
        self.cache_dir = cache_dir or default_cache_dir()
        self.timeout = timeout
        self._meta_path = self.cache_dir / "index-v2.json"
        self._index: dict[str, Any] = {}
        self._metadata_lock = threading.RLock()
        if self._meta_path.is_file():
            try:
                self._index = json.loads(self._meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._index = {}
        if not isinstance(self._index, dict):
            self._index = {}

    def _write_cache(self, path: Path, data: bytes) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.cache_dir, prefix=".art-", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _save_index(self) -> None:
        try:
            with self._metadata_lock:
                self._write_cache(self._meta_path, json.dumps(self._index, ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass

    def _http_get(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        catalog = url.startswith(LOOKUP + "?")
        hosts = (public_http.ITUNES,) if catalog else (".mzstatic.com",)
        if url.startswith("https://t0.gstatic.com/") and os.environ.get("APPRESTORE_EXTERNAL_ICONS") == "1":
            hosts = ("t0.gstatic.com",)
        with public_http.open_public(req, timeout=self.timeout, hosts=hosts) as resp:
            data = public_http.read_limited(resp, 4 * 1024 * 1024)
        if not catalog and not _valid_image(data):
            raise ValueError("invalid artwork")
        return data

    def _fresh(self, key: str) -> bool:
        entry = self._index.get(key)
        if not isinstance(entry, dict) or "artwork" not in entry:
            return False
        stamp = self._index.get("timestamp:" + key)
        ttl = 86400 if entry["artwork"] else 1800
        return isinstance(stamp, (int, float)) and 0 <= time.time() - stamp < ttl

    def _record(self, key: str, entry: dict) -> None:
        self._index[key] = entry
        self._index["timestamp:" + key] = time.time()

    def lookup(
        self,
        *,
        bundle_id: str | None = None,
        store_id: str | None = None,
        country: str = "us",
    ) -> dict[str, Any] | None:
        with self._metadata_lock:
            return self._lookup(bundle_id=bundle_id, store_id=store_id, country=country)

    def _lookup(
        self, *, bundle_id: str | None, store_id: str | None, country: str,
    ) -> dict[str, Any] | None:
        params: dict[str, str] = {"country": country}
        key: str
        if store_id:
            params["id"] = str(store_id)
            key = f"id:{store_id}:{country}"
        elif bundle_id:
            params["bundleId"] = bundle_id
            key = f"bundle:{bundle_id}:{country}"
        else:
            return None
        cached = self._index.get(key)
        # A stored miss ({"artwork": None}) is an answer too. Re-fetching it
        # made every delisted icon wait on two iTunes lookups.
        if self._fresh(key):
            return cached
        try:
            raw = self._http_get(f"{LOOKUP}?{urllib.parse.urlencode(params)}")
            payload = public_http.parse_json(raw)
            public_http.result_rows(payload)
        except (ValueError, OSError):
            return cached if isinstance(cached, dict) else None
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            return None
        results = payload["results"]
        if not results:
            self._record(key, {"artwork": None})
            self._save_index()
            return self._index[key]
        if len(results) != 1 or not isinstance(results[0], dict):
            return None
        item = results[0]
        if store_id and str(item.get("trackId")) != str(store_id):
            return None
        if bundle_id and str(item.get("bundleId")).casefold() != bundle_id.casefold():
            return None
        info = {
            "artwork": item.get("artworkUrl512")
            or item.get("artworkUrl100")
            or item.get("artworkUrl60"),
            "name": item.get("trackName") or item.get("trackCensoredName"),
            "bundleId": item.get("bundleId"),
            "trackId": str(item.get("trackId") or "") or None,
        }
        self._record(key, info)
        self._save_index()
        return info

    def prime_store_ids(self, store_ids: list[str]) -> None:
        with self._metadata_lock:
            self._prime_store_ids(store_ids)

    def _prime_store_ids(self, store_ids: list[str]) -> None:
        """Fill the artwork index for many store ids in one lookup per country.

        The open sheet used to ask iTunes once per icon. A miss then waited
        out the timeout twice (RU, then US) before the site mark was tried.
        """

        ids: list[str] = []
        seen: set[str] = set()
        for raw in store_ids:
            sid = str(raw or "")
            if sid.isdigit() and sid not in seen:
                seen.add(sid)
                ids.append(sid)
        if not ids:
            return
        for country in ("ru", "us"):
            missing = [
                sid for sid in ids
                if not self._fresh(f"id:{sid}:{country}")
            ]
            for start in range(0, len(missing), 40):
                self._prime_chunk(missing[start:start + 40], country)

    def _prime_chunk(self, ids: list[str], country: str) -> None:
        params = urllib.parse.urlencode({"id": ",".join(ids), "country": country})
        try:
            raw = self._http_get(f"{LOOKUP}?{params}")
            payload = public_http.parse_json(raw)
            public_http.result_rows(payload)
        except (ValueError, OSError):
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            return
        received = [str(item.get("trackId") or "") for item in payload["results"]]
        if len(set(received)) != len(received) or any(i not in ids for i in received):
            return
        found: set[str] = set()
        for item in payload["results"]:
            if not isinstance(item, dict):
                continue
            track = str(item.get("trackId") or "")
            if track not in ids:
                continue
            found.add(track)
            self._record(f"id:{track}:{country}", {
                "artwork": item.get("artworkUrl512")
                or item.get("artworkUrl100")
                or item.get("artworkUrl60"),
                "name": item.get("trackName") or item.get("trackCensoredName"),
                "bundleId": item.get("bundleId"),
                "trackId": track or None,
            })
        for sid in ids:
            if sid not in found:
                self._record(f"id:{sid}:{country}", {"artwork": None})
        self._save_index()

    def local_path_for(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        leaf = _safe_key(url.split("/")[-1].split("?")[0])[:90] or "icon"
        if not leaf.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            leaf += ".jpg"
        return self.cache_dir / f"{digest}-{leaf}"

    def fetch_file(self, url: str) -> Path | None:
        try:
            public_http.checked_host(url, (".mzstatic.com",))
        except ValueError:
            return None
        path = self.local_path_for(url)
        if _cached_image(path):
            return path
        try:
            data = self._http_get(url)
        except (ValueError, OSError):
            return None
        try:
            self._write_cache(path, data)
        except OSError:
            return None
        return path

    def pixmap_for_app(
        self,
        *,
        bundle_id: str | None = None,
        store_id: str | None = None,
        name: str = "",
        size: int = 40,
    ) -> QPixmap:
        info = self.lookup(bundle_id=bundle_id, store_id=store_id)
        if info and info.get("artwork"):
            path = self.fetch_file(str(info["artwork"]))
            if path and path.is_file():
                image = QImage(str(path))
                if not image.isNull():
                    return _rounded_pixmap(image, size)
        return placeholder_pixmap(name or bundle_id or "App", size)

    def cached_pixmap(
        self,
        *,
        bundle_id: str | None = None,
        store_id: str | None = None,
        name: str = "",
        size: int = 40,
    ) -> QPixmap:
        """Icon from the local cache. Never touches the network."""
        info: dict[str, Any] | None = None
        if store_id:
            cached = self._index.get(f"id:{store_id}:us")
            if isinstance(cached, dict):
                info = cached
        if info is None and bundle_id:
            cached = self._index.get(f"bundle:{bundle_id}:us")
            if isinstance(cached, dict):
                info = cached
        artwork = info.get("artwork") if info else None
        if isinstance(artwork, str) and artwork:
            path = self.local_path_for(artwork)
            if _cached_image(path):
                image = QImage(str(path))
                if not image.isNull():
                    return _rounded_pixmap(image, size)
        return placeholder_pixmap(name or bundle_id or "App", size)

    def artwork_info(
        self,
        *,
        store_id: str = "",
        bundle_id: str = "",
    ) -> dict[str, Any] | None:
        if store_id.isdigit():
            for country in ("ru", "us"):
                info = self.lookup(store_id=store_id, country=country)
                if info and info.get("artwork"):
                    return info
        bundle = bundle_id or (store_id if store_id and not store_id.isdigit() else "")
        if bundle:
            for country in ("ru", "us"):
                info = self.lookup(bundle_id=bundle, country=country)
                if info and info.get("artwork"):
                    return info
        return None

    def _favicon_file(self, domain: str) -> Path | None:
        if os.environ.get("APPRESTORE_EXTERNAL_ICONS") != "1":
            return None
        domain = domain.strip().lower()
        if not domain or "/" in domain or " " in domain:
            return None
        dest = self.cache_dir / f"site-{_safe_key(domain)}.img"
        if _cached_image(dest):
            cached = QImage(str(dest))
            if not cached.isNull() and min(cached.width(), cached.height()) >= 96:
                return dest
        page = urllib.parse.quote(f"https://{domain}", safe="")
        url = (
            "https://t0.gstatic.com/faviconV2?client=SOCIAL&type=FAVICON"
            f"&fallback_opts=TYPE,SIZE,URL&url={page}&size=256"
        )
        try:
            data = self._http_get(url)
        except (ValueError, OSError):
            return None
        image = QImage()
        if not image.loadFromData(QByteArray(data)):
            return None
        if min(image.width(), image.height()) < 96:
            return None
        try:
            self._write_cache(dest, data)
        except OSError:
            return None
        return dest

    def rounded_icon_file(
        self,
        *,
        store_id: str = "",
        bundle_id: str = "",
        site: str = "",
        icon_url: str = "",
        size: int = 192,
    ) -> Path | None:
        """A squircle PNG for one app.

        Apple's artwork first, then a direct ``icon_url``, then the public
        site mark. The neutral placeholder is what the window draws when
        all three miss.
        """

        source: Path | None = None
        info = self.artwork_info(store_id=store_id, bundle_id=bundle_id)
        artwork = info.get("artwork") if info else None
        if isinstance(artwork, str) and artwork:
            source = self.fetch_file(artwork)
        if source is None and icon_url.startswith("https://"):
            source = self.fetch_file(icon_url)
        if source is None and site:
            source = self._favicon_file(site)
        if source is None:
            return None
        digest = hashlib.sha256(f"v3|{source}|{size}".encode("utf-8")).hexdigest()[:16]
        dest = self.cache_dir / f"round-{digest}.png"
        if _cached_image(dest):
            return dest
        image = QImage(str(source))
        if image.isNull():
            return None
        rounded = _as_icon(image, size)
        if rounded.isNull():
            return None
        from PySide6.QtCore import QBuffer, QIODevice

        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not rounded.save(buffer, "PNG"):
            return None
        try:
            self._write_cache(dest, bytes(buffer.data()))
        except OSError:
            return None
        return dest


def _rounded_pixmap(image: QImage, size: int) -> QPixmap:
    scaled = image.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - size) // 2)
    y = max(0, (scaled.height() - size) // 2)
    cropped = scaled.copy(x, y, size, size)
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    radius = size * 0.225
    path.addRoundedRect(0, 0, size, size, radius, radius)
    painter.setClipPath(path)
    painter.drawImage(0, 0, cropped)
    painter.end()
    return out


_PLACEHOLDER_COLORS = [
    "#E8873A",
    "#34C759",
    "#AF52DE",
    "#30B0C7",
    "#FF2D55",
    "#007AFF",
    "#5856D6",
    "#FF9500",
]


def placeholder_pixmap(label: str, size: int = 40) -> QPixmap:
    color = _PLACEHOLDER_COLORS[sum(ord(c) for c in label) % len(_PLACEHOLDER_COLORS)]
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    radius = size * 0.225
    path.addRoundedRect(0.5, 0.5, size - 1, size - 1, radius, radius)
    painter.fillPath(path, QColor(color))
    painter.setPen(QColor(255, 255, 255, 230))
    glyph = (label.strip()[:1] or "?").upper()
    from PySide6.QtGui import QFont

    font = QFont()
    font.setPixelSize(max(12, int(size * 0.42)))
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(out.rect(), int(Qt.AlignmentFlag.AlignCenter), glyph)
    painter.end()
    return out


def _as_icon(image: QImage, size: int) -> QImage:
    """Round a store icon. A mark on a white field gets a light tile first."""

    src = image.convertToFormat(QImage.Format.Format_ARGB32)
    width = src.width()
    height = src.height()
    if width < 2 or height < 2:
        return _rounded_image(src, size)
    samples = (
        src.pixelColor(1, 1),
        src.pixelColor(width - 2, 1),
        src.pixelColor(1, height - 2),
        src.pixelColor(width - 2, height - 2),
    )
    on_white = all(
        color.alpha() > 200 and color.red() > 235 and color.green() > 235 and color.blue() > 235
        for color in samples
    )
    if not on_white:
        return _rounded_image(src, size)
    knocked = src.copy()
    for y in range(height):
        for x in range(width):
            color = knocked.pixelColor(x, y)
            if color.red() > 242 and color.green() > 242 and color.blue() > 242:
                color.setAlpha(0)
                knocked.setPixelColor(x, y, color)
    plate = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    plate.fill(QColor("#E4E4EA"))
    painter = QPainter(plate)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    glyph_side = int(size * 0.78)
    glyph = knocked.scaled(
        glyph_side,
        glyph_side,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    painter.drawImage((size - glyph.width()) // 2, (size - glyph.height()) // 2, glyph)
    painter.end()
    return _rounded_image(plate, size)


def _rounded_image(image: QImage, size: int) -> QImage:
    scaled = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied).scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - size) // 2)
    y = max(0, (scaled.height() - size) // 2)
    cropped = scaled.copy(x, y, size, size)
    out = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    radius = size * 0.225
    path.addRoundedRect(0, 0, size, size, radius, radius)
    painter.setClipPath(path)
    painter.drawImage(0, 0, cropped)
    painter.end()
    return out


def _icon_parts(item: tuple[str, ...]) -> tuple[str, str, str, str]:
    store_id = str(item[0] or "") if item else ""
    bundle_id = str(item[1] or "") if len(item) > 1 else ""
    site = str(item[2] or "") if len(item) > 2 else ""
    icon_url = str(item[3] or "") if len(item) > 3 else ""
    return store_id, bundle_id, site, icon_url


def _icon_token(store_id: str, bundle_id: str, site: str, icon_url: str) -> str:
    return f"{store_id}|{bundle_id}|{site}|{icon_url}"


class IconBook(QObject):
    """Local icon files for the Quick UI. Lookup never blocks the window.

    A bounded set of workers drains a priority queue. Metadata writes are
    serialized and atomic; results reach the GUI thread through a queued signal
    (``revision`` changes only there), and a lookup that found nothing is tried
    again later (network may come up after start) — at most ``MAX_TRIES`` times
    per session, ``RETRY_S`` apart.
    """

    changed = Signal()
    _found = Signal(list, str)

    MAX_TRIES = 3
    RETRY_S = 45.0
    WORKERS = 4

    def __init__(self, cache: ArtworkCache | None = None) -> None:
        super().__init__()
        self.cache = cache or ArtworkCache()
        self._lock = threading.Lock()
        self._paths: dict[str, str] = {}
        self._done: set[str] = set()
        self._pending: set[str] = set()
        self._tries: dict[str, tuple[int, float]] = {}
        self._queue: list[tuple[str, str, str]] = []
        self._worker: threading.Thread | None = None
        self._revision = 0
        self.stats = {"found": 0, "missed": 0, "errors": 0}
        self._found.connect(self._apply, Qt.ConnectionType.QueuedConnection)

    @Property(int, notify=changed)
    def revision(self) -> int:
        return self._revision

    @Slot(str, result=str)
    def pathFor(self, key: str) -> str:
        if not key:
            return ""
        with self._lock:
            path = self._paths.get(key, "")
        if not path:
            return ""
        return QUrl.fromLocalFile(path).toString()

    def remember(self, keys: list[str], path: str) -> None:
        """GUI thread: store the path under every key and bump ``revision``."""

        stored = [key for key in keys if key]
        if not path or not stored:
            return
        with self._lock:
            changed = False
            for key in stored:
                if self._paths.get(key) != path:
                    self._paths[key] = path
                    changed = True
            if not changed:
                return
            self._revision += 1
        self.changed.emit()

    @Slot(list, str)
    def _apply(self, keys: list, path: str) -> None:
        self.remember([str(k) for k in keys], path)

    def _load_one(self, store_id: str, bundle_id: str, site: str, icon_url: str = "") -> bool:
        kwargs = {"store_id": store_id, "bundle_id": bundle_id, "site": site}
        if icon_url:
            kwargs["icon_url"] = icon_url
        path = self.cache.rounded_icon_file(**kwargs)
        if path is None:
            return False
        info_bundle = ""
        if store_id.isdigit():
            info = self.cache.artwork_info(store_id=store_id, bundle_id=bundle_id)
            if info:
                info_bundle = str(info.get("bundleId") or "")
        keys = [k for k in (store_id, bundle_id, info_bundle) if k]
        if threading.current_thread() is threading.main_thread():
            self.remember(keys, str(path))
        else:
            self._found.emit(keys, str(path))
        return True

    def load_now(self, items: list[tuple[str, ...]]) -> None:
        for item in items:
            store_id, bundle_id, site, icon_url = _icon_parts(item)
            token = _icon_token(store_id, bundle_id, site, icon_url)
            try:
                ok = self._load_one(store_id, bundle_id, site, icon_url)
            except Exception:  # noqa: BLE001 - one bad icon must not stop the rest
                ok = False
                with self._lock:
                    self.stats["errors"] += 1
            with self._lock:
                self._pending.discard(token)
                if ok:
                    self._done.add(token)
                    self.stats["found"] += 1
                else:
                    count, _ = self._tries.get(token, (0, 0.0))
                    self._tries[token] = (count + 1, time.monotonic())
                    self.stats["missed"] += 1

    def _due(self, token: str) -> bool:
        if token in self._done or token in self._pending:
            return False
        count, last = self._tries.get(token, (0, 0.0))
        if count >= self.MAX_TRIES:
            return False
        return count == 0 or time.monotonic() - last >= self.RETRY_S

    def consider_async(self, items: list[tuple[str, ...]], *, front: bool = False) -> None:
        """Queue icon lookups. ``front`` is for the sheet the user is looking at."""

        fresh: list[tuple[str, str, str, str]] = []
        with self._lock:
            for item in items:
                store_id, bundle_id, site, icon_url = _icon_parts(item)
                token = _icon_token(store_id, bundle_id, site, icon_url)
                if not (store_id or bundle_id or site or icon_url) or not self._due(token):
                    continue
                self._pending.add(token)
                fresh.append((store_id, bundle_id, site, icon_url))
            if front:
                self._queue[0:0] = fresh
            else:
                self._queue.extend(fresh)
            if not self._queue or self._worker is not None:
                return
            self._worker = threading.Thread(target=self._drain, name="apprestore-icons", daemon=True)
            worker = self._worker
        worker.start()

    def _drain(self) -> None:
        while True:
            with self._lock:
                count = min(self.WORKERS, len(self._queue))
                if not count:
                    self._worker = None
                    return
            workers = [threading.Thread(target=self._drain_worker, name="apprestore-artwork", daemon=True)
                       for _ in range(count)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

    def _drain_worker(self) -> None:
        # Metadata is primed in batches; independent image downloads overlap.
        while True:
            with self._lock:
                if not self._queue:
                    return
                ids = [item[0] for item in self._queue[:40] if item and str(item[0]).isdigit()]
            if ids:
                try:
                    self.cache.prime_store_ids(ids)
                except Exception:  # noqa: BLE001 - a failed prime falls back to one-by-one
                    pass
            with self._lock:
                if not self._queue:
                    return
                item = self._queue.pop(0)
            self.load_now([item])


def prefetch_many(
    apps: list[tuple[str | None, str | None, str]],
    cache: ArtworkCache | None = None,
) -> ArtworkCache:
    """(bundle_id, store_id, name) list."""
    art = cache or ArtworkCache()
    for bundle_id, store_id, _name in apps:
        art.lookup(bundle_id=bundle_id, store_id=store_id)
        info = art.lookup(bundle_id=bundle_id, store_id=store_id)
        if info and info.get("artwork"):
            art.fetch_file(str(info["artwork"]))
    return art
