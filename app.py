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


def sanitize_text(text: str, fallback: str = "") -> str:
    s = str(text or "")
    s = re.sub(r"\[([^\]]+)\]\([^\)]*\)", r"\1", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"[\[\]\(\)<>\"']", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or fallback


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

    q = sanitize_text(data["search_query"], "car garage")
    q = re.sub(r"[^A-Za-z0-9 ]+", " ", q)
    q = " ".join(q.split()[:4]) or "car garage"
    data["search_query"] = q
    return data


def search_pixabay_hits(pixabay_key: str, query: str) -> list:
    clean_key = sanitize_text(pixabay_key, "")
    clean_q = sanitize_text(query, "car garage")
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
            raw_url = str(info.get("url") or "").strip()
            if raw_url.startswith("http"):
                download_url = raw_url
                break
        if download_url:
            break

    if not download_url:
        raise RuntimeError("Pixabay video indirme baglantisi alinamadi.")

    video_resp = requests.get(download_url, stream=
