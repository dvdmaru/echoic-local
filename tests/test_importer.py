"""匯入音檔。需要 ffmpeg 的測試在缺件時略過（CI 是 Ubuntu、沒有這些）。"""
import json
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from meeting_local import audio, config, importer, library, settings, webapp

needs_ffmpeg = pytest.mark.skipif(not Path(config.FFMPEG).exists() or not Path(config.FFPROBE).exists(), reason="沒有 ffmpeg（CI）")


def tone(path: Path, *args: str, seconds: float = 3) -> Path:
    subprocess.run([config.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", *args, str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def wait_done(api: webapp.Api) -> dict:
    for _ in range(1000):
        done = api.poll(0)["done"]
        if done:
            return done
        time.sleep(0.01)
    raise AssertionError("背景工作沒有結束")


@pytest.fixture
def api(tmp_path, monkeypatch):
    root = tmp_path / "meetings"
    root.mkdir()
    monkeypatch.setattr(settings.config, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings.config, "STT_API_KEY_PATH", tmp_path / "stt-api-key")
    return webapp.Api(root)


# ------------------------------------------------------------ 檔名、時間
@pytest.mark.parametrize("stem,want", [
    ("20261230 143012", datetime(2026, 12, 30, 14, 30)),
    ("2026-12-30-1430-客戶會議", datetime(2026, 12, 30, 14, 30)),
    ("Recording_20261230_143012", datetime(2026, 12, 30, 14, 30)),
    ("2026-12-30 14.30.12", datetime(2026, 12, 30, 14, 30)),
    ("新錄音 12", None), ("20261399 250000", None), ("0912345678", None), ("20991230 143012", None),
])
def test_time_from_file_name(stem, want):
    assert importer._from_name(stem) == want


@pytest.mark.parametrize("name,want", [
    ("新錄音 12.m4a", ""), ("New Recording 3.m4a", ""), ("20261230 143012.m4a", ""), ("錄音.m4a", ""), ("Voice 001.m4a", ""),
    ("客戶訪談.m4a", "客戶訪談"), ("2026-12-30-1430-官網會議.mp3", "官網會議"), ("Recording studio tour.mp3", "Recording studio tour"),
])
def test_suggested_name_skips_auto_generated_names(name, want):
    assert importer.suggested_name(Path(name)) == want


@needs_ffmpeg
def test_recorded_at_prefers_tag_then_mtime(tmp_path):
    f = tone(tmp_path / "新錄音 1.m4a", "-metadata", "creation_time=2026-12-30T06:12:33Z")
    when, source = importer.recorded_at(f)
    assert source == "tags" and when.timestamp() == datetime.fromisoformat("2026-12-30T06:12:33+00:00").timestamp()
    g = tone(tmp_path / "新錄音 2.mp3")
    os.utime(g, (1_790_000_000, 1_790_000_000))
    when, source = importer.recorded_at(g)
    assert source == "mtime" and when == datetime.fromtimestamp(1_790_000_000)


def test_job_folder_never_reuses_an_existing_meeting(tmp_path):
    when, src = datetime(2026, 12, 30, 14, 30), Path("新錄音 1.m4a")
    a = importer.job_folder(tmp_path, when, "", src.stem)
    assert a.name == "2026-12-30-1430"
    a.mkdir()
    b = importer.job_folder(tmp_path, when, "", src.stem)
    assert b.name == "2026-12-30-1430-新錄音1"
    b.mkdir()
    assert importer.job_folder(tmp_path, when, "", src.stem).name == "2026-12-30-1430-新錄音1-2"
    assert importer.job_folder(tmp_path, when, "../../x", src.stem).parent == tmp_path


# ------------------------------------------------------------ 轉檔
@needs_ffmpeg
@pytest.mark.parametrize("ext,args", [
    ("m4a", ["-c:a", "aac"]), ("M4A", ["-c:a", "alac", "-f", "ipod"]), ("wav", []), ("aiff", []), ("flac", []), ("caf", []),
    ("aac", ["-c:a", "aac"]), ("wma", ["-c:a", "wmav2"]), ("mka", ["-c:a", "aac"]),
])
def test_import_common_formats(tmp_path, ext, args):
    src = tone(tmp_path / f"錄音 檔.{ext}", *args)
    before = src.read_bytes()
    job = tmp_path / "out" / "2026-12-30-1430"
    importer.import_audio(src, job, labels={"客戶": "甲"}, attendees=["小明"], language="en")
    assert audio.is_whisper_ready(job / "audio.wav")
    assert src.read_bytes() == before
    run = json.loads((job / "run.json").read_text(encoding="utf-8"))
    assert run["language"] == "en" and run["attendees"] == ["小明"] and abs(run["audio"]["duration"] - 3) < 0.3
    m = library.load_meetings(job.parent)[0]
    assert (m.date, m.clock, m.labels["客戶"]) == ("2026-12-30", "14:30", "甲")


@needs_ffmpeg
def test_video_file_imports_sound_only(tmp_path):
    src = tmp_path / "v.mp4"
    subprocess.run([config.FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=64x64", "-f", "lavfi", "-i",
                    "sine=duration=3", "-c:v", "mpeg4", "-c:a", "aac", str(src)], check=True, stdin=subprocess.DEVNULL)
    importer.import_audio(src, tmp_path / "out" / "j")
    assert audio.is_whisper_ready(tmp_path / "out" / "j" / "audio.wav")


@needs_ffmpeg
def test_bad_files_are_explained_and_leave_nothing(tmp_path):
    bad = tmp_path / "壞掉.m4a"
    bad.write_bytes(b"not audio" * 500)
    with pytest.raises(ValueError, match="讀不到聲音"):
        importer.inspect(bad)
    job = tmp_path / "out" / "2026-12-30-1430"
    with pytest.raises(RuntimeError, match="讀不出聲音"):
        importer.import_audio(bad, job)
    assert not job.exists() and not list(tmp_path.glob("out/.*"))
    short = tone(tmp_path / "短.wav", seconds=0.3)
    with pytest.raises(RuntimeError, match="幾乎沒有聲音"):
        importer.import_audio(short, job)
    assert not job.exists() and not list(tmp_path.glob("out/.*"))


@needs_ffmpeg
def test_import_refuses_existing_folder(tmp_path):
    job = tmp_path / "2026-12-30-1430"
    job.mkdir()
    (job / "audio.wav").write_bytes(b"someone else")
    with pytest.raises(FileExistsError):
        importer.import_audio(tone(tmp_path / "x.wav"), job)
    assert (job / "audio.wav").read_bytes() == b"someone else"
    assert not list(tmp_path.glob(".importing-*"))


@needs_ffmpeg
def test_failed_conversion_keeps_the_recording_that_was_there(tmp_path):
    # 指令列 transcribe <壞檔> 可能對到既有的會議資料夾；轉檔失敗不能動到那場的錄音
    dst = tmp_path / "audio.wav"
    dst.write_bytes(b"original recording")
    bad = tmp_path / "bad.m4a"
    bad.write_bytes(b"not audio" * 500)
    with pytest.raises(RuntimeError):
        audio.ensure_wav16k(bad, dst)
    assert dst.read_bytes() == b"original recording"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["audio.wav", "bad.m4a"]


def test_job_folder_matches_names_like_the_mac_file_system(tmp_path):
    when = datetime(2026, 12, 30, 14, 30)
    (tmp_path / "2026-12-30-1430-abc").mkdir()
    assert importer.job_folder(tmp_path, when, "ABC", "x").name == "2026-12-30-1430-ABC-2"
    (tmp_path / "2026-12-30-1430-cafe\u0301").mkdir()
    assert importer.job_folder(tmp_path, when, "caf\u00e9", "x").name.endswith("-2")


def test_sweep_only_removes_old_leftovers(tmp_path):
    old, new, meeting = tmp_path / ".importing-old", tmp_path / ".importing-new", tmp_path / "2026-12-30-1430"
    for p in (old, new, meeting):
        p.mkdir()
    os.utime(old, (1_790_000_000, 1_790_000_000))
    os.utime(meeting, (1_790_000_000, 1_790_000_000))
    importer._sweep(tmp_path)
    assert not old.exists() and new.exists() and meeting.exists()


# ------------------------------------------------------------ 畫面接線
@needs_ffmpeg
def test_api_pick_then_import(api, tmp_path, monkeypatch):
    src = tone(tmp_path / "客戶訪談.m4a", "-metadata", "creation_time=2026-12-30T06:12:33Z")
    monkeypatch.setattr(api, "_ask_open", lambda: src)
    info = api.pick_audio()
    assert info["ok"] and info["file"] == "客戶訪談.m4a" and info["name"] == "客戶訪談" and info["recorded_from"] == "tags"
    assert str(tmp_path) not in json.dumps(info, ensure_ascii=False)
    r = api.import_audio({"recorded_at": info["recorded_at"], "name": info["name"], "labels": {"客戶": "乙"}, "attendees": "A, B",
                          "language": "zh"})
    assert r["ok"]
    assert wait_done(api)["ok"]
    m = api.get_meeting(r["job"])
    assert m["has_audio"] and m["labels"]["客戶"] == "乙" and m["attendees"] == ["A", "B"]
    assert api.import_audio({"recorded_at": info["recorded_at"]})["ok"] is False  # 匯入完要重新選檔


def test_api_import_needs_a_picked_file_and_valid_time(api, tmp_path):
    assert "先選" in api.import_audio({"recorded_at": "2026-12-30T14:30", "path": "/etc/hosts"})["error"]
    api._picked = tmp_path / "x.m4a"
    assert "錄音時間" in api.import_audio({"recorded_at": ""})["error"]


def test_api_import_waits_for_running_job(api, tmp_path):
    gate = threading.Event()
    api._picked = tmp_path / "x.m4a"
    api._start("pipeline", "x", lambda: gate.wait(5) and {"ok": True})
    assert "還在跑" in api.import_audio({"recorded_at": "2026-12-30T14:30"})["error"]
    gate.set()
    wait_done(api)


@needs_ffmpeg
def test_cancel_or_bad_pick_keeps_previous_choice(api, tmp_path, monkeypatch):
    good = tone(tmp_path / "a.wav")
    monkeypatch.setattr(api, "_ask_open", lambda: good)
    assert api.pick_audio()["ok"]
    monkeypatch.setattr(api, "_ask_open", lambda: None)
    assert api.pick_audio()["cancelled"]
    bad = tmp_path / "b.txt"
    bad.write_text("x")
    monkeypatch.setattr(api, "_ask_open", lambda: bad)
    assert "讀不到聲音" in api.pick_audio()["error"]
    assert api._picked == good


def test_rename_after_summary_opens_the_same_meeting(api):
    root = api._out_root
    (root / "2026-12-30-1430").mkdir()
    (root / "2026-12-30-1430-客戶訪談").mkdir()
    inode = api._inode("2026-12-30-1430")
    (root / "2026-12-30-1430").rename(root / "2026-12-30-1430-AI週會")
    assert api._resolve("2026-12-30-1430", inode) == "2026-12-30-1430-AI週會"
    assert api._resolve("2026-12-30-1430-客戶訪談", api._inode("2026-12-30-1430-客戶訪談")) == "2026-12-30-1430-客戶訪談"


def test_recording_never_lands_in_a_meeting_from_the_same_minute(api, monkeypatch):
    started = []
    monkeypatch.setattr(api._rec, "start", lambda job, source: started.append(job) or job.mkdir() or [])
    for _ in range(2):
        assert api.record_start({"source": "mic"})["ok"]
    assert started[0] != started[1]


@needs_ffmpeg
def test_attendees_from_import_survive_a_later_transcribe(tmp_path, monkeypatch):
    from meeting_local import cli
    from meeting_local.srt import Segment

    monkeypatch.setattr(config, "GLOSSARY", tmp_path / "詞彙表.md")
    job = tmp_path / "out" / "2026-12-30-1430"
    importer.import_audio(tone(tmp_path / "a.wav"), job, attendees=["小明", "小華"])
    seen = {}
    monkeypatch.setattr(cli, "_stt_local", lambda *a: ([Segment(0.0, 2.0, "你好")], {"engine": "local"}))
    monkeypatch.setattr(cli, "_diarize_and_write", lambda *a, **k: seen.update(n=cli._effective_speakers(a[4])))
    cli.cmd_transcribe(cli.build_parser().parse_args(["transcribe", str(job), "--engine", "local"]))
    assert json.loads((job / "run.json").read_text(encoding="utf-8"))["attendees"] == ["小明", "小華"]
    assert seen["n"] == 2


@needs_ffmpeg
def test_cli_import_keeps_going_and_never_overwrites(tmp_path):
    from meeting_local import cli

    src = tone(tmp_path / "2026-12-30 14.30.wav")
    bad = tmp_path / "bad.m4a"
    bad.write_bytes(b"not audio" * 500)
    out = tmp_path / "out"
    assert cli.main(["import", str(bad), str(src), str(src), "--out", str(out), "--label", "客戶=甲"]) == 1
    folders = sorted(out.glob("2026-*"))
    assert folders[0].name in (out / "會議索引.md").read_text(encoding="utf-8")
    assert len(folders) == 2 and all((f / "audio.wav").stat().st_size > 1000 for f in folders)
