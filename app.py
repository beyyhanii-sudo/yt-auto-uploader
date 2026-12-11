import os
import re
import asyncio
import subprocess
import requests
from flask import Flask, jsonify
from apscheduler.schedulers.background import BackgroundScheduler
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import imageio_ffmpeg
import edge_tts

app = Flask(__name__)
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def get_youtube_service():
    refresh_token = os.environ.get("YT_REFRESH_TOKEN")
    client_id = os.environ.get("YT_CLIENT_ID")
    client_secret = os.environ.get("YT_CLIENT_SECRET")

    if not all([refresh_token, client_id, client_secret]):
        raise RuntimeError("Eksik YouTube ortam değişkeni: YT_CLIENT_ID, YT_CLIENT_SECRET veya YT_REFRESH_TOKEN ayarlanmamış.")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
    )
    return build("youtube", "v3", credentials=creds)


def generate_script_and_meta():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY eksik.")

    client = genai.Client(api_key=api_key)
    prompt = (
        "YouTube Shorts için 35 saniyelik (yaklaşık 75-90 kelime) Türkçe, sürükleyici bir video metni yaz. "
        "Ayrıca bir başlık ve Pixabay'de stok video aramak için 1-2 kelimelik İngilizce arama kelimesi ver.\n"
        "Tam şu formatta yanıtla:\n"
        "BASLIK: <başlık>\n"
        "ARAMA: <ingilizce kelime>\n"
        "METIN: <seslendirilecek metin>"
    )
    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    text = resp.text or ""

    title_match = re.search(r"BASLIK:\s*(.+)", text)
    query_match = re.search(r"ARAMA:\s*(.+)", text)
    script_match = re.search(r"METIN:\s*(.+)", text, re.DOTALL)

    title = (title_match.group(1).strip() if title_match else "İlginç Bilgi #shorts")[:95]
    query = (query_match.group(1).strip() if query_match else "technology")
    script = (script_match.group(1).strip() if script_match else text.strip())

    return title, query, script


def download_pixabay_video(query, out_path="/tmp/bg.mp4"):
    key = os.environ.get("PIXABAY_API_KEY")
    if not key:
        raise RuntimeError("PIXABAY_API_KEY eksik.")

    url = "https://pixabay.com/api/videos/"
    params = {"key": key, "q": query, "per_page": 5, "safesearch": "true"}
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    hits = r.json().get("hits", [])
    if not hits:
        r = requests.get(url, params={"key": key, "q": "abstract", "per_page": 5}, timeout=20)
        r.raise_for_status()
        hits = r.json().get("hits", [])

    if not hits:
        raise RuntimeError("Pixabay'den video bulunamadı.")

    videos = hits[0].get("videos", {})
    chosen = videos.get("medium") or videos.get("large") or videos.get("small") or next(iter(videos.values()))
    video_url = chosen["url"]

    vr = requests.get(video_url, stream=True, timeout=60)
    vr.raise_for_status()
    with open(out_path, "wb") as f:
        for chunk in vr.iter_content(chunk_size=8192):
            if chunk:
                f.write(chunk)
    return out_path


async def _tts_save(text, audio_path):
    communicate = edge_tts.Communicate(text, voice="tr-TR-EmelNeural")
    await communicate.save(audio_path)


def generate_voice(text, audio_path="/tmp/voice.mp3"):
    asyncio.run(_tts_save(text, audio_path))
    return audio_path


def build_final_video(bg_path, audio_path, out_path="/tmp/final.mp4"):
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-stream_loop", "-1",
        "-i", bg_path,
        "-i", audio_path,
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "28",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        out_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return out_path


def upload_to_youtube(file_path, title, description, tags, privacy="public"):
    youtube = get_youtube_service()
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(file_path, chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"Yükleme ilerlemesi: %{int(status.progress() * 100)}")

    print(f"Başarıyla yüklendi! Video ID: {response['id']}")
    return response["id"]


def run_pipeline():
    print("Pipeline başladı...")
    title, query, script = generate_script_and_meta()
    print(f"Başlık: {title} | Sorgu: {query}")

    bg_path = download_pixabay_video(query)
    audio_path = generate_voice(script)
    final_path = build_final_video(bg_path, audio_path)

    video_id = upload_to_youtube(
        file_path=final_path,
        title=title,
        description=f"{script}\n\n#shorts #keşfet",
        tags=["shorts", "keşfet", "otomatik"],
        privacy="public",
    )
    return video_id


scheduler = BackgroundScheduler(timezone="Europe/Istanbul")
scheduler.add_job(run_pipeline, "cron", hour=19, minute=0)
scheduler.start()


@app.route("/")
def index():
    return "OK - Sistem Aktif", 200


@app.route("/upload-now")
def upload_now():
    try:
        vid = run_pipeline()
        return jsonify({"status": "ok", "video_id": vid}), 200
    except Exception as e:
        print(f"HATA: {e}")
        return jsonify({"status": "error", "detail": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
