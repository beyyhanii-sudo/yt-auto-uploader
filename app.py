import json
import os
import re
import subprocess
import tempfile
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import imageio_ffmpeg

app = Flask(__name__)

GEMINI_MODEL = "gemini-3.5-flash-lite"


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"{name} eksik.")
    return val


def clean_url_or_str(value: str, fallback: str = "") -> str:
    s = str(value or "").strip()
    if "](" in s and s.startswith("["):
        inner = s.split("](", 1)[1]
        s = inner.rsplit(")", 1)[0]
    for ch in ("[", "]", "(", ")", "<", ">", '"', "'", " "):
        s = s.replace(ch, "")
    return s or fallback


def clean_query_str(value: str, fallback: str = "car garage") -> str:
    s = str(value or "").strip()
    if "](" in s and s.startswith("["):
        s = s.split("](", 1)[0].lstrip("[")
    if "http" in s:
        s = s.split("http", 1)[0]
    for ch in ("[", "]", "(", ")", "<", ">", '"', "'", "/", "\\", ":", "?"):
        s = s.replace(ch, " ")
    s = re.sub(r"\s+", " ", s).strip()
    words = [w for w in s.split() if w.isalnum()][:4]
    return " ".join(words) or fallback


def generate_script_and_meta(gemini_key: str) -> dict:
    client = genai.Client(api_key=gemini_key)
    prompt = (
        "YouTube Shorts icin Turkce, dikkat cekici, 30-40 saniyelik bir video senaryosu ve "
        "metadata uret. Konu: oto galeri, sanayi, arac modifiye (ornegin Tofas Sahin / Dogan SLX) "
        "veya oto galeri-sanayi simulatoru dunyasindan akici ve merak uyandirici bir hikaye. "
        "Yalnizca gecerli bir JSON nesnesi dondur (markdown ```json kullanma). "
        "Anahtarlar: 'title' (kisa, vurucu baslik, #Shorts icerebilir), "
        "'description' (aciklama ve etiketler), "
        "'narration' (seslendirilecek akici Turkce metin, yaklasik 75-95 kelime), "
        "'search_query' (Pixabay'de stok video aramak icin 2-3 kelimelik sade Ingilizce arama terimi, "
        "sadece harf ve bosluk olsun)."
    )
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
    )
    raw_text = (response.text or "").strip()
    if raw_text.startswith("```"):
        lines = raw_text.splitlines()
        lines = [ln for ln in lines if not ln.strip().startswith("```")]
        raw_text = "\n".join(lines).strip()

    data = json.loads(raw_text)
    if not all(k in data and str(data[k]).strip() for k in ("title", "description", "narration", "search_query")):
        raise RuntimeError("Gemini yaniti beklenen alanlari icermiyor.")

    data["search_query"] = clean_query_str(data["search_query"], "car garage")
    return data


def search_pixabay_hits(pixabay_key: str, query: str) -> list:
    clean_key = clean_url_or_str(pixabay_key, "")
    clean_q = clean_query_str(query, "car garage")
    resp = requests.get(
        "[https://pixabay.com/api/videos/](https://pixabay.com/api/videos/)",
        params={"key": clean_key, "q": clean_q, "per_page": 10},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json().get("hits") or []


def fetch_pixabay_video(pixabay_key: str, query: str, out_path: str) -> None:
    hits = search_pixabay_hits(pixabay_key, query)
    if not hits:
        hits = search_pixabay_hits(pixabay_key, "car street")
    if not hits:
        raise RuntimeError("Pixabay uzerinde uygun video bulunamadi.")

    download_url = None
    for hit in hits:
        videos = hit.get("videos") or {}
        for quality in ("medium", "large", "small", "tiny"):
            info = videos.get(quality) or {}
            candidate = clean_url_or_str(info.get("url") or "", "")
            if candidate.startswith("http"):
                download_url = candidate
                break
        if download_url:
            break

    if not download_url:
        raise RuntimeError("Pixabay video indirme baglantisi alinamadi.")

    video_resp = requests.get(download_url, stream=True, timeout=60)
    video_resp.raise_for_status()
    with open(out_path, "wb") as f:
        for chunk in video_resp.iter_content(chunk_size=1024 * 256):
            if chunk:
                f.write(chunk)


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
        token_uri="[https://oauth2.googleapis.com/token](https://oauth2.googleapis.com/token)",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["[https://www.googleapis.com/auth/youtube.upload](https://www.googleapis.com/auth/youtube.upload)"],
    )
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "categoryId": "2",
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
    pixabay_key = require_env("PIXABAY_API_KEY")
    require_env("YT_CLIENT_ID")
    require_env("YT_CLIENT_SECRET")
    require_env("YT_REFRESH_TOKEN")

    meta = generate_script_and_meta(gemini_key)

    with tempfile.TemporaryDirectory() as tmpdir:
        bg_path = os.path.join(tmpdir, "bg.mp4")
        voice_path = os.path.join(tmpdir, "voice.mp3")
        final_path = os.path.join(tmpdir, "short.mp4")

        fetch_pixabay_video(pixabay_key, meta["search_query"], bg_path)
        generate_voiceover(meta["narration"], voice_path)
        build_shorts_video(bg_path, voice_path, final_path)
        video_id = upload_to_youtube(final_path, meta["title"], meta["description"])

    return {
        "status": "ok",
        "video_id": video_id,
        "shorts_url": f"[https://youtube.com/shorts/](https://youtube.com/shorts/){video_id}",
        "title": meta["title"],
    }


def scheduled_job() -> None:
    try:
        run_pipeline()
    except Exception as exc:
        print(f"[ZAMANLANMIS GOREV HATASI] {exc}", flush=True)


scheduler = BackgroundScheduler(timezone="Europe/Istanbul")
scheduler.add_job(scheduled_job, "interval", hours=12, id="auto_shorts_job", replace_existing=True)
if not scheduler.running:
    scheduler.start()


@app.route("/")
def index():
    return "OK - Sistem Aktif", 200


@app.route("/upload-now")
@app.route("/upload-now/")
@app.route("/upload")
def upload_now():
    try:
        result = run_pipeline()
        return jsonify(result), 200
    except Exception as exc:
        return jsonify({"status": "error", "detail": str(exc)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
