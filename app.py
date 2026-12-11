import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import imageio_ffmpeg

app = Flask(__name__)

PRIMARY_GEMINI_MODEL = "gemini-3.5-flash-lite"
FALLBACK_GEMINI_MODEL = "gemini-2.5-flash"

_state_lock = threading.Lock()
_pipeline_state = {
    "running": False,
    "last_status": "idle",
    "last_message": "Henuz calistirilmadi.",
    "last_video_id": None,
    "last_shorts_url": None,
    "last_title": None,
    "updated_at": None,
}


def _set_state(**kwargs) -> None:
    kwargs["updated_at"] = int(time.time())
    with _state_lock:
        _pipeline_state.update(kwargs)


def _get_state() -> dict:
    with _state_lock:
        return dict(_pipeline_state)


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Ortam degiskeni eksik: {name}")
    return val


def clean_query(value: str, fallback: str = "abstract neon motion") -> str:
    s = str(value or "").strip()
    if "http" in s:
        s = s.split("http", 1)[0]
    for ch in ("[", "]", "(", ")", "<", ">", '"', "'", "/", "\\", ":", "?"):
        s = s.replace(ch, " ")
    words = [w for w in re.sub(r"\s+", " ", s).strip().split() if w.isalnum()][:4]
    return " ".join(words) or fallback


