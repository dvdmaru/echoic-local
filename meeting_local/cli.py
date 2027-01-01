"""meeting-local：本機會議逐字稿管線 CLI。

  meeting-local ui                     開視窗：開始／停止／波形／一鍵轉逐字稿
  meeting-local doctor                 檢查零件
  meeting-local devices                列音訊裝置
  meeting-local record [--system]      錄音 → ~/Downloads/meetings/<YYYY-MM-DD-HHMM>/audio.wav
  meeting-local transcribe <wav|dir>   正規化＋轉錄（預設關 VAD）＋去重＋繁體＋詞彙表＋說話人分離
  meeting-local diarize <dir>          只重跑說話人分離（調人數／門檻）
  meeting-local entities <dir>         產專名候選表 entities.md（Claude）
  meeting-local summarize <dir>        依 entities.md 產 summary.md（Claude）
  meeting-local all [<wav>]            全部；不給檔就先錄（摘要只在自動摘要開著或加 --summary 時做）
  meeting-local config [--auto-summary on|off]  看或改設定
  meeting-local index                  重建 會議索引.md（Obsidian vault 首頁）
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__, config, glossary, joblock, settings
from .audio import (ensure_wav16k, list_audio_devices, measure_levels, normalize_wav, pick_blackhole,
                    pick_microphone, probe, record)
from .dedup import collapse_hallucinations, flag_suspects
from .outputs import update_run_json, write_by_minute, write_speakers_json, write_srt
from .srt import parse_srt
from .tw import fix_punct, run_tw_gate, to_tw
from .whisper import WhisperServer


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


SPEED_LABELS = {"fast": "全速", "background": "背景：讓出資源，多花約 4 成時間"}
SPEED_HINTS = {
    "fast": "全速：一小時的會議 whisper 約 4～8 分鐘，之後說話人分離再約 7 分鐘",
    "background": "背景速度：降低優先權、少用核心，比全速多花約 4 成時間",
}


# ---------------------------------------------------------------- helpers
def _job_dir_for(src: Path | None, name: str | None, out_root: Path) -> Path:
    if name:
        return out_root / name
    if src is not None:
        if src.is_dir():
            return src
        m = re.search(r"(\d{4}-\d{2}-\d{2})[-_T](\d{2})(\d{2})", src.stem)
        if m:
            return out_root / f"{m.group(1)}-{m.group(2)}{m.group(3)}"
        stamp = time.strftime("%Y-%m-%d-%H%M", time.localtime(src.stat().st_mtime))
        return out_root / f"{stamp}-{src.stem[:40]}"
    return out_root / time.strftime("%Y-%m-%d-%H%M")


def _resolve_audio(path: Path) -> Path:
    if path.is_dir():
        cand = path / "audio.wav"
        if not cand.exists():
            raise FileNotFoundError(f"{path} 裡沒有 audio.wav")
        return cand
    if not path.exists():
        raise FileNotFoundError(path)
    return path


_ATTENDEE_SPLIT = re.compile(r"[,，、;；/／\n]+")


def parse_attendees(text: str | None) -> list[str]:
    """「A, B、C」→ ["A","B","C"]；去重、去空白。"""
    if not text:
        return []
    out: list[str] = []
    for name in _ATTENDEE_SPLIT.split(text):
        name = name.strip()
        if name and name not in out:
            out.append(name)
    return out


def _saved_attendees(run_json: Path) -> list[str]:
    try:
        saved = json.loads(run_json.read_text(encoding="utf-8")).get("attendees")
    except (OSError, json.JSONDecodeError, AttributeError):
        return []
    return [str(x) for x in saved] if isinstance(saved, list) else []


def _effective_speakers(args: argparse.Namespace) -> int:
    """--speakers 沒給但有與會者名單，就照名單人數分離。"""
    n = getattr(args, "speakers", -1)
    if n is not None and n >= 0:
        return n
    names = parse_attendees(getattr(args, "attendees", None))
    return len(names) if names else -1


def _model_wav(job: Path, wav: Path, args: argparse.Namespace) -> tuple[Path, dict]:
    """給 whisper／分離用的音檔：預設先響度正規化成 audio.norm.wav（原檔不動）。回 (路徑, 原檔音量)。"""
    levels = measure_levels(wav)
    mean = levels.get("mean_db")
    if mean is not None:
        log(f"原檔音量：平均 {mean} dB／峰值 {levels.get('max_db')} dB")
        if mean < config.LOW_LEVEL_DB:
            log(f"⚠️ 錄音偏小聲（低於 {config.LOW_LEVEL_DB:.0f} dB）。這次先正規化再辨識；"
                "輸入音量錄音時已自動拉高，想更好只能讓麥克風靠近講話的人（外接麥克風）。")
    if not config.NORMALIZE or getattr(args, "no_normalize", False):
        return wav, levels
    norm = job / "audio.norm.wav"
    if not norm.exists() or norm.stat().st_mtime < wav.stat().st_mtime:
        t = time.time()
        normalize_wav(wav, norm)
        log(f"響度正規化 → {norm.name}（{time.time()-t:.0f} 秒；原檔不動）")
    return norm, levels


def _memory_hint() -> None:
    try:
        chrome = subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        chrome = ""
    free_pct = None
    try:
        out = subprocess.run(["memory_pressure"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"free percentage:\s*(\d+)%", out)
        if m:
            free_pct = int(m.group(1))
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    warn = []
    if chrome:
        warn.append("Chrome 正在執行")
    if free_pct is not None and free_pct < 30:
        warn.append(f"系統記憶體只剩 {free_pct}%")
    if warn:
        log("⚠️ " + "、".join(warn) + "：whisper large-v3-turbo 需要約 2 GB 記憶體，機器吃緊時會 swap 到很慢。建議先關 Chrome 再跑。")


# ---------------------------------------------------------------- commands
def cmd_doctor(args: argparse.Namespace) -> int:
    ok_all = True

    def row(ok: bool, label: str, detail: str, fix: str = "") -> None:
        nonlocal ok_all
        ok_all &= ok
        mark = "✅" if ok else "❌"
        print(f"{mark} {label}：{detail}")
        if not ok and fix:
            print(f"   → {fix}")

    ff = Path(config.FFMPEG)
    row(ff.exists(), "ffmpeg", str(ff), "安裝版已內附；從原始碼跑請 brew install ffmpeg，或設 MEETING_LOCAL_FFMPEG")
    ws = config.WHISPER_SERVER
    arch = ""
    if ws.exists():
        arch = subprocess.run(["file", str(ws)], capture_output=True, text=True).stdout
        arch = "arm64" if "arm64" in arch else ("x86_64" if "x86_64" in arch else "?")
    row(ws.exists() and arch == "arm64", "whisper-server", f"{ws}（{arch or '不存在'}）",
        "安裝版已內附；從原始碼跑請 brew install whisper-cpp（Apple Silicon 版），或設 MEETING_LOCAL_WHISPER_SERVER")
    row(config.WHISPER_MODEL.exists(), "whisper 模型", str(config.WHISPER_MODEL),
        f"在 App 按「下載語音辨識模型」，或把 ggml-large-v3-turbo.bin（或 q5_0 版）放進 {config.SHARED_MODELS_DIR}")
    row(config.VAD_MODEL.exists(), "VAD 模型（選用）", str(config.VAD_MODEL), "沒有也能跑（--no-vad 行為）；有可減少靜音段幻覺")
    devices = list_audio_devices()
    mic = pick_microphone(devices)
    row(mic is not None, "麥克風", f"{mic[1] if mic else '找不到'}", "系統設定 → 隱私權與安全性 → 麥克風，允許終端機")
    bh = pick_blackhole(devices)
    print(f"{'✅' if bh else '⚠️'} BlackHole 2ch（線上會議錄系統音用）：{bh[1] if bh else '未安裝，--system 會退回只錄麥克風'}")
    cl = Path(config.CLAUDE_BIN)
    auto = "開" if settings.auto_summary() else "關"
    print(f"{'✅' if cl.exists() else '⚠️'} Claude Code（摘要用，選用）：{cl if cl.exists() else '沒裝，只會產出逐字稿'}｜自動摘要：{auto}")
    seg = config.MODELS_DIR / config.SEG_MODEL_DIRNAME / "model.onnx"
    emb = config.MODELS_DIR / config.EMB_MODEL_FILENAME
    print(f"{'✅' if seg.exists() and emb.exists() else '⚠️'} 說話人分離模型：{config.MODELS_DIR}（{'已就緒' if seg.exists() and emb.exists() else '第一次 transcribe 會自動下載約 46 MB'}）")
    tw = config.TW_GATE
    print(f"{'✅' if tw.exists() else '⚠️'} 台灣用語 gate：{tw if tw.exists() else '不存在，會略過'}")
    s = settings.load()
    if s["stt_engine"] == "api":
        from . import stt_api

        has_key = stt_api.load_key() is not None
        print(f"{'✅' if has_key else '⚠️'} 語音辨識：線上 API（{stt_api.host_of(s['stt_api_base_url'])}，{s['stt_api_model']}，"
              f"key {'已設定' if has_key else '未設定 → meeting-local config --set-api-key'}）｜錄音會上傳到這個服務")
    else:
        print(f"ℹ️ 語音辨識：本機 whisper（{SPEED_LABELS[s['local_speed']]}）")
    print(f"ℹ️ 輸出目錄：{config.OUT_ROOT}｜機器：{platform.machine()}｜meeting-local {__version__}")
    return 0 if ok_all else 1


def cmd_config(args: argparse.Namespace) -> int:
    from . import stt_api

    changes: dict = {}
    if args.auto_summary:
        changes["auto_summary"] = args.auto_summary == "on"
    if getattr(args, "engine", None):
        changes["stt_engine"] = args.engine
    if getattr(args, "speed", None):
        changes["local_speed"] = args.speed
    if getattr(args, "api_url", None):
        changes["stt_api_base_url"] = args.api_url.strip().rstrip("/")
    if getattr(args, "api_model", None):
        changes["stt_api_model"] = args.api_model.strip()
    if getattr(args, "mcp", None):
        changes["mcp_enabled"] = args.mcp == "on"
    if getattr(args, "mcp_transcripts", None):
        changes["mcp_transcripts"] = args.mcp_transcripts == "on"
    if getattr(args, "categories", None):
        cats = [c.strip() for c in re.split(r"[,，、]", args.categories) if c.strip()]
        if not settings._valid("categories", cats):
            raise ValueError(f"分類欄位要 1～{settings.MAX_CATEGORIES} 個、不能重複：{args.categories}")
        changes["categories"] = cats
    if changes:
        settings.save(changes)
    if getattr(args, "set_api_key", False):
        import getpass

        # 不收命令列參數：key 會留在 shell 歷史與 ps 裡。終端機用不回顯的輸入，管線就讀 stdin 第一行。
        key = getpass.getpass("貼上 API key（不會顯示）：") if sys.stdin.isatty() else sys.stdin.readline()
        path = stt_api.save_key(key)
        print(f"API key 已存到 {path}（只有你的帳號讀得到）" if key.strip() else f"API key 已刪除（{path}）")
    if getattr(args, "clear_api_key", False):
        stt_api.save_key("")
        print("API key 已刪除")

    s = settings.load()
    print(f"自動摘要：{'開' if s['auto_summary'] else '關'}（設定檔 {config.SETTINGS_PATH}）")
    print(settings.SUMMARY_COST_NOTE)
    if s["stt_engine"] == "api":
        has_key = stt_api.load_key() is not None
        print(f"語音辨識：線上 API（{stt_api.host_of(s['stt_api_base_url'])}，模型 {s['stt_api_model']}，"
              f"key {'已設定' if has_key else '未設定'}）")
        print("⚠️ " + stt_api.warning(s["stt_api_base_url"]))
    else:
        print(f"語音辨識：本機 whisper（{SPEED_LABELS[s['local_speed']]}）")
    print(f"會議分類欄位：{'、'.join(s['categories'])}")
    scope = "；".join(f"{k}：{'、'.join(v)}" for k, v in s["mcp_scope"].items() if v) or "全部（標成不給 AI 助理的除外）"
    print(f"AI 助理讀取（MCP）：{'開' if s['mcp_enabled'] else '關'}｜逐字稿：{'給' if s['mcp_transcripts'] else '不給'}｜範圍：{scope}")
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    for idx, name in list_audio_devices():
        print(f"[{idx}] {name}")
    return 0


def _refresh_index(job: Path) -> None:
    """管線每個階段結束後順手重建 會議索引.md（vault 根＝工作資料夾的上一層）。"""
    from .index import INDEX_NAME, write_index

    try:
        path = write_index(job.parent)
        log(f"📇 索引已更新：{path}")
    except OSError as exc:  # 索引壞了不該讓主流程失敗
        log(f"⚠️ 索引更新失敗（{INDEX_NAME}）：{exc}")
    try:
        from .library import refresh_threads

        for path in refresh_threads(job.parent, job):
            log(f"🧵 專案追蹤已更新：{path}")
    except (OSError, ValueError) as exc:
        log(f"⚠️ 專案追蹤更新失敗：{exc}")


def cmd_index(args: argparse.Namespace) -> int:
    from .index import write_index

    path = write_index(Path(args.out).expanduser())
    log(f"📇 索引已更新：{path}")
    return 0


def _parse_labels(pairs: list[str] | None) -> dict[str, str]:
    """--label 客戶=A公司 --label 專案=（空＝未分類）"""
    out: dict[str, str] = {}
    for p in pairs or []:
        if "=" not in p:
            raise ValueError(f"--label 格式是 欄位=值：{p}")
        k, v = p.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _meeting_folder(path: str, out_root: Path) -> Path:
    p = Path(path).expanduser()
    if not p.is_dir() and (out_root / path).is_dir():
        p = out_root / path
    if not p.is_dir():
        raise FileNotFoundError(f"找不到會議資料夾：{path}")
    return p.resolve()


def cmd_live_check(args: argparse.Namespace) -> int:
    from . import live

    ok, msg = live.check_connection()
    print(("✅ " if ok else "❌ ") + msg)
    return 0 if ok else 1


def cmd_import(args: argparse.Namespace) -> int:
    from . import importer

    out_root = Path(args.out).expanduser()
    failed = 0
    for path in args.files:
        src = Path(path).expanduser()
        try:
            info = importer.inspect(src)
            when = datetime.strptime(info["recorded_at"], "%Y-%m-%dT%H:%M")
            job = importer.job_folder(out_root, when, info["name"], src.stem)
            importer.import_audio(src, job, labels=_parse_labels(args.label), language=args.language or "")
        except (ValueError, RuntimeError, OSError) as exc:
            log(f"❌ {src.name}：{exc}")
            failed += 1
            continue
        log(f"✅ {src.name} → {job}")
        _refresh_index(job)
        if args.transcribe:
            failed += main(["transcribe", str(job)]) != 0
    return 1 if failed else 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import main as mcp_main

    return mcp_main(Path(args.out).expanduser())


def cmd_label(args: argparse.Namespace) -> int:
    from . import library

    out_root = Path(args.out).expanduser()
    labels = _parse_labels(args.label)
    private = True if args.private else (False if args.public else None)
    for path in args.paths:
        folder = _meeting_folder(path, out_root)
        meta = library.write_meta(folder, labels=labels if labels else None, private=private)
        shown = "、".join(f"{k}＝{v}" for k, v in meta["labels"].items()) or "（未分類）"
        log(f"🏷️  {folder.name}：{shown}{'｜不給 AI 助理' if meta['private'] else ''}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    from . import library

    ms = library.filter_meetings(library.load_meetings(Path(args.out).expanduser()), _parse_labels(args.label),
                                 args.date_from, args.date_to)
    res = library.search(ms, args.query, include_transcript=not args.summary_only)
    for r in res[: args.limit]:
        m = r["meeting"]
        tags = " ".join(f"#{v}" for v in m.labels.values())
        print(f"\n{m.date} {m.clock}｜{m.title} {tags}\n  {m.folder}")
        for h in r["hits"]:
            print(f"  [{h['source']}{' ' + h['timestamp'] if h['timestamp'] else ''}] {h['text']}")
    log(f"\n🔎 {len(res)} 場符合「{args.query}」" + (f"（列前 {args.limit} 場）" if len(res) > args.limit else ""))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from . import library

    out_root = Path(args.out).expanduser()
    all_ms = library.load_meetings(out_root)
    if args.paths:
        ids = {_meeting_folder(p, out_root).name for p in args.paths}
        ms = [m for m in all_ms if m.id in ids]
    else:
        labels = _parse_labels(args.label)
        if not labels and not (args.date_from or args.date_to):
            raise ValueError("要給會議資料夾，或用 --label／--from／--to 選一組會議")
        ms = library.filter_meetings(all_ms, labels, args.date_from, args.date_to)
    if not ms:
        raise ValueError("沒有符合的會議")
    if len(ms) == 1:
        title, date = ms[0].title, ms[0].date
    else:
        title = args.title or (library.thread_key(_parse_labels(args.label)) or "會議彙整") + " 會議彙整"
        date = time.strftime("%Y-%m-%d")
    dest = Path(args.to).expanduser() if args.to else Path.home() / "Downloads"
    if dest.is_dir() or not dest.suffix:
        dest = dest / library.export_name(title, date, args.format)
    include_tr = args.transcript if args.transcript is not None else len(ms) == 1
    library.export(dest, title, ms, fmt=args.format, include_transcript=include_tr)
    log(f"📤 已匯出 {len(ms)} 場 → {dest}")
    return 0


def cmd_thread(args: argparse.Namespace) -> int:
    from . import library

    out_root = Path(args.out).expanduser()
    labels = _parse_labels(args.label)
    if not labels:
        raise ValueError("至少給一個 --label，例如 --label 客戶=A公司 --label 專案=官網改版")
    ms = library.filter_meetings(library.load_meetings(out_root), labels)
    if not ms:
        raise ValueError(f"沒有符合 {library.thread_key(labels)} 的會議")
    report, meta = None, ""
    if args.ai:
        if not config.claude_available():
            raise RuntimeError("找不到 claude CLI，無法請 Claude 整理")
        log(f"🧠 請 Claude 讀 {len(ms)} 場摘要整理進度（會用到你 Claude 方案的額度）…")
        report = library.project_report(labels, ms, model=args.model)
        meta = f"Claude 整理：{time.strftime('%Y-%m-%d %H:%M')}，讀了 {sum(1 for m in ms if m.summary_path.exists())} 場摘要"
    path = library.write_thread(out_root, labels, ms, ai_report=report, ai_meta=meta)
    log(f"🧵 專案追蹤已更新：{path}")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    from . import webapp

    if not getattr(args, "classic", False) and webapp.available():
        return webapp.main(Path(args.out).expanduser())
    if not getattr(args, "classic", False):
        log("ℹ️ 沒裝 pywebview，開舊版視窗（uv pip install pywebview 後就是新介面）")
    from .ui import main as ui_main

    return ui_main(Path(args.out))


def cmd_record(args: argparse.Namespace) -> Path:
    job = _job_dir_for(None, args.name, Path(args.out))
    job.mkdir(parents=True, exist_ok=True)
    wav = job / "audio.wav"
    info = record(wav, system_audio=args.system, mic_name=args.mic, source=args.source)
    extra = {"language": args.language} if getattr(args, "language", None) else {}
    update_run_json(job / "run.json", job=job.name, record=info, tool_version=__version__, **extra)
    log(f"錄音存於 {wav}")
    _refresh_index(job)
    return job


def cmd_transcribe(args: argparse.Namespace) -> Path:
    given = Path(args.path).expanduser()
    src = _resolve_audio(given)
    # 給的是資料夾（record／UI 產的工作資料夾）就在原地做，不要另開副本資料夾。
    job = given if given.is_dir() else _job_dir_for(src, args.name, Path(args.out))
    job.mkdir(parents=True, exist_ok=True)
    joblock.acquire(job, "transcribe")
    wav = job / "audio.wav"
    if src.resolve() != wav.resolve():
        log(f"整理音檔 → {wav}")
        ensure_wav16k(src, wav)
    info = probe(wav)
    log(f"音檔 {info['duration']/60:.1f} 分鐘（{info['codec']} {info['sample_rate']} Hz {info['channels']} ch）")
    _memory_hint()
    model_wav, levels = _model_wav(job, wav, args)
    run_json = job / "run.json"
    if not parse_attendees(getattr(args, "attendees", None)):
        # 匯入時或上次轉錄填過的名單要沿用，不然「只匯入，之後再轉」和「重轉」會把它清掉
        args.attendees = ", ".join(_saved_attendees(run_json)) or None
    lang = meeting_language(args, run_json)
    log(f"會議語言：{config.LANGUAGES.get(lang, lang)}")

    # 詞彙表：正確寫法進 whisper 提示；沒有檔就放範本
    if glossary.ensure_file(config.GLOSSARY):
        log(f"📝 已放詞彙表範本：{config.GLOSSARY}（填正確寫法與常見錯寫，之後每場都會用）")
    terms = glossary.load(config.GLOSSARY)
    base_prompt = args.prompt if getattr(args, "prompt", None) is not None else config.default_prompt(lang)
    prompt = glossary.whisper_prompt(base_prompt, terms, config.WHISPER_PROMPT_MAX_CHARS)
    if terms:
        log(f"詞彙表 {len(terms)} 條（提示用 {len(prompt)} 字）")
    attendees = parse_attendees(getattr(args, "attendees", None))

    update_run_json(run_json, job=job.name, source=str(src), audio=info, audio_levels=levels,
                    normalized=(model_wav != wav), attendees=attendees or None, tool_version=__version__,
                    language=lang)

    # 1. 語音辨識：本機 whisper（預設）或使用者自選的線上 API
    engine = stt_engine(args)
    t0 = time.time()
    if engine == "api":
        # 線上服務不帶任何提示。指令句：2026-11-17 OpenAI whisper-1 在收音偏遠的 47 秒錄音上把「請以繁體中文逐字記錄」
        # 回吐三次。詞彙表：11/19、11/22 兩場都把整串詞當成內容照抄（詞彙表是全域一份，
        # 會被帶進主題完全無關的會議）。繁體由後面的 OpenCC 轉；詞彙表照樣在轉完後修正已知錯寫、也照樣給摘要用。
        # 本機 whisper 不受影響，照舊帶完整提示（線上壞掉的段落改用本機補轉時也帶）。
        repair = _local_repair(job, model_wav, prompt, args, lang)
        segments, stt_info = _stt_api(job, model_wav, None, lang, local_repair=repair)
        if repair.meta:
            stt_info["local_repair"] = repair.meta
        prompt = ""
    else:
        segments, stt_info = _stt_local(job, model_wav, prompt, args, lang)
    whisper_sec = time.time() - t0
    if not segments:
        where = job / ("stt-api" if engine == "api" else "whisper-server.log")
        raise RuntimeError(f"語音辨識沒有產出任何段落，看 {where}")

    # 2. 幻覺去重 → 3. 繁體
    segments, halluc = collapse_hallucinations(segments, min_run=args.min_run)
    suspects = flag_suspects(segments)
    replaced = 0
    for s in segments:
        s.text = fix_punct(to_tw(s.text))
        s.text, n = glossary.apply(s.text, terms)
        replaced += n
    log(f"幻覺去重：合併 {len(halluc)} 組迴圈（{sum(r['repeats'] for r in halluc)} 段）；疑似幻覺句 {len(suspects)}；"
        f"已轉台灣正體；詞彙表換掉 {replaced} 處錯寫")

    coverage = hallucination_coverage(halluc, info["duration"])
    if engine == "api" and coverage >= STT_FAIL_COVERAGE:
        # 2026-11-19 實例：線上會議只錄麥克風（對方聲音隔著喇叭），OpenAI whisper-1 整段判成沒人講話，
        # 回詞彙表、拿掉提示後回「咳」×351；同一份錄音本機 whisper 轉得出完整內容。
        # 停在這裡：不把幻覺寫成逐字稿、也不拿去做摘要；畫面會提供「用本機重轉」。
        update_run_json(run_json, models_touched={"stt": {**stt_info, "prompt": prompt, "input": model_wav.name}},
                        hallucination_runs=halluc, hallucination_coverage=round(coverage, 3),
                        stt_failed={"engine": "api", "host": stt_info.get("base_url_host"),
                                    "coverage": round(coverage, 3), "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        other = next((k for k in config.LANGUAGES if k != lang), "en")
        raise SttFailed(
            f"線上語音辨識失敗：{coverage:.0%} 的時間是重複的幻覺（常見原因：會議語言選錯，例如英文會議選成中文；"
            f"或線上會議只錄了麥克風，對方聲音隔著喇叭）。錄音本身可能沒問題，改用本機重轉："
            f"meeting-local transcribe \"{job}\" --engine local（語言選錯就加 --language {other}）")

    update_run_json(
        run_json,
        models_touched={"stt": {**stt_info, "prompt": prompt, "input": model_wav.name}},
        whisper_seconds=round(whisper_sec),
        segments=len(segments),
        hallucination_runs=halluc,
        hallucination_coverage=round(coverage, 3),
        stt_failed=None,  # 這次轉成功，清掉上一次線上失敗的標記
        suspect_lines=len(suspects),
        glossary={"path": str(config.GLOSSARY), "terms": len(terms), "replacements": replaced},
    )

    # 4. 說話人分離 → 5. 輸出（共用 _diarize_and_write，diarize 子指令也走同一條）
    _diarize_and_write(job, wav, segments, halluc, args, model_wav=model_wav)
    return job


STT_FAIL_COVERAGE = 0.5  # 線上辨識結果有一半以上的時間是幻覺迴圈，就當這次辨識失敗
# 20%～50%：照常產出，但畫面提示「部分內容可能遺失」。實例：11/11 Meteor 那場 10:30–19:08 被一句重複 26 次吃掉（46%）
STT_PARTIAL_COVERAGE = 0.2


class SttFailed(RuntimeError):
    """線上語音辨識整段幻覺；錄音可能沒問題，該改用本機重轉。"""


def hallucination_coverage(runs: list[dict], duration: float) -> float:
    """幻覺迴圈佔音檔時長的比例（0～1；重疊的區段只算一次）。實作在 dedup，線上逐段檢查也用同一支。"""
    from .dedup import hallucination_coverage as _cov

    return _cov(runs, duration)


def stt_engine(args: argparse.Namespace) -> str:
    """--engine 優先；沒給就照設定檔（預設 local）。"""
    return getattr(args, "engine", None) or settings.load()["stt_engine"]


def local_speed(args: argparse.Namespace) -> str:
    return getattr(args, "speed", None) or settings.load()["local_speed"]


def meeting_language(args: argparse.Namespace, run_json: Path) -> str:
    """這場的語言：--language 優先，其次是這場 run.json 記的（錄音時選的、上次重轉用的），最後照預設。"""
    given = getattr(args, "language", None)
    if given:
        return given
    try:
        saved = json.loads(run_json.read_text(encoding="utf-8")).get("language")
    except (OSError, json.JSONDecodeError, AttributeError):
        saved = None
    return saved if saved in config.LANGUAGES else config.WHISPER_LANGUAGE


def _stt_local(job: Path, model_wav: Path, prompt: str, args: argparse.Namespace, language: str = config.WHISPER_LANGUAGE):
    """本機 whisper-server（stderr 導檔，程序保證收掉）。"""
    use_vad = bool(getattr(args, "vad", False)) and not getattr(args, "no_vad", False)
    speed = local_speed(args)
    server = WhisperServer(log_path=job / "whisper-server.log", vad=use_vad, background=(speed == "background"),
                           language=language)
    log(f"啟動 whisper-server（port {server.port}，VAD={'on' if server.vad else 'off'}，max-context={server.max_context}，"
        f"{SPEED_LABELS[speed]}），log → {server.log_path.name}")
    with server:
        log(f"whisper-server pid {server.pid} 就緒，開始推論（{SPEED_HINTS[speed]}）")
        raw_srt = server.transcribe(model_wav, prompt=prompt)
    assert server.is_gone(), "whisper-server 沒有結束"
    (job / "transcript.raw.bytes.srt").write_bytes(server.raw_bytes)  # 解碼前原樣，出事不必重跑 whisper
    (job / "transcript.raw.srt").write_text(raw_srt, encoding="utf-8")
    if server.repaired_chars or server.dropped_bytes:
        log(f"⚠️ whisper 輸出有切壞的中文字：接回 {server.repaired_chars} 字，丟掉 {server.dropped_bytes} 處接不回的殘缺字元")
    segments = parse_srt(raw_srt)
    log(f"whisper 完成：{len(segments)} 段；whisper-server pid {server.pid} 已結束")
    info = {"engine": f"whisper.cpp whisper-server ({server.binary})", "model": str(server.model),
            "vad": server.vad, "max_context": server.max_context, "speed": speed, "gpu": server.gpu,
            "threads": server.threads, "local": True}
    return segments, info


class _LocalRepair:
    """線上辨識壞掉的段落改用本機 whisper 補轉（只轉那幾段；整場不改本機、補轉的段落不會再上傳）。"""

    def __init__(self, job: Path, model_wav: Path, prompt: str, args: argparse.Namespace, language: str):
        self.job, self.model_wav, self.prompt, self.args, self.language = job, model_wav, prompt, args, language
        self.meta: dict = {}

    def __call__(self, spans: list[tuple[float, float]]) -> list[list]:
        from .stt_api import cut_wav

        work = self.job / "stt-api"
        work.mkdir(parents=True, exist_ok=True)
        speed = local_speed(self.args)
        server = WhisperServer(log_path=work / "whisper-server.repair.log", vad=False,
                               background=(speed == "background"), language=self.language)
        out: list[list] = []
        with server:
            for k, (start, end) in enumerate(spans, 1):
                piece = cut_wav(self.model_wav, start, end, work / f"repair-{k:02d}.wav")
                try:
                    raw = server.transcribe(piece, prompt=self.prompt)
                finally:
                    piece.unlink(missing_ok=True)
                segs = []
                for s in parse_srt(raw):
                    s.start, s.end = s.start + start, min(s.end + start, end)
                    segs.append(s)
                out.append(segs)
        self.meta = {"engine": f"whisper.cpp whisper-server ({server.binary})", "model": str(server.model),
                     "spans": [[round(s, 1), round(e, 1)] for s, e in spans], "prompt": self.prompt, "local": True}
        return out


def _local_repair(job: Path, model_wav: Path, prompt: str, args: argparse.Namespace, language: str) -> _LocalRepair:
    return _LocalRepair(job, model_wav, prompt, args, language)


def _stt_api(job: Path, model_wav: Path, prompt: str | None, language: str = config.WHISPER_LANGUAGE,
             local_repair=None):
    """使用者自選的線上 API：上傳錄音，回來的段落跟本機路線走同一條後處理。"""
    from . import stt_api

    s = settings.load()
    base, model = s["stt_api_base_url"], s["stt_api_model"]
    key = stt_api.load_key()
    if not key:
        raise RuntimeError("選了線上語音辨識，但還沒填 API key：在視窗的「線上 API 設定…」填，"
                           "或執行 meeting-local config --set-api-key")
    log("⚠️ " + stt_api.warning(base))
    log(f"線上語音辨識：{stt_api.host_of(base)}，模型 {model}")
    segments, info = stt_api.transcribe(model_wav, job, base, model, key, language, prompt,
                                        log=log, chunk_seconds=config.STT_CHUNK_SECONDS, local_repair=local_repair)
    from .srt import render_srt

    (job / "transcript.raw.srt").write_text(render_srt(segments), encoding="utf-8")
    log(f"線上語音辨識完成：{len(segments)} 段，{info.get('requests', info['chunks'])} 次上傳，{info['seconds']} 秒")
    return segments, info


def _diarize_and_write(job: Path, wav: Path, segments, halluc: list[dict], args: argparse.Namespace,
                       model_wav: Path | None = None) -> None:
    diar: list[dict] = []
    talk: dict[str, float] = {}
    diar_models: dict = {}
    if not getattr(args, "no_diarize", False):
        from .diarize import assign_speakers, diarize_isolated, minor_speakers, talk_time

        t1 = time.time()
        n_spk = _effective_speakers(args)
        src_wav = model_wav or wav
        background = local_speed(args) == "background"
        threads = 1 if background else config.DIARIZE_THREADS
        log(f"說話人分離（sherpa-onnx，本機；人數={'自動' if n_spk < 0 else n_spk}，門檻={args.threshold}，音檔={src_wav.name}，"
            f"{threads} 執行緒{'，背景優先權' if background else ''}）…")
        diar = diarize_isolated(src_wav, num_speakers=n_spk, threshold=args.threshold, num_threads=threads,
                                nice=config.BACKGROUND_NICE if background else 0, log=log)
        minor = minor_speakers(diar) if n_spk < 0 else set()
        assign_speakers(segments, diar, ignore=minor)
        talk = talk_time(diar, ignore=minor)
        diar_models = {"segmentation": config.SEG_MODEL_DIRNAME, "embedding": config.EMB_MODEL_FILENAME,
                       "num_speakers_arg": n_spk, "threshold": args.threshold, "input": src_wav.name,
                       "threads": threads, "background": background,
                       "minor_speakers_absorbed": sorted(minor)}
        log(f"說話人分離完成：{len(talk)} 人（另 {len(minor)} 個零碎群併入前後說話人），{time.time()-t1:.0f} 秒；發言秒數 {talk}")
        write_speakers_json(job / "speakers.json", diar, talk, diar_models)
        if n_spk < 0 and len(talk) > 5:
            log(f"⚠️ 分出 {len(talk)} 個 speaker，真實會議多半是切太碎。知道幾個人就用 --speakers N（或 UI 填與會者），"
                f"或加大 --threshold（例 1.3）後跑 `meeting-local diarize {job}`")

    write_srt(job / "transcript.srt", segments)
    write_by_minute(job / "transcript-by-minute.txt", segments, source=wav.name, halluc_report=halluc)
    rc, gate_out = run_tw_gate(job / "transcript.srt")
    if rc is None:
        log(gate_out)
    else:
        log(f"台灣用語 gate exit {rc}" + ("（乾淨）" if rc == 0 else f"：\n{gate_out}"))
    run_json = job / "run.json"
    prev = update_run_json(run_json)
    touched = dict(prev.get("models_touched") or {})
    touched["diarization"] = {**diar_models, "engine": "sherpa-onnx", "local": True} if diar_models else None
    update_run_json(run_json, models_touched=touched, speakers=talk, tw_gate_exit=rc)
    log(f"✅ 逐字稿完成：{job}")
    for f in ("transcript.srt", "transcript-by-minute.txt", "speakers.json", "whisper-server.log", "run.json"):
        p = job / f
        if p.exists():
            print(f"   {p.name:28s} {p.stat().st_size:>10,d} bytes")
    _refresh_index(job)


_SPEAKER_PREFIX = re.compile(r"^\[(SPEAKER_\d+)\]\s*")


def _load_segments_from_job(job: Path):
    """從既有 transcript.srt 讀回段落（剝掉舊 speaker 前綴、還原幻覺旗標）。"""
    srt_path = job / "transcript.srt"
    if not srt_path.exists():
        raise FileNotFoundError(f"{job} 缺 transcript.srt，先跑 transcribe")
    segments = parse_srt(srt_path.read_text(encoding="utf-8"))
    for s in segments:
        m = _SPEAKER_PREFIX.match(s.text)
        if m:
            s.text = s.text[m.end():]
        if s.text.startswith("[幻覺，已略]"):
            s.flag = "hallucination"
    return segments


def cmd_diarize(args: argparse.Namespace) -> Path:
    """只重跑說話人分離（不重跑 whisper），用來調 --speakers／--threshold。"""
    job = Path(args.path).expanduser()
    if not job.is_dir():
        job = job.parent
    joblock.acquire(job, "diarize")
    wav = job / "audio.wav"
    if not wav.exists():
        raise FileNotFoundError(f"{job} 缺 audio.wav")
    segments = _load_segments_from_job(job)
    prev = update_run_json(job / "run.json")
    halluc = prev.get("hallucination_runs") or []
    if not getattr(args, "attendees", None) and prev.get("attendees"):
        args.attendees = "、".join(prev["attendees"])
    args.no_diarize = False
    norm = job / "audio.norm.wav"
    _diarize_and_write(job, wav, segments, halluc, args, model_wav=norm if norm.exists() else None)
    return job


def cmd_entities(args: argparse.Namespace) -> Path:
    from .summarize import build_entities, plain_text_of

    job = Path(args.path).expanduser()
    if not job.is_dir():
        job = job.parent
    joblock.acquire(job, "entities")
    by_minute_path = job / "transcript-by-minute.txt"
    srt_path = job / "transcript.srt"
    if not by_minute_path.exists() or not srt_path.exists():
        raise FileNotFoundError(f"{job} 缺 transcript-by-minute.txt／transcript.srt，先跑 transcribe")
    segments = parse_srt(srt_path.read_text(encoding="utf-8"))
    log("產專名候選表（claude -p）…")
    gl = glossary.markdown_block(glossary.load(config.GLOSSARY))
    md, rows = build_entities(by_minute_path.read_text(encoding="utf-8"), plain_text_of(segments), model=args.model,
                              glossary_md=gl)
    (job / "entities.md").write_text(md, encoding="utf-8")
    update_run_json(job / "run.json", entities={"count": len(rows), "model": f"claude CLI ({args.model or 'default'})"})
    log(f"✅ entities.md：{len(rows)} 個候選 → {job / 'entities.md'}")
    print("   請打開填「確認正解」欄，再跑 summarize；直接跑也可以，未填的會列成未確認專名。")
    return job


NOTES_NAME = "notes.md"


def _read_notes(job: Path) -> str | None:
    """會議中的手記（網頁介面錄音時寫的 notes.md）；沒有就 None。"""
    try:
        return (job / NOTES_NAME).read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None


def cmd_summarize(args: argparse.Namespace) -> Path:
    from .summarize import build_summary, safe_title

    job = Path(args.path).expanduser()
    if not job.is_dir():
        job = job.parent
    joblock.acquire(job, "summarize")
    by_minute_path = job / "transcript-by-minute.txt"
    if not by_minute_path.exists():
        raise FileNotFoundError(f"{job} 缺 transcript-by-minute.txt，先跑 transcribe")
    ent_path = job / "entities.md"
    if not ent_path.exists():
        log("沒有 entities.md，先產專名候選表")
        cmd_entities(args)
    entities_md = ent_path.read_text(encoding="utf-8")
    log("產摘要（claude -p）…")
    stamp_m = _STAMP_RE.match(job.name)
    meeting_time = f"{stamp_m.group(1)} {stamp_m.group(2)}:{stamp_m.group(3)}" if stamp_m else None
    prev = update_run_json(job / "run.json")
    attendees = parse_attendees(getattr(args, "attendees", None)) or list(prev.get("attendees") or [])
    gl = glossary.markdown_block(glossary.load(config.GLOSSARY))
    from .summarize import missing_spans

    stt = (prev.get("models_touched") or {}).get("stt")
    gaps = missing_spans(prev.get("hallucination_runs"))
    if gaps:
        log(f"⚠️ 逐字稿有 {len(gaps)} 段沒轉出內容，摘要最上面會加警告")
    md, title = build_summary(by_minute_path.read_text(encoding="utf-8"), entities_md, source=job.name,
                              model=args.model, meeting_time=meeting_time, attendees=attendees, glossary_md=gl,
                              notes_md=_read_notes(job), stt=stt, gaps=gaps)
    (job / "summary.md").write_text(md, encoding="utf-8")
    update_run_json(job / "run.json", title=title, attendees=attendees or None,
                    summary={"model": f"claude CLI ({args.model or 'default'})", "bytes": len(md.encode("utf-8"))})
    log(f"✅ summary.md → {job / 'summary.md'}｜標題：{title}")

    # 資料夾改名：<時間戳>-<標題>，讓 Finder 一眼看出是哪場。已含標題就不動。
    base = stamp_m.group(0) if stamp_m else job.name
    new_name = f"{base}-{safe_title(title)}"
    if job.name != new_name and not getattr(args, "no_rename", False):
        target = job.parent / new_name
        if target.exists():
            log(f"⚠️ 想改名成 {new_name} 但已存在，資料夾維持 {job.name}")
        else:
            job.rename(target)
            joblock.moved(job, target)
            job = target
            log(f"📁 資料夾改名 → {job}")
    _refresh_index(job)
    return job


_STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})")


SUMMARY_FAILED = 3  # 逐字稿完成，摘要沒做成（UI 用來分辨「全失敗」）
STT_FAILED = 4  # 線上語音辨識整段幻覺（UI 用來顯示「用本機重轉」）


def want_summary(args: argparse.Namespace) -> bool:
    """--summary／--no-summary 優先；都沒給就照設定檔（預設關：摘要會用到使用者自己的 Claude 額度）。"""
    flag = getattr(args, "summary", None)
    return settings.auto_summary() if flag is None else bool(flag)


def cmd_all(args: argparse.Namespace) -> Path | int:
    if args.path:
        job = cmd_transcribe(args)
    else:
        job = cmd_record(args)
        args.path = str(job)
        job = cmd_transcribe(args)
    args.path = str(job)
    if not want_summary(args):
        log(f"ℹ️ 只做逐字稿（自動摘要沒開）。要這場的摘要：meeting-local summarize \"{job}\"，或在視窗按「產生這場摘要」。")
        return job
    if not config.claude_available():
        log(f"⚠️ 找不到 Claude Code（{config.CLAUDE_BIN}），這次只做逐字稿。裝好並登入後可補做：meeting-local summarize \"{job}\"")
        return SUMMARY_FAILED
    try:
        cmd_entities(args)
        job = cmd_summarize(args)
    except (RuntimeError, ValueError, TimeoutError) as exc:
        log(f"⚠️ 逐字稿已完成，摘要沒做成：{exc}")
        return SUMMARY_FAILED
    return job


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="meeting-local", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"meeting-local {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common_out(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--out", default=str(config.OUT_ROOT), help=f"輸出根目錄（預設 {config.OUT_ROOT}）")
        sp.add_argument("--name", help="工作資料夾名稱（預設 YYYY-MM-DD-HHMM）")

    def common_attendees(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--attendees", help="與會者，逗號分隔（例「Amy, David, 小明」）：沒給 --speakers 就照人數分離；摘要依內容推定誰說的")

    def common_diarize(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--speakers", type=int, default=-1, help="說話人數；-1 自動（知道幾個人就給，最準；有 --attendees 時預設照名單人數）")
        sp.add_argument("--threshold", type=float, default=config.DIARIZE_THRESHOLD,
                        help=f"自動分群門檻，越大分出的人越少（預設 {config.DIARIZE_THRESHOLD}；真實會議 0.5 會爆成上百人）")

    def common_language(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--language", choices=list(config.LANGUAGES), default=None,
                        help="會議語言：zh 中文／en 英文（英文會議選 zh 會被翻成中文、容易幻覺）；"
                             "沒給就用這場上次的設定，再沒有就照預設")

    def common_transcribe(sp: argparse.ArgumentParser) -> None:
        common_diarize(sp)
        sp.add_argument("--no-diarize", action="store_true", help="跳過說話人分離")
        sp.add_argument("--vad", action="store_true", default=config.WHISPER_VAD,
                        help=f"開 whisper VAD（預設{'開' if config.WHISPER_VAD else '關'}：小聲錄音會被 VAD 當靜音丟掉）")
        sp.add_argument("--no-vad", action="store_true", help="關掉 whisper VAD（蓋過 --vad）")
        sp.add_argument("--no-normalize", action="store_true", help="不做響度正規化，直接用原檔辨識")
        sp.add_argument("--min-run", type=int, default=3, help="連續幾段相同視為幻覺迴圈（預設 3）")
        sp.add_argument("--prompt", default=None,
                        help="whisper 初始提示（預設依會議語言；詞彙表的正確寫法會自動接在後面）")
        common_language(sp)
        sp.add_argument("--engine", choices=settings.ENGINES, default=None,
                        help="這次的語音辨識：local 本機 whisper／api 線上 API（會上傳錄音）；沒給就照設定")
        sp.add_argument("--speed", choices=settings.LOCAL_SPEEDS, default=None,
                        help="本機 whisper 速度：fast 全速／background 不卡電腦但較慢；沒給就照設定")

    def common_claude(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--model", default=config.CLAUDE_MODEL, help="claude CLI 模型（預設用 CLI 預設）")
        sp.add_argument("--no-rename", action="store_true", help="摘要後不要把資料夾改成「時間戳-標題」")

    def common_record(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--system", action="store_true", help="同時錄系統音（＝--source both；需 BlackHole 2ch）")
        sp.add_argument("--source", choices=("mic", "system", "both"), default=None,
                        help="錄音來源：mic 只錄麥克風／system 只錄系統音／both 兩者混音（預設 mic，--system 等於 both）")
        sp.add_argument("--mic", help="指定麥克風名稱（子字串）")

    sub.add_parser("doctor", help="檢查零件").set_defaults(func=cmd_doctor)
    sub.add_parser("devices", help="列音訊裝置").set_defaults(func=cmd_devices)

    sp = sub.add_parser("index", help="重建 會議索引.md（Obsidian 用）")
    sp.add_argument("--out", default=str(config.OUT_ROOT), help=f"vault 根目錄（預設 {config.OUT_ROOT}）")
    sp.set_defaults(func=cmd_index)

    def common_filter(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--label", action="append", metavar="欄位=值", help="分類篩選，可重複（值留空＝未分類）")
        sp.add_argument("--from", dest="date_from", metavar="YYYY-MM-DD")
        sp.add_argument("--to-date", dest="date_to", metavar="YYYY-MM-DD")
        sp.add_argument("--out", default=str(config.OUT_ROOT), help=f"會議根目錄（預設 {config.OUT_ROOT}）")

    sp = sub.add_parser("mcp", help="MCP 伺服器（stdio）：讓你授權的 AI 助理讀會議；要先在 App 或 config --mcp on 打開")
    sp.add_argument("--out", default=str(config.OUT_ROOT), help=f"會議根目錄（預設 {config.OUT_ROOT}）")
    sp.set_defaults(func=cmd_mcp)

    sp = sub.add_parser("live-check", help="測試即時字幕的翻譯連線（送一句固定的英文給 Claude，不含會議內容）")
    sp.set_defaults(func=cmd_live_check)

    sp = sub.add_parser("import", help="匯入現成的音檔（手機錄音等）變成會議；原檔不動，不會蓋掉既有的會議")
    sp.add_argument("files", nargs="+")
    sp.add_argument("--out", default=str(config.OUT_ROOT))
    sp.add_argument("--label", action="append", default=[], help="分類，例：--label 客戶=A公司")
    sp.add_argument("--language", choices=config.LANGUAGES, default=None)
    sp.add_argument("--transcribe", action="store_true", help="匯入後接著轉逐字稿")
    sp.set_defaults(func=cmd_import)

    sp = sub.add_parser("label", help="替會議設定分類（例：--label 客戶=A公司 --label 專案=官網改版）")
    sp.add_argument("paths", nargs="+", help="會議資料夾（可只給資料夾名稱）")
    sp.add_argument("--label", action="append", metavar="欄位=值", help="可重複；值留空＝清掉該欄位")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--private", action="store_true", help="這場不給 AI 助理讀")
    g.add_argument("--public", action="store_true", help="取消「不給 AI 助理讀」")
    sp.add_argument("--out", default=str(config.OUT_ROOT), help=f"會議根目錄（預設 {config.OUT_ROOT}）")
    sp.set_defaults(func=cmd_label)

    sp = sub.add_parser("search", help="關鍵字搜尋摘要與逐字稿（多個詞空白分隔＝都要出現）")
    sp.add_argument("query")
    sp.add_argument("--summary-only", action="store_true", help="只搜摘要")
    sp.add_argument("--limit", type=int, default=20)
    common_filter(sp)
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("export", help="匯出成 Markdown／HTML：給會議資料夾，或用 --label 匯出一整組")
    sp.add_argument("paths", nargs="*", help="會議資料夾（不給就用 --label／--from 選）")
    sp.add_argument("--format", choices=("md", "html"), default="md")
    sp.add_argument("--to", help="輸出檔或資料夾（預設 ~/Downloads）")
    sp.add_argument("--title", help="多場彙整的標題")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--transcript", dest="transcript", action="store_true", default=None, help="附逐字稿（單場預設附）")
    g.add_argument("--no-transcript", dest="transcript", action="store_false", help="不附逐字稿（多場預設不附）")
    common_filter(sp)
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("thread", help="專案追蹤：同客戶／專案的時間線＋跨會議待辦，寫到 _專案追蹤/")
    sp.add_argument("--ai", action="store_true", help="另請 Claude 讀各場摘要整理進度、前後不一致、下次要追的事（用你的 Claude 額度）")
    sp.add_argument("--model", default=config.CLAUDE_MODEL)
    common_filter(sp)
    sp.set_defaults(func=cmd_thread)

    sp = sub.add_parser("ui", help="開視窗：會議庫＋錄音（--classic＝舊版 tkinter 視窗）")
    sp.add_argument("--out", default=str(config.OUT_ROOT), help=f"輸出根目錄（預設 {config.OUT_ROOT}）")
    sp.add_argument("--classic", action="store_true", help="開舊版 tkinter 視窗")
    sp.set_defaults(func=cmd_ui)

    sp = sub.add_parser("record", help="錄音")
    common_out(sp); common_record(sp); common_language(sp)
    sp.set_defaults(func=cmd_record)

    sp = sub.add_parser("transcribe", help="轉錄＋去重＋繁體＋說話人分離")
    sp.add_argument("path", help="wav／任何音訊檔，或已有 audio.wav 的資料夾")
    common_out(sp); common_transcribe(sp); common_attendees(sp)
    sp.set_defaults(func=cmd_transcribe)

    sp = sub.add_parser("diarize", help="只重跑說話人分離（調 --speakers／--threshold 用，不重跑 whisper）")
    sp.add_argument("path", help="工作資料夾")
    common_diarize(sp); common_attendees(sp)
    sp.set_defaults(func=cmd_diarize)

    sp = sub.add_parser("entities", help="產專名候選表（Claude）")
    sp.add_argument("path", help="工作資料夾")
    common_claude(sp)
    sp.set_defaults(func=cmd_entities)

    sp = sub.add_parser("summarize", help="產摘要（Claude）")
    sp.add_argument("path", help="工作資料夾")
    common_claude(sp); common_attendees(sp)
    sp.set_defaults(func=cmd_summarize)

    sp = sub.add_parser("all", help="錄音（可略）→ 轉錄 →（自動摘要開著才做）專名表 → 摘要")
    sp.add_argument("path", nargs="?", help="已有音檔就給路徑；不給就先錄音")
    common_out(sp); common_record(sp); common_transcribe(sp); common_claude(sp); common_attendees(sp)
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--summary", dest="summary", action="store_true", default=None,
                   help="這次要做摘要（蓋過設定；會用到你 Claude 方案的額度）")
    g.add_argument("--no-summary", dest="summary", action="store_false", help="這次只做逐字稿（蓋過設定）")
    sp.set_defaults(func=cmd_all)

    sp = sub.add_parser("config", help="看或改設定（自動摘要、語音辨識引擎、線上 API）")
    sp.add_argument("--auto-summary", choices=("on", "off"), help="轉完逐字稿後自動用 Claude 產生摘要")
    sp.add_argument("--engine", choices=settings.ENGINES, help="預設語音辨識：local 本機 whisper／api 線上 API（會上傳錄音）")
    sp.add_argument("--speed", choices=settings.LOCAL_SPEEDS, help="本機 whisper 預設速度：fast／background")
    sp.add_argument("--api-url", help="線上 API 網址（OpenAI 相容，例 https://api.openai.com/v1、https://api.groq.com/openai/v1）")
    sp.add_argument("--api-model", help="線上 API 模型（例 whisper-1、whisper-large-v3）")
    sp.add_argument("--set-api-key", action="store_true", help="輸入線上 API key（不顯示；存成只有自己讀得到的檔）")
    sp.add_argument("--clear-api-key", action="store_true", help="刪掉存著的線上 API key")
    sp.add_argument("--mcp", choices=("on", "off"), help="讓你授權的 AI 助理透過 MCP 讀會議（只讀）")
    sp.add_argument("--mcp-transcripts", choices=("on", "off"), help="AI 助理可不可以讀逐字稿（off＝只給摘要）")
    sp.add_argument("--categories", help="會議分類欄位，逗號分隔（預設：客戶,專案）")
    sp.set_defaults(func=cmd_config)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc = args.func(args)
    except KeyboardInterrupt:
        print("\n中斷。", file=sys.stderr)
        return 130
    except SttFailed as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return STT_FAILED
    except (RuntimeError, FileNotFoundError, TimeoutError, ValueError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    finally:
        joblock.release_all()
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
