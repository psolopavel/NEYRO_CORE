#!/usr/bin/env python3
"""Очистка локальных видео.

Исходники (download_base/<камера>/<YYYYMMDD>_*.mp4) нужны, пока день ещё
считается. Удаляются сразу, когда день камеры больше не нужен ни автоподсчёту,
ни очереди запросов. Дни старше source_retention_days (сегодня + N предыдущих)
удаляются в любом случае — если день так и не был помечен завершённым.

Ролики с визуализацией (save_video_dir) после подсчёта заливаются на storage
и удаляются. Не залитый ролик живёт не дольше save_video_retention_hours.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Set, Tuple

# Брошенный ffmpeg-хвост (*.mp4.tmp.mp4).
_TMP_MAX_AGE_SEC = 2 * 3600

_SAVED_RE = re.compile(r"^(?P<cam>.+)_(?P<date>\d{8})_\d+_\d+\.mp4$")
_SOURCE_DATE_RE = re.compile(r"^(\d{8})_")


class VideoCleaner:
    def __init__(self, cfg, results_store, queue_store, tz):
        self.cfg = cfg
        self.results = results_store
        self.queue = queue_store
        self.tz = tz
        self._lock = threading.Lock()
        # key задачи → (camera lower, YYYY-MM-DD). Пока задача в работе,
        # её файлы не удаляются.
        self._holds: Dict[str, Tuple[str, str]] = {}
        self._auto_names: Set[str] = set()
        self._auto_ready = False

    def set_auto_cameras(self, names: List[str], ready: bool):
        """Камеры автоподсчёта. ready=False — список ещё не прочитан из БД:
        незавершённые дни в окне хранения не трогаем ни у одной камеры."""
        with self._lock:
            self._auto_names = {n.lower() for n in names}
            self._auto_ready = ready

    def hold(self, key: str, camera: str, date_str: str):
        with self._lock:
            self._holds[key] = (camera.lower(), date_str)

    def release(self, key: str):
        with self._lock:
            self._holds.pop(key, None)

    def try_delete_sources(self, camera: str, date_str: str,
                           exclude_key: Optional[str] = None) -> int:
        """Удалить исходники камеры за дату, если они больше никому не нужны.

        exclude_key — задача, которая только что завершилась и ещё числится
        в hold (её саму не считаем причиной оставить файлы).
        """
        try:
            busy = self._busy_pairs()
        except Exception:
            logging.exception(
                "не удалось проверить очередь, исходники %s/%s оставлены",
                camera, date_str)
            return 0
        if self._still_needed(camera, date_str, exclude_key, busy):
            return 0
        removed, freed = self._unlink_source_date(camera, date_str)
        if removed:
            logging.info(
                "🗑️  исходники %s/%s удалены: %d файлов, %.1f МБ",
                camera, date_str, removed, freed / 1048576)
        return removed

    def sweep(self) -> dict:
        """Полный проход: исходники ненужных и просроченных дней,
        просроченные ролики визуализации."""
        try:
            src_n, src_b = self._sweep_sources()
        except Exception:
            logging.exception("очистка исходников пропущена")
            src_n, src_b = 0, 0
        try:
            saved_n, saved_b = self._expire_saved()
        except Exception:
            logging.exception("очистка видео визуализации пропущена")
            saved_n, saved_b = 0, 0
        if src_n or saved_n:
            logging.info(
                "🧹 очистка: исходники %d (%.2f ГБ), визуализация %d (%.2f ГБ)",
                src_n, src_b / 1073741824, saved_n, saved_b / 1073741824)
            self._log_disk()
        return {
            "source_files": src_n,
            "source_bytes": src_b,
            "saved_files": saved_n,
            "saved_bytes": saved_b,
        }

    # ── исходники ──

    def _sweep_sources(self) -> Tuple[int, int]:
        base = self.cfg.download_base
        if not base or not os.path.isdir(base):
            return 0, 0
        busy = self._busy_pairs()
        junk_before = time.time() - (self.cfg.source_retention_days + 1) * 86400
        removed = 0
        freed = 0
        for entry in os.scandir(base):
            try:
                if entry.is_dir(follow_symlinks=False):
                    n, b = self._sweep_camera_dir(
                        entry.path, entry.name, busy, junk_before)
                elif entry.is_file(follow_symlinks=False) \
                        and _mtime(entry.path) < junk_before:
                    n, b = _delete_paths([entry.path])
                else:
                    continue
                removed += n
                freed += b
            except OSError:
                logging.exception("очистка %s", entry.path)
        return removed, freed

    def _sweep_camera_dir(self, directory: str, camera: str,
                          busy: Set[Tuple[str, str]], junk_before: float
                          ) -> Tuple[int, int]:
        by_date: Dict[str, List[str]] = {}
        junk: List[str] = []
        for entry in os.scandir(directory):
            if not entry.is_file(follow_symlinks=False):
                continue
            date_str = _source_file_date(entry.name)
            if date_str:
                by_date.setdefault(date_str, []).append(entry.path)
            elif _mtime(entry.path) < junk_before:
                # Например, скрытый временный файл оборванного rsync.
                junk.append(entry.path)
        removed = 0
        freed = 0
        for date_str, paths in by_date.items():
            if self._still_needed(camera, date_str, None, busy):
                continue
            n, b = _delete_paths(paths)
            removed += n
            freed += b
        n, b = _delete_paths(junk)
        removed += n
        freed += b
        if removed:
            _rmdir_if_empty(directory)
            logging.info(
                "🗑️  исходники %s: удалено %d файлов, %.1f МБ",
                camera, removed, freed / 1048576)
        return removed, freed

    def _unlink_source_date(self, camera: str, date_str: str) -> Tuple[int, int]:
        directory = self._camera_dir(camera)
        if not directory:
            return 0, 0
        try:
            names = os.listdir(directory)
        except OSError:
            return 0, 0
        paths = []
        for name in names:
            if _source_file_date(name) != date_str:
                continue
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                paths.append(path)
        removed, freed = _delete_paths(paths)
        if removed:
            _rmdir_if_empty(directory)
        return removed, freed

    def _still_needed(self, camera: str, date_str: str,
                      exclude_key: Optional[str],
                      busy: Set[Tuple[str, str]]) -> bool:
        if self._held(camera, date_str, exclude_key):
            return True
        if (camera.lower(), date_str) in busy:
            return True
        return self._auto_will_need(camera, date_str)

    def _auto_will_need(self, camera: str, date_str: str) -> bool:
        """Незавершённый день автоподсчёта внутри окна хранения."""
        if date_str < self._cutoff_date():
            return False
        with self._lock:
            ready = self._auto_ready
            is_auto = camera.lower() in self._auto_names
        if ready and not is_auto:
            return False
        try:
            return not self.results.is_finished(date_str, camera)
        except Exception:
            logging.exception("is_finished %s/%s — файлы оставляем", camera, date_str)
            return True

    def _cutoff_date(self) -> str:
        """Самая старая дата, которую ещё держим для незавершённого автоподсчёта."""
        today = datetime.now(self.tz).date()
        oldest = today - timedelta(days=self.cfg.source_retention_days)
        return oldest.strftime("%Y-%m-%d")

    def _busy_pairs(self) -> Set[Tuple[str, str]]:
        """(camera lower, дата) запросов очереди в pending/processing."""
        pairs: Set[Tuple[str, str]] = set()
        for job in self.queue.list_inflight():
            try:
                date_str = datetime.fromtimestamp(
                    int(job.date_from), tz=self.tz).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError):
                continue
            pairs.add((job.cam_name.lower(), date_str))
        return pairs

    def _held(self, camera: str, date_str: str,
              exclude_key: Optional[str]) -> bool:
        cam = camera.lower()
        with self._lock:
            for key, (held_cam, held_date) in self._holds.items():
                if key == exclude_key:
                    continue
                if held_cam == cam and held_date == date_str:
                    return True
        return False

    def _camera_dir(self, camera: str) -> Optional[str]:
        base = self.cfg.download_base
        if not base or not os.path.isdir(base):
            return None
        direct = os.path.join(base, camera)
        if os.path.isdir(direct):
            return direct
        want = camera.lower()
        try:
            for name in os.listdir(base):
                path = os.path.join(base, name)
                if name.lower() == want and os.path.isdir(path):
                    return path
        except OSError:
            return None
        return None

    def _log_disk(self):
        base = self.cfg.download_base
        if not base or not os.path.isdir(base):
            return
        try:
            usage = shutil.disk_usage(base)
        except OSError:
            return
        pct = (usage.used / usage.total * 100) if usage.total else 0
        logging.info(
            "💾 %s: занято %.2f Т из %.2f Т (%.0f%%)",
            base, usage.used / 1099511627776, usage.total / 1099511627776, pct)

    # ── визуализация ──

    def _expire_saved(self) -> Tuple[int, int]:
        directory = self.cfg.save_video_dir
        if not directory or not os.path.isdir(directory):
            return 0, 0
        now = time.time()
        max_age = self.cfg.save_video_retention_hours * 3600
        paths: List[str] = []
        for entry in os.scandir(directory):
            if not entry.is_file(follow_symlinks=False):
                continue
            name = entry.name
            age = now - _mtime(entry.path)
            if name.endswith(".tmp.mp4"):
                if age > _TMP_MAX_AGE_SEC:
                    paths.append(entry.path)
                continue
            if not name.lower().endswith(".mp4") or age <= max_age:
                continue
            match = _SAVED_RE.match(name)
            if match:
                raw = match.group("date")
                date_str = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
                if self._held(match.group("cam"), date_str, None):
                    continue
            logging.warning(
                "видео визуализации не залито за %d ч, удаляем локально: %s",
                self.cfg.save_video_retention_hours, name)
            paths.append(entry.path)
        return _delete_paths(paths)


def _source_file_date(name: str) -> Optional[str]:
    """YYYY-MM-DD из имени исходника YYYYMMDD_start_end.mp4 (в т.ч. недокачанного)."""
    if ".mp4" not in name.lower():
        return None
    match = _SOURCE_DATE_RE.match(name)
    if not match:
        return None
    raw = match.group(1)
    try:
        datetime.strptime(raw, "%Y%m%d")
    except ValueError:
        return None
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"


def _delete_paths(paths: List[str]) -> Tuple[int, int]:
    removed = 0
    freed = 0
    for path in paths:
        size = _unlink(path)
        if size is None:
            continue
        removed += 1
        freed += size
    return removed, freed


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return time.time()


def _unlink(path: str) -> Optional[int]:
    """Размер удалённого файла. None — файла не было или удалить не вышло."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    try:
        os.unlink(path)
    except OSError:
        logging.warning("не удалось удалить %s", path)
        return None
    return size


def _rmdir_if_empty(path: str):
    try:
        if not os.listdir(path):
            os.rmdir(path)
    except OSError:
        pass
