"""匯入現成的音檔（手機錄音、別的軟體錄的檔）→ 變成一場會議資料夾，之後轉逐字稿、摘要都和自己錄的一樣。

原檔不動、也不搬；只在會議資料夾裡放一份轉好的 audio.wav（16 kHz mono）。全部在本機。
"""
from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from . import config, library
from .audio import ensure_wav16k, probe
from .outputs import update_run_json
from .summarize import safe_title

# 檔案選擇視窗列出的副檔名。內附的 ffmpeg 都解得開；影片檔只取聲音。
# qta＝新版 iPhone「語音備忘錄」分軌錄音的格式；caf、amr、3gp 也常見於手機。
EXTENSIONS = ("m4a", "mp3", "wav", "aac", "m4b", "qta", "caf", "aiff", "aif", "flac", "ogg", "oga", "opus", "wma",
              "amr", "3gp", "mka", "mp4", "m4v", "mov", "webm")
MIN_SECONDS = 1.0

_NAME_STAMP = re.compile(r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_ T]{0,3}(\d{2})[-_.:]?(\d{2})(?:[-_.:]?\d{2})?(?!\d)")
# 手機或錄音軟體自動取的名字，拿來當會議名稱沒有意義 → 留空讓使用者填或由摘要取名
_GENERIC = re.compile(r"^(新錄音|新录音|錄音|录音|語音備忘錄|new recording|recording|voice memo|voice|audio|rec|memo)?[\s_\-()（）\d.:]*$", re.I)


def _plausible(t: datetime) -> bool:
    return 2000 <= t.year and t.timestamp() <= time.time() + 86400


def _from_name(stem: str) -> datetime | None:
    m = _NAME_STAMP.search(stem)
    if not m:
        return None
    try:
        t = datetime(*(int(x) for x in m.groups()))
    except ValueError:
        return None
    return t if _plausible(t) else None


def _from_tags(path: Path) -> datetime | None:
    proc = subprocess.run([config.FFPROBE, "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", str(path)],
                          capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL)
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    groups = [(data.get("format") or {}).get("tags") or {}] + [s.get("tags") or {} for s in data.get("streams") or []]
    for key in ("com.apple.quicktime.creationdate", "creation_time"):
        for tags in groups:
            with contextlib.suppress(ValueError, TypeError, OverflowError, OSError):
                t = datetime.fromisoformat(str(tags[key]).replace("Z", "+00:00")) if key in tags else None
                if t is not None:
                    t = t.astimezone().replace(tzinfo=None)  # 檔案裡多半是 UTC，換成這台電腦的時區
                    if _plausible(t):
                        return t
    return None


def recorded_at(path: Path) -> tuple[datetime, str]:
    """（錄音時間, 來源）。來源：name 檔名／tags 檔案內的紀錄／mtime 檔案修改時間（最不準，畫面會提醒檢查）。"""
    t = _from_name(path.stem)
    if t:
        return t, "name"
    t = _from_tags(path)
    if t:
        return t, "tags"
    return datetime.fromtimestamp(path.stat().st_mtime), "mtime"


def suggested_name(path: Path) -> str:
    stem = _NAME_STAMP.sub("", path.stem).strip(" -_.")
    return "" if _GENERIC.match(stem) else stem


def inspect(path: Path) -> dict:
    """選好檔之後給畫面看的資訊；不是音檔就丟 ValueError。"""
    if not path.is_file():
        raise ValueError(f"找不到檔案：{path.name}")
    try:
        info = probe(path)
    except RuntimeError:
        info = {}
    if not info.get("codec"):
        raise ValueError(f"「{path.name}」裡讀不到聲音。常見格式（m4a、mp3、wav、aac、flac、ogg、wma、mp4…）都可以；"
                         "如果檔案在 iCloud 或 Dropbox，先確認已經下載完成")
    when, source = recorded_at(path)
    return {"file": path.name, "duration": info["duration"], "size": path.stat().st_size,
            "recorded_at": when.strftime("%Y-%m-%dT%H:%M"), "recorded_from": source, "name": suggested_name(path)}


def _key(name: str) -> str:
    """macOS 的檔案系統不分大小寫，也把組合字元視為同一個名字；比對有沒有撞名要用同一套規則。"""
    return unicodedata.normalize("NFC", name).casefold()


def job_folder(out_root: Path, when: datetime, name: str, fallback: str) -> Path:
    """會議資料夾：「時間戳」或「時間戳-名稱」。同一分鐘已經有會議就加上名稱／編號，絕不寫進別場的資料夾。"""
    stamp = when.strftime("%Y-%m-%d-%H%M")
    taken = {_key(p.name) for p in out_root.iterdir()} if out_root.is_dir() else set()
    if not name and any(n.startswith(stamp) for n in taken):
        name = fallback
    base = f"{stamp}-{safe_title(name)}" if name else stamp
    job, n = base, 2
    while _key(job) in taken:
        job, n = f"{base}-{n}", n + 1
    return out_root / job


TMP_PREFIX = ".importing-"  # 點開頭：會議庫與索引都會跳過


def _sweep(out_root: Path) -> None:
    """清掉匯入到一半就關 App 留下的暫存資料夾（一天以上的才清，免得動到另一個視窗正在做的）。"""
    for p in out_root.glob(TMP_PREFIX + "*"):
        with contextlib.suppress(OSError):
            if p.is_dir() and time.time() - p.stat().st_mtime > 86400:
                shutil.rmtree(p)


def import_audio(src: Path, job: Path, *, labels: dict | None = None, attendees: list[str] | None = None,
                 language: str = "") -> dict:
    """把 src 變成會議資料夾 job。先在暫存資料夾做完整場才改名，所以中途失敗或 App 被關掉都不會留下半場會議。"""
    job.parent.mkdir(parents=True, exist_ok=True)
    _sweep(job.parent)
    tmp = Path(tempfile.mkdtemp(prefix=TMP_PREFIX, dir=job.parent))
    try:
        ensure_wav16k(src, tmp / "audio.wav")
        info = probe(tmp / "audio.wav")
        if info["duration"] < MIN_SECONDS:
            raise RuntimeError(f"「{src.name}」幾乎沒有聲音內容（{info['duration']:.1f} 秒）")
        fields: dict = {"audio": info, "imported": {"file": src.name, "at": time.strftime("%Y-%m-%d %H:%M:%S")}}
        if attendees:
            fields["attendees"] = attendees
        if language in config.LANGUAGES:
            fields["language"] = language
        update_run_json(tmp / "run.json", **fields)
        if any(str(v).strip() for v in (labels or {}).values()):
            library.write_meta(tmp, labels=labels)
        tmp.chmod(0o755)  # mkdtemp 是 700；和其他會議資料夾一致
        if job.exists():
            raise FileExistsError(f"「{job.name}」已經有一場會議了，請再匯入一次")
        tmp.rename(job)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)  # 改名成功後這個路徑已經不在
    return info
