import hashlib
import hmac
import os
import re
import time
from urllib.parse import urlsplit

import jwt
import requests
from fastapi import HTTPException
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse


_REFERENCE = re.compile(
    r"cloudinary:(?:(?P<video>video):(?P<video_id>[a-f0-9]{32})\.mp4"
    r"|image:(?P<image_id>[a-f0-9]{32})\.(?P<image_format>jpg|jpeg|png|webp))"
)
_MEDIA_AUDIENCE = "mindspring-protected-media"


def _cloudinary():
    settings = {name: os.getenv(f"CLOUDINARY_{name.upper()}") for name in (
        "cloud_name", "api_key", "api_secret",
    )}
    if not all(settings.values()):
        raise HTTPException(503, "Media storage is unavailable.")
    try:
        import cloudinary
        from cloudinary import uploader, utils
    except ImportError:
        raise HTTPException(503, "Media storage is unavailable.") from None
    cloudinary.config(**settings, secure=True)
    return settings["cloud_name"], uploader, utils


def is_protected_video(reference):
    match = _REFERENCE.fullmatch(reference or "")
    return bool(match and match["video"])


def upload_media(stream, filename, *, folder, resource_type, protected=False, chunked=False):
    cloud_name, uploader, _ = _cloudinary()
    public_id, file_format = filename.rsplit(".", 1)
    delivery_type = "authenticated" if protected else "upload"
    try:
        upload = uploader.upload_large if chunked else uploader.upload
        result = upload(
            stream,
            filename=filename,
            public_id=public_id,
            asset_folder=f"MindSpring/{folder}",
            resource_type=resource_type,
            type=delivery_type,
            overwrite=False,
            timeout=60,
        )
        returned_format = result["format"]
        if (
            result["public_id"] != public_id
            or result["resource_type"] != resource_type
            or result["type"] != delivery_type
            or returned_format not in ({"jpg", "jpeg"} if file_format in {"jpg", "jpeg"} else {file_format})
        ):
            raise ValueError("Unexpected asset metadata")
        if protected:
            reference = f"cloudinary:{resource_type}:{public_id}.{returned_format}"
            if not _REFERENCE.fullmatch(reference):
                raise ValueError("Unexpected protected reference")
            return reference
        url = result["secure_url"]
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc != "res.cloudinary.com"
            or not parts.path.startswith(f"/{cloud_name}/{resource_type}/upload/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Unexpected delivery URL")
        return url
    except Exception:
        # Provider errors may contain signed requests or account details.
        raise HTTPException(502, "Unable to upload media. Please try again.") from None


def _media_key():
    secret = os.getenv("JWT_SECRET_KEY")
    if not secret:
        raise HTTPException(503, "Protected media is unavailable.")
    return hmac.digest(secret.encode(), _MEDIA_AUDIENCE.encode(), hashlib.sha256)


def protected_media_url(reference, *, child_context=None, admin_preview=False):
    asset = _REFERENCE.fullmatch(reference)
    if not asset or (asset["video"] and not (child_context or admin_preview)):
        raise HTTPException(404, "Media not found.")
    claims = {"ref": reference, "aud": _MEDIA_AUDIENCE, "exp": int(time.time()) + 15 * 60}
    if child_context:
        claims["child_context"] = list(child_context)
    elif admin_preview:
        claims["admin_preview"] = True
    token = jwt.encode(
        claims,
        _media_key(),
        algorithm="HS256",
    )
    return f"/auth/media/{token}"


def profile_image_url(reference):
    if not reference or not reference.startswith("cloudinary:"):
        return reference
    match = _REFERENCE.fullmatch(reference)
    return protected_media_url(reference) if match and match["image_id"] else None


def serve_protected_media(token, method, byte_range, authorize_child=None):
    try:
        claims = jwt.decode(
            token,
            _media_key(),
            algorithms=["HS256"],
            audience=_MEDIA_AUDIENCE,
            options={"require": ["ref", "exp", "aud"]},
        )
        asset = _REFERENCE.fullmatch(claims["ref"])
    except (jwt.InvalidTokenError, TypeError):
        asset = None
    if not asset:
        raise HTTPException(404, "Media not found or access expired.")

    if asset["video"]:
        context = claims.get("child_context")
        if context is not None:
            if (
                authorize_child is None or not isinstance(context, list) or len(context) != 4
                or any(type(value) is not int or value <= 0 for value in context[:3])
                or (context[3] is not None and (type(context[3]) is not int or context[3] <= 0))
                or authorize_child(context) != claims["ref"]
            ):
                raise HTTPException(403, "Playback access changed. Request a new link.")
        elif claims.get("admin_preview") is not True:
            raise HTTPException(404, "Media not found or access expired.")

    _, _, utils = _cloudinary()
    resource_type = "video" if asset["video"] else "image"
    public_id = asset["video_id"] or asset["image_id"]
    file_format = "mp4" if asset["video"] else asset["image_format"]
    headers = {"Accept-Encoding": "identity"}
    if byte_range:
        if not re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", byte_range):
            raise HTTPException(416, "Invalid byte range.")
        headers["Range"] = byte_range

    try:
        upstream_url, _ = utils.cloudinary_url(
            public_id, format=file_format, resource_type=resource_type,
            type="authenticated", secure=True, sign_url=True,
        )
        upstream = requests.request(
            method, upstream_url, headers=headers, stream=True,
            timeout=(5, 30), allow_redirects=False,
        )
    except Exception:
        raise HTTPException(502, "Unable to retrieve media.") from None

    response_headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if upstream.status_code == 416:
        if "Content-Range" in upstream.headers:
            response_headers["Content-Range"] = upstream.headers["Content-Range"]
        upstream.close()
        return Response(status_code=416, headers=response_headers)
    if upstream.status_code not in (200, 206):
        upstream.close()
        raise HTTPException(502, "Unable to retrieve media.")
    for name in ("Content-Length", "Content-Range", "Accept-Ranges"):
        if name in upstream.headers:
            response_headers[name] = upstream.headers[name]
    content_type = (
        "video/mp4" if resource_type == "video"
        else f"image/{'jpeg' if file_format == 'jpg' else file_format}"
    )
    if method == "HEAD":
        upstream.close()
        return Response(status_code=upstream.status_code, headers=response_headers, media_type=content_type)
    return StreamingResponse(
        upstream.iter_content(chunk_size=64 * 1024),
        status_code=upstream.status_code,
        media_type=content_type,
        headers=response_headers,
        background=BackgroundTask(upstream.close),
    )
