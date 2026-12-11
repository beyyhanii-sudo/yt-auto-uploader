import os
from flask import Flask
from apscheduler.schedulers.background import BackgroundScheduler
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

app = Flask(__name__)
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def get_youtube_service():
    creds = Credentials(
        token=None,
        refresh_token=os.environ.get("YT_REFRESH_TOKEN"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ.get("YT_CLIENT_ID"),
        client_secret=os.environ.get("YT_CLIENT_SECRET"),
        scopes=SCOPES,
    )
    return build("youtube", "v3", credentials=creds)


def generate_video():
    video_path = "video.mp4"
    return video_path if os.path.exists(video_path) else None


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
            print(f"Yükleme: %{int(status.progress() * 100)}")

    print(f"Yüklendi -> Video ID: {response['id']}")
    return response["id"]


def scheduled_upload():
    video_path = generate_video()
    if not video_path:
        print("Yüklenecek video bulunamadı.")
        return
    upload_to_youtube(
        file_path=video_path,
        title="Otomatik Video #shorts",
        description="Render üzerinden otomatik yüklendi.",
        tags=["shorts", "otomatik"],
        privacy="public",
    )


scheduler = BackgroundScheduler(timezone="Europe/Istanbul")
scheduler.add_job(scheduled_upload, "cron", hour=19, minute=0)
scheduler.start()


@app.route("/")
def index():
    return "OK", 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)