"""Креативы Yolla прошлой недели: папка недели создаётся в четверг, UA-менеджер кладёт в «03 Креативы Yolla»
лучшие креативы из закупки, в пятницу радар скачивает их и разбирает наравне с конкурентами.

Файлы, загруженные вручную, видны радару только при авторизации с правом чтения Drive
(scope drive.readonly, см. README → «Креативы Yolla»). Если папки нет или она пуста, прогон идёт как раньше.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import subprocess
from pathlib import Path

from . import download
from .config import Week
from .drive import FOLDER

SUBFOLDER = "03 Креативы Yolla"
DOC = "application/vnd.google-apps.document"
GSHEET = "application/vnd.google-apps.spreadsheet"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".bmp"}
NOTE_EXT = {".txt", ".md"}


def next_run_date(today: dt.date | None = None) -> dt.date:
    """Ближайшая пятница, начиная с завтрашнего дня (в четверг — завтра)."""
    d = (today or dt.date.today()) + dt.timedelta(days=1)
    return d + dt.timedelta(days=(4 - d.weekday()) % 7)


def init_week(cfg: dict, week: Week, drive) -> dict:
    """Четверг: папка недели + «03 Креативы Yolla». Других подпапок не создаёт."""
    week_folder = drive.folder(week.label, cfg["google_drive"]["root_folder_id"])
    sub = drive.folder(SUBFOLDER, week_folder)
    out = {"week": week.label, "folder": drive.link(week_folder), "yolla_folder": drive.link(sub)}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if not drive.can_read_manual_uploads():
        print("⚠ токен Google без права чтения Drive: файлы, которые UA-менеджер положит вручную, "
              "радар не увидит. Нужна переавторизация (README → «Креативы Yolla»).")
    return out


def _kind(name: str, mime: str) -> str | None:
    ext = Path(name).suffix.lower()
    if mime.startswith("video/") or ext in VIDEO_EXT:
        return "video"
    if mime.startswith("image/") or ext in IMAGE_EXT:
        return "image"
    if mime == GSHEET or mime == "text/csv" or ext == ".csv":
        return "sheet"
    if mime == XLSX or ext in {".xlsx", ".xls"}:
        return "xlsx"
    if mime == DOC or mime.startswith("text/") or ext in NOTE_EXT:
        return "note"
    return None


def _walk(drive, folder: str, prefix: str = "") -> list[dict]:
    """Файлы папки и подпапок (на один уровень глубже — например, «UK», «Nigeria»)."""
    out = []
    for f in drive.list(folder):
        if f["mimeType"] == FOLDER:
            if not prefix:
                out += _walk(drive, f["id"], f["name"] + "/")
            continue
        f["path"] = prefix + f["name"]
        out.append(f)
    return sorted(out, key=lambda f: f["path"].lower())


def fetch(cfg: dict, week: Week, drive) -> list[dict]:
    """Скачивает креативы Yolla из папки недели, режет кадры, расшифровывает речь.

    Результат пишет в manifest.json → yolla_creatives (и возвращает). Пустой список — прогон как раньше.
    """
    s = cfg["selection"]
    entries: list[dict] = []
    week_folder = drive.find(week.label, cfg["google_drive"]["root_folder_id"], FOLDER) if drive else None
    sub = drive.find(SUBFOLDER, week_folder, FOLDER) if week_folder else None
    if not sub:
        print(f"Креативы Yolla: папки «{SUBFOLDER}» в папке недели нет — анализ только конкурентов")
        _save(week, entries)
        return entries
    if not drive.can_read_manual_uploads():
        print("⚠ Креативы Yolla: токен Google без права чтения Drive — файлы, положенные вручную, не видны. "
              "Нужна переавторизация (README → «Креативы Yolla»).")

    files = _walk(drive, sub)
    ydir = week.workdir / "yolla"
    frames_dir = week.workdir / "frames"
    ydir.mkdir(parents=True, exist_ok=True)
    frames_dir.mkdir(parents=True, exist_ok=True)
    ff = download.ffmpeg_bin()
    notes: dict[str, str] = {}
    tables: dict[str, list[dict]] = {}
    n = 0
    for f in files:
        kind = _kind(f["name"], f["mimeType"])
        if kind is None:
            print(f"  ! пропускаю {f['path']}: не видео, не картинка и не заметка ({f['mimeType']})")
            continue
        if kind == "xlsx":
            print(f"  ! {f['path']}: Excel-файл не читаю — откройте его в Google Таблицах "
                  "(Файл → Сохранить как Google Таблицы) или выгрузите CSV")
            continue
        if kind == "sheet":
            dest = ydir / (re.sub(r"[^\w.-]+", "_", Path(f["name"]).stem) + ".csv")
            drive.download(f["id"], dest, export_mime="text/csv" if f["mimeType"] == GSHEET else None)
            tables[f["path"]] = _read_table(dest)
            print(f"  ✓ таблица метрик {f['path']}: {len(tables[f['path']])} строк")
            continue
        if kind == "note":
            dest = ydir / (re.sub(r"[^\w.-]+", "_", Path(f["name"]).stem) + ".txt")
            drive.download(f["id"], dest, export_mime="text/plain" if f["mimeType"] == DOC else None)
            notes[f["path"]] = dest.read_text(encoding="utf-8", errors="replace").strip()[:4000]
            continue
        size_mb = int(f.get("size") or 0) / 2**20
        if size_mb > 2 * int(s["max_video_mb"]):
            print(f"  ! пропускаю {f['path']}: {size_mb:.0f} МБ")
            continue
        n += 1
        stem = f"Y{n:02d}_" + (re.sub(r"\W+", "_", Path(f["name"]).stem).strip("_")[:60] or "creative")
        dest = ydir / (stem + (Path(f["name"]).suffix.lower() or (".mp4" if kind == "video" else ".jpg")))
        print(f"↓ Yolla {f['path']}")
        if not dest.exists():
            drive.download(f["id"], dest)
        entry = {"id": stem, "file": f["path"], "format": kind, "local_media": str(dest.relative_to(week.workdir)),
                 "drive_url": f.get("webViewLink"), "duration_s": 0.0, "frames": []}
        if kind == "video" and ff:
            frames, dur = download.extract_frames(ff, dest, frames_dir, int(s["frames_per_video"]))
            entry["duration_s"] = round(dur, 1)
            entry["frames"] = [str(p.relative_to(week.workdir)) for p in frames]
            if s.get("transcribe_audio"):
                entry["transcript"], entry["language"] = download.transcribe(dest)
        elif kind == "image":
            jpg = frames_dir / f"{stem}.jpg"
            if ff:  # в jpg 720px: png/webp/heic → одинаково читаются и встраиваются в документ
                subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(dest), "-frames:v", "1",
                                "-vf", "scale='min(720,iw)':-2", "-q:v", "3", str(jpg)], check=False)
            entry["frames"] = [str((jpg if jpg.exists() else dest).relative_to(week.workdir))]
        entries.append(entry)

    # Заметки UA-менеджера: общая (лежит в корне) — ко всем, «<имя креатива>.txt» — к нему
    for e in entries:
        own = [t for p, t in notes.items() if Path(p).stem.lower() == Path(e["file"]).stem.lower()]
        if own:
            e["notes"] = "\n".join(own)
    general = {p: t for p, t in notes.items()
               if not any(Path(p).stem.lower() == Path(e["file"]).stem.lower() for e in entries)}
    matched = _attach_metrics(entries, tables, general)
    _save(week, entries, general)
    print(f"✓ креативы Yolla: {len(entries)} (видео {sum(e['format'] == 'video' for e in entries)}, "
          f"статика {sum(e['format'] == 'image' for e in entries)}), заметок: {len(notes)}, "
          + (f"таблиц метрик: {len(tables)}, креативов с метриками: {matched}" if tables else "таблицы метрик нет"))
    return entries


def _key(s: str) -> str:
    """Имя файла для сравнения: без пути, расширения, регистра и знаков — «Video (1).MP4» == «video_1»."""
    s = str(s).strip().replace("\\", "/").rsplit("/", 1)[-1]
    stem = s.rsplit(".", 1)[0] if re.search(r"\.[A-Za-z0-9]{2,4}$", s) else s
    return re.sub(r"[\W_]+", "", stem.lower())


def _read_table(path: Path) -> list[dict]:
    """CSV → строки-словари. Пропускает пустые строки и строки до заголовка (первая строка с ≥2 непустыми ячейками)."""
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    rows = [r for r in csv.reader(io.StringIO(raw)) if any(c.strip() for c in r)]
    start = next((i for i, r in enumerate(rows) if sum(bool(c.strip()) for c in r) >= 2), None)
    if start is None:
        return []
    head = [c.strip() or f"col{i + 1}" for i, c in enumerate(rows[start])]
    return [{h: v.strip() for h, v in zip(head, r) if v.strip()} for r in rows[start + 1:]]


def _attach_metrics(entries: list[dict], tables: dict[str, list[dict]], general: dict[str, str]) -> int:
    """Строку таблицы привязываем к креативу, если в любой её ячейке имя его файла. Остальное — в общие заметки."""
    if not tables:
        return 0
    by_key = {}
    for e in entries:
        by_key.setdefault(_key(e["file"]), e)
    matched = set()
    for tpath, rows in tables.items():
        rest = []
        for row in rows:
            e = next((by_key[_key(v)] for v in row.values() if _key(v) in by_key), None)
            if e is None:
                rest.append(row)
                continue
            line = "; ".join(f"{k}: {v}" for k, v in row.items())
            e["metrics"] = (e.get("metrics", "") + "\n" + line).strip() if e.get("metrics") else line
            e["metrics_source"] = tpath
            matched.add(e["id"])
        if rest:  # строки без пары: креативы не из папки, итоги, сравнения
            general[f"{tpath} (строки без файла в папке)"] = "\n".join(
                "; ".join(f"{k}: {v}" for k, v in r.items()) for r in rest)[:6000]
    unmatched = [e["file"] for e in entries if e["id"] not in matched]
    if unmatched:
        print(f"  ⚠ нет строки в таблице метрик для: {', '.join(unmatched)} "
              "(в таблице нужна колонка с именем файла как в папке)")
    return len(matched)


def _save(week: Week, entries: list[dict], notes: dict[str, str] | None = None) -> None:
    mf_path = week.workdir / "manifest.json"
    mf = json.loads(mf_path.read_text()) if mf_path.exists() else {"week": week.label, "creatives": []}
    mf["yolla_creatives"] = entries
    mf["yolla_notes"] = notes or {}
    mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=1, default=str))
