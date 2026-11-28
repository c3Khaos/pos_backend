"""utils/product_images.py — validate, resize and store product photos.

Storage: Supabase Storage (public bucket). The DB stores only the object PATH
(Product.image_path); public URLs are built here so the host can change later
without a data migration.

Env vars (set on Render, never in the frontend):
    SUPABASE_URL          https://<project>.supabase.co
    SUPABASE_SERVICE_KEY  service_role key (server-only secret)
    SUPABASE_BUCKET       default "product-images" (must be a PUBLIC bucket)
"""
import io
import logging
import os
import uuid


# NOTE: Pillow and requests are imported lazily INSIDE the functions that need
# them. models.py imports this module (for URL helpers), so a missing package
# must only break photo uploads, never app start-up or `flask db migrate`.

log = logging.getLogger(__name__)

MAX_PIXELS = 25_000_000                  # decompression-bomb guard (~25 megapixels)
MAX_UPLOAD_BYTES = 5 * 1024 * 1024       # raw upload cap (the browser sends ~50 KB)
MAIN_SIZE        = 800                   # px, long side
THUMB_SIZE       = 320
ALLOWED_FORMATS  = {"JPEG", "PNG", "WEBP"}
TIMEOUT          = 15                    # seconds, for storage calls


class ImageError(Exception):
    """A problem safe to show to the user."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _cfg():
    url    = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key    = os.environ.get("SUPABASE_SERVICE_KEY", "")
    bucket = os.environ.get("SUPABASE_BUCKET", "product-images")
    if not url or not key:
        log.error("SUPABASE_URL / SUPABASE_SERVICE_KEY not configured")
        raise ImageError("Image storage is not configured.", 503)
    return url, key, bucket


def _auth_headers(key):
    """Storage's REST API REQUIRES an Authorization header (an apikey alone gets
    400 "headers must have required property 'authorization'"), so always send both.
    Legacy service_role keys (JWTs) are known to work this way. If you use a new
    sb_secret_ key and Supabase rejects it, switch to the legacy service_role key."""
    return {"apikey": key, "Authorization": f"Bearer {key}"}


# ── Paths / URLs ────────────────────────────────────────────────────────────
def thumb_path(path):
    """tenant_1/7/abc.webp -> tenant_1/7/abc_t.webp"""
    if not path:
        return None
    return path[:-5] + "_t.webp" if path.endswith(".webp") else path


def new_paths(tenant_id, product_id):
    """Random name per upload: URLs are unguessable and cache-safe (never reused)."""
    main = f"tenant_{int(tenant_id)}/{int(product_id)}/{uuid.uuid4().hex}.webp"
    return main, thumb_path(main)


def public_url(path):
    """Public URL for a stored path, or None. Safe to call without config."""
    if not path:
        return None
    url    = os.environ.get("SUPABASE_URL", "").rstrip("/")
    bucket = os.environ.get("SUPABASE_BUCKET", "product-images")
    if not url:
        return None
    return f"{url}/storage/v1/object/public/{bucket}/{path}"


# ── Validation + resize ─────────────────────────────────────────────────────
def process_image(file_storage):
    """Returns (main_webp_bytes, thumb_webp_bytes). Raises ImageError.

    Never trusts the filename or client MIME type: the bytes must decode as a
    real JPEG/PNG/WEBP. Re-encoding strips EXIF (GPS etc.) and any junk payload.
    """
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        log.error("Pillow is not installed")
        raise ImageError("Image processing is not available on the server.", 503)
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS

    raw = file_storage.stream.read(MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise ImageError("Empty file.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ImageError("Image is too large (max 5 MB).")

    try:
        probe = Image.open(io.BytesIO(raw))
        if probe.format not in ALLOWED_FORMATS:
            raise ImageError("Only JPEG, PNG or WEBP images are allowed.")
        probe.verify()                       # integrity check (invalidates `probe`)

        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)   # apply phone rotation, then drop EXIF
        if img.mode in ("RGBA", "LA", "P"):  # flatten transparency onto white
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            img = bg
        else:
            img = img.convert("RGB")
    except ImageError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        raise ImageError("That file is not a valid image.")

    def encode(max_side):
        copy = img.copy()
        copy.thumbnail((max_side, max_side), Image.LANCZOS)   # never upscales
        buf = io.BytesIO()
        copy.save(buf, "WEBP", quality=80, method=4)
        return buf.getvalue()

    return encode(MAIN_SIZE), encode(THUMB_SIZE)


# ── Storage calls (Supabase REST) ───────────────────────────────────────────
def upload(path, data):
    import requests
    url, key, bucket = _cfg()
    try:
        r = requests.post(
            f"{url}/storage/v1/object/{bucket}/{path}",
            headers={
                **_auth_headers(key),
                "Content-Type": "image/webp",
                "cache-control": "max-age=31536000",   # name is unique -> immutable
            },
            data=data,
            timeout=TIMEOUT,
        )
        r.raise_for_status()
    except requests.RequestException as exc:
        # Log what Supabase actually said (never shown to the user, never includes the key).
        resp = getattr(exc, "response", None)
        log.error(
            "Supabase upload failed for %s: %s | status=%s body=%s | bucket=%s",
            path, exc.__class__.__name__,
            getattr(resp, "status_code", None),
            (resp.text[:300] if resp is not None else None),
            bucket,
        )
        raise ImageError("Could not save the image. Please try again.", 502)


def delete_files(paths):
    """Best-effort: an orphaned file is harmless, a failed request must not break the API."""
    paths = [p for p in paths if p]
    if not paths:
        return
    try:
        import requests
        url, key, bucket = _cfg()
        r = requests.delete(
            f"{url}/storage/v1/object/{bucket}",
            headers=_auth_headers(key),
            json={"prefixes": paths},
            timeout=TIMEOUT,
        )
        r.raise_for_status()
    except Exception:
        log.exception("Supabase delete failed for %s", paths)