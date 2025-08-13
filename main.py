import time
import os
import uuid
import shutil
import threading
import subprocess
import sys
import logging
from typing import Dict
import yt_dlp

from fastapi import FastAPI, Form, Query, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

# ================= Configuration =================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

MAX_ACTIVE_DOWNLOADS = 5
DOWNLOAD_DIR = os.path.abspath("downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

FFMPEG_AVAILABLE = shutil.which("ffmpeg") is not None

progress_lock = threading.Lock()
progress_dict: Dict[str, dict] = {}
download_threads: Dict[str, threading.Thread] = {}

# ================= Helpers =================
def set_progress(file_id: str, data: dict):
    with progress_lock:
        progress_dict[file_id] = data

def get_progress(file_id: str):
    with progress_lock:
        return progress_dict.get(file_id)

def remove_download_thread(file_id: str):
    with progress_lock:
        download_threads.pop(file_id, None)

def count_active_downloads():
    with progress_lock:
        return sum(1 for p in progress_dict.values()
                   if p.get('status') in ['starting', 'downloading', 'extracting', 'processing'])

def update_yt_dlp():
    try:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"]
        )
        logger.info("yt-dlp updated successfully")
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to update yt-dlp: {e}")
        return False

def get_yt_dlp_version():
    try:
        return yt_dlp.version.__version__
    except:
        return "Unknown"

def progress_hook(d):
    file_id = d.get('file_id')
    if not file_id:
        return
    status = d.get('status')
    if status == 'downloading':
        downloaded_bytes = d.get('downloaded_bytes', 0)
        total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
        percent = (downloaded_bytes / total_bytes * 100) if total_bytes else 0
        set_progress(file_id, {
            "status": "downloading",
            "progress_percent": round(percent, 2),
            "downloaded_bytes": downloaded_bytes,
            "total_bytes": total_bytes,
            "speed": d.get('speed', 0),
            "eta": d.get('eta', 0),
        })
    elif status == 'finished':
        set_progress(file_id, {
            "status": "processing",
            "progress_percent": 95,
            "message": "Processing file..."
        })
    elif status == 'error':
        set_progress(file_id, {
            "status": "error",
            "error": d.get('error', 'Unknown error'),
            "progress_percent": 0
        })

def get_quality_format(quality: str, format_type: str) -> str:
    if format_type == "mp3":
        return 'bestaudio/best'
    quality_map = {
        "best": "best",
        "worst": "worst",
        "144p": "worst[height<=144]",
        "240p": "worst[height<=240]",
        "360p": "best[height<=360]",
        "480p": "best[height<=480]",
        "720p": "best[height<=720]",
        "1080p": "best[height<=1080]",
        "1440p": "best[height<=1440]",
        "2160p": "best[height<=2160]"
    }
    base_format = quality_map.get(quality, "best[height<=720]")
    if FFMPEG_AVAILABLE:
        if quality in ["144p", "240p"]:
            return base_format
        else:
            return f"bestvideo[height<={quality[:-1]}]+bestaudio/best[height<={quality[:-1]}]" if quality.endswith('p') else f"bestvideo+bestaudio/{base_format}"
    else:
        return base_format

def get_audio_quality_bitrate(quality: str) -> str:
    return {
        "best": "320",
        "high": "256",
        "medium": "192",
        "low": "128",
        "worst": "96"
    }.get(quality, "192")

def get_updated_ydl_opts(file_id: str, format_type: str, quality: str, output_path: str) -> Dict:
    def hook(d):
        d['file_id'] = file_id
        progress_hook(d)
    base_opts = {
        'outtmpl': output_path,
        'progress_hooks': [hook],
        'retries': 3,
        'fragment_retries': 3,
        'nocheckcertificate': True,
        'socket_timeout': 30,
    }
    if format_type == "mp3":
        base_opts['format'] = get_quality_format(quality, format_type)
        if FFMPEG_AVAILABLE:
            base_opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': get_audio_quality_bitrate(quality),
            }]
    else:
        base_opts['format'] = get_quality_format(quality, format_type)
        if FFMPEG_AVAILABLE and format_type != "mp4":
            base_opts['merge_output_format'] = format_type
    return base_opts

def translate_error(err: str) -> str:
    error_map = {
        "sign in to confirm": "Blocked: Sign-in required.",
        "403": "Access forbidden. Private or region-blocked.",
        "404": "Video not found.",
        "age": "Age-restricted video can't be downloaded.",
        "format": "Requested format not available.",
        "network": "Network error.",
        "timeout": "Network timeout."
    }
    err_lower = err.lower()
    for key, msg in error_map.items():
        if key in err_lower:
            return msg
    return err

