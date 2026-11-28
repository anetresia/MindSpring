
import uuid
from pathlib import Path
from typing import Literal

from fastapi import (
    APIRouter,
    UploadFile,
    File,
    Form,
    HTTPException,
    Depends,
    Request,
)
from starlette.concurrency import run_in_threadpool

from app.routers.auth import get_current_admin
from app.services.media_service import upload_media


router = APIRouter(
    prefix="/admin/videos",
    tags=["Admin Video Upload"],
)


# ==========================================
# VIDEO SETTINGS
# ==========================================

MAX_FILE_SIZE = 200 * 1024 * 1024  # 200 MB
CHUNK_SIZE = 1024 * 1024  # 1 MB


# ==========================================
# UPLOAD MP4 VIDEO
# ==========================================

@router.post("/upload", status_code=201)
async def upload_video(
    request: Request,
    file: UploadFile = File(...),
    current_admin=Depends(get_current_admin),
    is_premium: Literal["true", "false", ""] | None = Form(None),
):
    # A missing boolean Form field is parsed as an unchecked checkbox.
    # Only one explicit, validated "false" may make an asset public.
    if len((await request.form()).getlist("is_premium")) > 1:
        raise HTTPException(422, "Provide only one is_premium value.")

    if not file.filename:
        raise HTTPException(
            status_code=400,
            detail="No video file selected",
        )

    extension = Path(file.filename).suffix.lower()

    if extension != ".mp4":
        raise HTTPException(
            status_code=400,
            detail="Only MP4 videos are allowed",
        )

    filename = f"{uuid.uuid4().hex}.mp4"
    total_size = 0

    try:
        while chunk := await file.read(CHUNK_SIZE):
            if not total_size and (len(chunk) < 8 or chunk[4:8] != b"ftyp"):
                raise HTTPException(status_code=400, detail="Invalid MP4 video file")
            total_size += len(chunk)
            if total_size > MAX_FILE_SIZE:
                raise HTTPException(status_code=413, detail="Video size must be below 200 MB")

        if total_size == 0:
            raise HTTPException(
                status_code=400,
                detail="Uploaded video is empty",
            )

        await file.seek(0)
        video_url = await run_in_threadpool(
            upload_media, file.file, filename, folder="videos",
            resource_type="video", protected=is_premium != "false", chunked=total_size > 100_000_000,
        )
    finally:
        await file.close()

    return {
        "message": "Video uploaded successfully",
        "filename": filename,
        "video_url": video_url,
    }