def generate_script_and_meta(gemini_key: str) -> dict:
    topic_hint = os.environ.get("SHORTS_TOPIC", "").strip()
    topic_instruction = (
        f"Kanal konusu: {topic_hint}. "
        if topic_hint
        else "Konu: az bilinen gercekler, gizemli olaylar, psikoloji, bilim veya sasirtici hikayeler. "
    )

    client = genai.Client(api_key=gemini_key)
    prompt = (
        "YouTube Shorts icin Turkce, ilk 3 saniyede dikkat ceken, 30-40 saniyelik bir video "
        "senaryosu ve metadata uret. "
        f"{topic_instruction}"
        "Dogal, akici ve merak uyandirici bir dil kullan. "
        "Yalnizca gecerli bir JSON nesnesi dondur (markdown bloklari kullanma). "
        "Anahtarlar: 'title' (kisa, vurucu baslik, #Shorts icerebilir), "
        "'description' (aciklama ve 3-5 ilgili etiket), "
        "'narration' (seslendirilecek akici Turkce metin, yaklasik 75-95 kelime), "
        "'search_query' (stok video aramak icin 2-3 kelimelik sade Ingilizce terim, "
        "sadece harf ve bosluk)."
    )

    models_to_try = [
        (PRIMARY_GEMINI_MODEL, 3),
        (FALLBACK_GEMINI_MODEL, 2),
    ]

    response = None
    last_err = None
    for model_name, attempts in models_to_try:
        for attempt in range(1, attempts + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                err_str = str(exc)
                is_transient = ("503" in err_str) or ("UNAVAILABLE" in err_str) or ("429" in err_str) or ("RESOURCE_EXHAUSTED" in err_str)
                if not is_transient or attempt == attempts:
                    break
                time.sleep(3 * attempt)
        if response is not None:
            break

    if response is None:
        raise RuntimeError(f"Gemini modeli su an yanit vermiyor: {last_err}")

    raw_text = (response.text or "").strip()
    if raw_text.startswith("```"):
        lines = raw_text.splitlines()
        lines = [ln for ln in lines if not ln.strip().startswith("```")]
        raw_text = "\n".join(lines).strip()

    data = json.loads(raw_text)
    required_keys = ("title", "description", "narration", "search_query")
    if not all(k in data and str(data[k]).strip() for k in required_keys):
        raise RuntimeError("Gemini yaniti eksik alan iceriyor.")

    data["title"] = str(data["title"]).strip()[:100]
    data["description"] = str(data["description"]).strip()[:4900]
    data["narration"] = str(data["narration"]).strip()
    data["search_query"] = clean_query(data["search_query"], "abstract neon motion")
    return data


def _fetch_json(url: str, params: dict) -> dict:
    query_str = urllib.parse.urlencode(params)
    full_url = f"{url}?{query_str}"
    req = urllib.request.Request(full_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_file(url: str, out_path: str) -> None:
    clean = str(url or "").strip()
    if not clean.startswith(("https://", "http://")):
        raise RuntimeError("Gecersiz indirme baglantisi.")
    req = urllib.request.Request(clean, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(out_path, "wb") as f:
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            f.write(chunk)


def generate_fallback_bg_video(out_path: str, duration_sec: int = 35) -> None:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    expr = (
        "r=110+90*sin(2*PI*t/7+X/280):"
        "g=95+85*sin(2*PI*t/10+Y/280+1.2):"
        "b=150+90*sin(2*PI*t/5+(X+Y)/360+2.4)"
    )
    cmd = [
        ffmpeg_exe,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"geq={expr}:s=540x960:d={duration_sec}",
        "-r",
        "30",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "26",
        "-pix_fmt",
        "yuv420p",
        out_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def prepare_background_video(query: str, out_path: str) -> str:
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if pixabay_key:
        try:
            endpoint = "https://" + "pixabay.com/api/videos/"
            for q in (clean_query(query, "abstract neon motion"), "night city lights"):
                data = _fetch_json(endpoint, {"key": pixabay_key, "q": q, "per_page": 8})
                for hit in data.get("hits") or []:
                    videos = hit.get("videos") or {}
                    for quality in ("medium", "small", "large", "tiny"):
                        info = videos.get(quality) or {}
                        u = str(info.get("url") or "").strip()
                        if u.startswith(("https://", "http://")):
                            _download_file(u, out_path)
                            if os.path.exists(out_path) and os.path.getsize(out_path) > 10000:
                                return "pixabay"
        except Exception:
            pass

    generate_fallback_bg_video(out_path, duration_sec=35)
    return "ffmpeg_fallback"


def generate_voiceover(text: str, mp3_path: str) -> None:
    cmd = [
        "edge-tts",
        "--voice",
        "tr-TR-EmelNeural",
        "--text",
        text,
        "--write-media",
        mp3_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def build_shorts_video(bg_video_path: str, audio_path: str, out_mp4_path: str) -> None:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    vf_filter = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,fps=30,format=yuv420p"
    )
    cmd = [
        ffmpeg_exe,
        "-y",
        "-stream_loop",
        "-1",
        "-i",
        bg_video_path,
        "-i",
        audio_path,
        "-vf",
        vf_filter,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        "-movflags",
        "+faststart",
        out_mp4_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def upload_to_youtube(video_path: str, title: str, description: str) -> str:
    client_id = require_env("YT_CLIENT_ID")
    client_secret = require_env("YT_CLIENT_SECRET")
    refresh_token = require_env("YT_REFRESH_TOKEN")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()
    return response["id"]


def run_pipeline() -> dict:
    gemini_key = require_env("GEMINI_API_KEY")
    require_env("YT_CLIENT_ID")
    require_env("YT_CLIENT_SECRET")
    require_env("YT_REFRESH_TOKEN")

    meta = generate_script_and_meta(gemini_key)

    with tempfile.TemporaryDirectory() as tmpdir:
        bg_path = os.path.join(tmpdir, "bg.mp4")
        voice_path = os.path.join(tmpdir, "voice.mp3")
        final_path = os.path.join(tmpdir, "short.mp4")

        bg_source = prepare_background_video(meta["search_query"], bg_path)
        generate_voiceover(meta["narration"], voice_path)
        build_shorts_video(bg_path, voice_path, final_path)
        video_id = upload_to_youtube(final_path, meta["title"], meta["description"])

    shorts_link = "https://www.youtube.com/shorts/" + str(video_id)
    return {
        "status": "ok",
        "bg_source": bg_source,
        "video_id": video_id,
        "shorts_url": shorts_link,
        "title": meta["title"],
    }


def _execute_guarded_pipeline(trigger: str) -> None:
    with _state_lock:
        if _pipeline_state["running"]:
            return
        _pipeline_state["running"] = True
        _pipeline_state["last_status"] = "running"
        _pipeline_state["last_message"] = f"Calisiyor ({trigger})..."
        _pipeline_state["updated_at"] = int(time.time())

    try:
        res = run_pipeline()
        _set_state(
            running=False,
            last_status="ok",
            last_message="Video olusturuldu ve YouTube'a yuklendi.",
            last_video_id=res["video_id"],
            last_shorts_url=res["shorts_url"],
            last_title=res["title"],
        )
    except Exception as exc:
        err_msg = str(exc)
        print(f"[PIPELINE HATASI - {trigger}] {err_msg}", flush=True)
        _set_state(
            running=False,
            last_status="error",
            last_message=err_msg,
        )


def scheduled_job() -> None:
    _execute_guarded_pipeline("scheduler")


scheduler = BackgroundScheduler(timezone="Europe/Istanbul")
scheduler.add_job(scheduled_job, "interval", hours=12, id="auto_shorts_job", replace_existing=True)
if not scheduler.running:
    scheduler.start()


@app.route("/")
def index():
    return "OK - Sistem Aktif", 200


@app.route("/status")
def status():
    return jsonify(_get_state()), 200


@app.route("/upload-now")
@app.route("/upload-now/")
@app.route("/upload")
def upload_now():
    state = _get_state()
    if state["running"]:
        return jsonify({"status": "running", "message": "Islem zaten suruyor.", "state": state}), 202

    worker = threading.Thread(target=_execute_guarded_pipeline, args=("manual",), daemon=True)
    worker.start()
    return jsonify({
        "status": "started",
        "message": "Video uretim ve yukleme arka planda baslatildi. Durumu /status adresinden kontrol et.",
        "status_url": "/status",
    }), 202


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
