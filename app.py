import json
import os
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify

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


def _http_request(
    step: str,
    url: str,
    method: str = "GET",
    headers: dict | None = None,
    body_bytes: bytes | None = None,
    timeout: int = 30,
) -> tuple[int, dict, str]:
    req_headers = {"User-Agent": "Mozilla/5.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body_bytes, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip().startswith("{") else {}
            return resp.status, parsed, raw
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"[{step}] HTTP {exc.code}: {err_body}") from exc


def _call_gemini_rest(api_key: str, model: str, prompt: str) -> str:
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        f"?key={urllib.parse.quote(api_key)}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7},
    }
    _, data, _ = _http_request(
        "gemini",
        endpoint,
        method="POST",
        headers={"Content-Type": "application/json"},
        body_bytes=json.dumps(payload).encode("utf-8"),
        timeout=30,
    )
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError("[gemini] Aday yanit dondurmedi.")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "".join(str(p.get("text") or "") for p in parts).strip()
    if not text:
        raise RuntimeError("[gemini] Bos metin dondurdu.")
    return text


def generate_script_and_meta(gemini_key: str) -> dict:
    topic_hint = os.environ.get("SHORTS_TOPIC", "").strip()
    topic_instruction = (
        f"Kanal konusu: {topic_hint}. "
        if topic_hint
        else "Konu: az bilinen gercekler, gizemli olaylar, psikoloji, bilim veya sasirtici hikayeler. "
    )

    prompt = (
        "YouTube Shorts icin Turkce, ilk 3 saniyede dikkat ceken, 25-35 saniyelik bir video "
        "senaryosu ve metadata uret. "
        f"{topic_instruction}"
        "Dogal, akici ve merak uyandirici bir dil kullan. "
        "Yalnizca gecerli bir JSON nesnesi dondur (markdown bloklari kullanma). "
        "Anahtarlar: 'title' (kisa, vurucu baslik, #Shorts icerebilir), "
        "'description' (aciklama ve 3-5 ilgili etiket), "
        "'narration' (seslendirilecek akici Turkce metin, yaklasik 60-75 kelime)."
    )

    raw_text = None
    last_err = None
    for model_name, attempts in ((PRIMARY_GEMINI_MODEL, 3), (FALLBACK_GEMINI_MODEL, 2)):
        for attempt in range(1, attempts + 1):
            try:
                raw_text = _call_gemini_rest(gemini_key, model_name, prompt)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                err_str = str(exc)
                transient = any(
                    tok in err_str
                    for tok in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "502", "500")
                )
                if not transient or attempt == attempts:
                    break
                time.sleep(2 * attempt)
        if raw_text is not None:
            break

    if raw_text is None:
        raise RuntimeError(f"[gemini] {last_err}")

    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = [ln for ln in cleaned.splitlines() if not ln.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()

    data = json.loads(cleaned)
    for k in ("title", "description", "narration"):
        if k not in data or not str(data[k]).strip():
            raise RuntimeError("[gemini] Eksik alan.")

    data["title"] = str(data["title"]).strip()[:100]
    data["description"] = str(data["description"]).strip()[:4900]
    data["narration"] = str(data["narration"]).strip()
    return data


def generate_voiceover(text: str, mp3_path: str) -> None:
    try:
        cmd = [
            "edge-tts",
            "--voice",
            "tr-TR-EmelNeural",
            "--text",
            text,
            "--write-media",
            mp3_path,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
    except Exception as exc:
        raise RuntimeError(f"[edge-tts] {exc}") from exc


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + box_type + payload


def _full_box(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    vf = struct.pack(">I", (version << 24) | flags)
    return _box(box_type, vf + payload)


def prepare_video_for_upload(mp3_path: str, out_mp4_path: str) -> None:
    bg_url = os.environ.get("BG_VIDEO_URL", "").strip()
    if bg_url.startswith(("https://", "http://")):
        req = urllib.request.Request(bg_url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp, open(out_mp4_path, "wb") as f:
                while True:
                    chunk = resp.read(131072)
                    if not chunk:
                        break
                    f.write(chunk)
            if os.path.exists(out_mp4_path) and os.path.getsize(out_mp4_path) > 5000:
                return
        except Exception:
            pass

    with open(mp3_path, "rb") as af:
        audio_bytes = af.read()

    ftyp_payload = b"isom" + struct.pack(">I", 0x200) + b"isomiso2mp41"
    ftyp = _box(b"ftyp", ftyp_payload)

    mvhd = _full_box(
        b"mvhd",
        0,
        0,
        struct.pack(">IIII", 0, 0, 1000, 30000)
        + struct.pack(">HH10s", 0x0100, 0, b"\x00" * 10)
        + struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        + struct.pack(">6I", 0, 0, 0, 0, 0, 0)
        + struct.pack(">I", 2),
    )

    tkhd = _full_box(
        b"tkhd",
        0,
        0x000007,
        struct.pack(">IIII", 0, 0, 1, 0)
        + struct.pack(">IHH", 30000, 0, 0)
        + struct.pack(">HH", 0x0100, 0)
        + struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        + struct.pack(">II", 540 << 16, 960 << 16),
    )

    mdhd = _full_box(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 1000, 30000, 0x55C4, 0))
    hdlr = _full_box(b"hdlr", 0, 0, struct.pack(">I", 0) + b"vide" + (b"\x00" * 12) + b"VideoHandler\x00")

    vmhd = _full_box(b"vmhd", 0, 1, struct.pack(">HHHH", 0, 0, 0, 0))
    dref = _full_box(b"dref", 0, 0, struct.pack(">I", 1) + _full_box(b"url ", 0, 1, b""))
    dinf = _box(b"dinf", dref)

    stsd_entry = (
        b"\x00" * 6
        + struct.pack(">H", 1)
        + struct.pack(">HHIIIHH", 0, 0, 0, 0, 0, 540, 960)
        + struct.pack(">II", 0x00480000, 0x00480000)
        + struct.pack(">IHH", 0, 1, 0xFFFF)
        + struct.pack(">B", 12)
        + b"BlankStream\x00"
        + struct.pack(">H", 24)
        + struct.pack(">h", -1)
    )
    stsd = _full_box(b"stsd", 0, 0, struct.pack(">I", 1) + _box(b"mp4v", stsd_entry))
    stts = _full_box(b"stts", 0, 0, struct.pack(">III", 1, 1, 30000))
    stsc = _full_box(b"stsc", 0, 0, struct.pack(">I", 0))
    stsz = _full_box(b"stsz", 0, 0, struct.pack(">III", 0, 1, len(audio_bytes) or 1))
    stco = _full_box(b"stco", 0, 0, struct.pack(">II", 1, len(ftyp) + 8))

    stbl = _box(b"stbl", stsd + stts + stsc + stsz + stco)
    minf = _box(b"minf", vmhd + dinf + stbl)
    mdia = _box(b"mdia", mdhd + hdlr + minf)
    trak = _box(b"trak", tkhd + mdia)
    moov = _box(b"moov", mvhd + trak)

    payload = audio_bytes if audio_bytes else b"\x00"
    mdat = _box(b"mdat", payload)

    with open(out_mp4_path, "wb") as f:
        f.write(ftyp + mdat + moov)


def _get_youtube_access_token() -> str:
    client_id = require_env("YT_CLIENT_ID")
    client_secret = require_env("YT_CLIENT_SECRET")
    refresh_token = require_env("YT_REFRESH_TOKEN")

    form_data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")

    _, token_resp, _ = _http_request(
        "yt_token",
        "https://oauth2.googleapis.com/token",
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body_bytes=form_data,
        timeout=25,
    )
    access_token = str(token_resp.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError("[yt_token] access_token bos geldi.")
    return access_token


def upload_to_youtube_rest(video_path: str, title: str, description: str) -> str:
    access_token = _get_youtube_access_token()
    file_size = os.path.getsize(video_path)

    metadata = {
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
    meta_bytes = json.dumps(metadata).encode("utf-8")

    init_req = urllib.request.Request(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        data=meta_bytes,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "Content-Length": str(len(meta_bytes)),
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(file_size),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(init_req, timeout=25) as init_resp:
            upload_url = init_resp.headers.get("Location", "").strip()
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"[yt_init] HTTP {exc.code}: {err_body}") from exc

    if not upload_url:
        raise RuntimeError("[yt_init] Location basligi donmedi.")

    with open(video_path, "rb") as vf:
        video_bytes = vf.read()

    _, res_json, _ = _http_request(
        "yt_upload",
        upload_url,
        method="PUT",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "video/mp4",
            "Content-Length": str(len(video_bytes)),
        },
        body_bytes=video_bytes,
        timeout=90,
    )

    video_id = str(res_json.get("id") or "").strip()
    if not video_id:
        raise RuntimeError("[yt_upload] Video ID donmedi.")
    return video_id


def run_pipeline() -> dict:
    gemini_key = require_env("GEMINI_API_KEY")
    require_env("YT_CLIENT_ID")
    require_env("YT_CLIENT_SECRET")
    require_env("YT_REFRESH_TOKEN")

    meta = generate_script_and_meta(gemini_key)

    with tempfile.TemporaryDirectory() as tmpdir:
        voice_path = os.path.join(tmpdir, "voice.mp3")
        final_path = os.path.join(tmpdir, "short.mp4")

        generate_voiceover(meta["narration"], voice_path)
        prepare_video_for_upload(voice_path, final_path)
        video_id = upload_to_youtube_rest(final_path, meta["title"], meta["description"])

    shorts_link = "https://www.youtube.com/shorts/" + video_id
    return {
        "status": "ok",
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