# ================= Worker =================
def download_worker(url: str, format_type: str, quality: str, file_id: str):
    try:
        set_progress(file_id, {"status": "starting", "progress_percent": 0})
        safe_file_id = "".join(c for c in file_id if c.isalnum() or c in ('-', '_'))
        output_path = os.path.join(DOWNLOAD_DIR, f"{safe_file_id}.%(ext)s")
        ydl_opts = get_updated_ydl_opts(file_id, format_type, quality, output_path)
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            set_progress(file_id, {"status": "extracting", "message": "Extracting video info..."})
            info = ydl.extract_info(url, download=False)
            if not info:
                raise Exception("Could not extract video information")
            title = info.get('title', 'Unknown')
            set_progress(file_id, {"status": "downloading", "message": f"Downloading: {title}", "title": title})
            ydl.download([url])
            ext = info.get('ext', format_type)
            filename = f"{safe_file_id}.{ext}" if not (format_type == "mp3" and FFMPEG_AVAILABLE) else f"{safe_file_id}.mp3"
            file_path = os.path.join(DOWNLOAD_DIR, filename)
            if not os.path.exists(file_path):
                for f in os.listdir(DOWNLOAD_DIR):
                    if f.startswith(safe_file_id):
                        filename = f
                        file_path = os.path.join(DOWNLOAD_DIR, f)
                        break
                else:
                    raise Exception("Downloaded file not found")
        set_progress(file_id, {
            "status": "completed",
            "progress_percent": 100,
            "file_url": f"/downloads/{filename}",
            "filename": filename,
            "title": title,
            "file_size": os.path.getsize(file_path),
            "message": "Download completed successfully!"
        })
    except Exception as e:
        set_progress(file_id, {"status": "error", "error": translate_error(str(e)), "progress_percent": 0})
    finally:
        remove_download_thread(file_id)

# ================= FastAPI App =================
app = FastAPI(title="YouTube Downloader API", version="2.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/downloads", StaticFiles(directory=DOWNLOAD_DIR), name="downloads")

# ================= Routes =================
@app.get("/")
def home():
    return {
        "message": "YouTube Downloader API running 🚀",
        "yt_dlp_version": get_yt_dlp_version(),
        "ffmpeg_available": FFMPEG_AVAILABLE
    }

@app.post("/update-ytdlp")
def update_ytdlp_endpoint():
    success = update_yt_dlp()
    return {
        "success": success,
        "message": "yt-dlp updated successfully" if success else "Failed to update yt-dlp",
        "current_version": get_yt_dlp_version()
    }

@app.get("/info")
def get_video_info(url: str = Query(..., description="YouTube video URL")):
    if not url.strip():
        raise HTTPException(status_code=400, detail="URL is required")
    try:
        ydl_opts = {"quiet": True, "no_warnings": True}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise HTTPException(status_code=404, detail="Video info not found")
        formats = []
        for f in info.get("formats", []):
            formats.append({
                "quality": f.get("format_note") or "",
                "ext": f.get("ext"),
                "filesize": f.get("filesize"),
                "note": f.get("format"),
            })
        return {
            "title": info.get("title"),
            "uploader": info.get("uploader"),
            "duration": info.get("duration"),
            "view_count": info.get("view_count"),
            "thumbnail": info.get("thumbnail"),
            "available_qualities": formats,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch info: {str(e)}")

@app.post("/download")
def download_video(url: str = Form(...), format: str = Form("mp4"), quality: str = Form("720p")):
    if not url.strip():
        raise HTTPException(status_code=400, detail="URL is required")
    valid_formats = ["mp4", "mp3", "webm", "mkv", "m4a"]
    if format not in valid_formats:
        raise HTTPException(status_code=400, detail=f"Invalid format")
    valid_qualities = ["best", "high", "medium", "low", "worst"] if format in ["mp3", "m4a"] else \
                      ["best", "2160p", "1440p", "1080p", "720p", "480p", "360p", "240p", "144p", "worst"]
    if quality not in valid_qualities:
        raise HTTPException(status_code=400, detail=f"Invalid quality")
    if count_active_downloads() >= MAX_ACTIVE_DOWNLOADS:
        raise HTTPException(status_code=429, detail="Too many active downloads")
    file_id = str(uuid.uuid4())
    set_progress(file_id, {"status": "starting", "progress_percent": 0})
    t = threading.Thread(target=download_worker, args=(url.strip(), format, quality, file_id), daemon=True)
    download_threads[file_id] = t
    t.start()
    return {"message": "Download started", "file_id": file_id, "status": "starting", "progress_percent": 0}

@app.get("/progress/{file_id}")
def get_download_progress(file_id: str):
    progress = get_progress(file_id)
    if not progress:
        raise HTTPException(status_code=404, detail="File ID not found")
    return progress

@app.post("/cancel/{file_id}")
def cancel_download(file_id: str):
    if file_id in download_threads:
        set_progress(file_id, {"status": "cancelled", "message": "Cancelled by user"})
        remove_download_thread(file_id)
        return {"message": f"Download {file_id} cancelled"}
    else:
        raise HTTPException(status_code=404, detail="Active download not found")

@app.post("/cleanup")
def cleanup_downloads(days_old: int = Form(1)):
    now = time.time()
    removed = []
    for f in os.listdir(DOWNLOAD_DIR):
        path = os.path.join(DOWNLOAD_DIR, f)
        if os.path.isfile(path) and (now - os.path.getmtime(path)) / 86400 >= days_old:
            os.remove(path)
            removed.append(f)
    return {"message": f"Removed {len(removed)} files", "files": removed}