"""Read and upload bounded playlist artwork through NetEase's image service."""

import base64
import binascii
import json
import re
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 700 * 1024


class CoverError(Exception):
    """An error safe to return without image-service tokens."""


def _image_request(core, request, *, timeout=15):
    pinned_fn = getattr(core, "_pinned_https_handler", None)
    https_handler = pinned_fn() if callable(pinned_fn) else urllib.request.HTTPSHandler(context=core._ssl_context())
    opener = core._build_strict_opener(
        https_handler,
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    )
    return opener.open(request, timeout=timeout)


def read_image(core, encoded, url, *, timeout=15):
    """Accept inline artwork or a URL on the NetEase cover CDN."""
    if encoded is not None:
        if not isinstance(encoded, str) or len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
            raise CoverError("image_base64 must encode a JPEG or PNG of at most 700 KiB.")
        try:
            image = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise CoverError("image_base64 is not valid base64.") from None
    else:
        if (not isinstance(url, str) or len(url) > 2048 or
                not re.fullmatch(r"https://p[0-9]+\.music\.126\.net/[a-zA-Z0-9_./%?=&!~\-]+", url)):
            raise CoverError("image_url must be an HTTPS URL on the NetEase cover CDN (pN.music.126.net).")
        try:
            request = urllib.request.Request(url, headers={"Accept": "image/jpeg, image/png"})
            with _image_request(core, request, timeout=timeout) as response:
                image = response.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise CoverError("Could not download the NetEase cover image.") from None
        except (OSError, ValueError):
            raise CoverError("Could not download the NetEase cover image.") from None
    if len(image) > MAX_BYTES:
        raise CoverError("The cover image must be at most 700 KiB.")
    if image.startswith(b"\xff\xd8\xff"):
        return image, "jpg", "image/jpeg"
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        return image, "png", "image/png"
    raise CoverError("The cover image must be a JPEG or PNG.")


def upload_image(core, image, extension, content_type):
    """Allocate a NOS object and upload it without forwarding NetEase account cookies."""
    allocation = core.netease_weapi("/nos/token/alloc", {
        "bucket": "yyimgs", "ext": extension, "filename": f"playlist-cover.{extension}",
        "local": False, "nos_product": 0, "return_body": '{"code":200,"size":"$(ObjectSize)"}',
        "type": "other",
    })
    if allocation.get("code") != 200:
        raise CoverError("NetEase could not allocate an image upload.")
    object_info = core._object(allocation.get("result"))
    document_id = core._positive_int(object_info.get("docId"))
    key, token = object_info.get("objectKey"), object_info.get("token")
    if (document_id is None or not isinstance(key, str) or not 0 < len(key) <= 600
            or any(not re.fullmatch(r"[a-zA-Z0-9_.~=-]+", part) or part in (".", "..")
                   for part in key.split("/"))
            or not isinstance(token, str) or not 0 < len(token) <= 8192
            or token != token.strip() or any(not 32 <= ord(char) <= 126 for char in token)):
        raise CoverError("NetEase returned an invalid image upload allocation.")
    url = f"https://nosup-hz1.127.net/yyimgs/{key}?offset=0&complete=true&version=1.0"
    request = urllib.request.Request(url, data=image, headers={
        "X-Nos-Token": token, "Content-Type": content_type,
    }, method="POST")
    try:
        with _image_request(core, request) as response:
            result = core._object(json.loads(response.read(8192)))
            code, offset = result.get("code"), result.get("offset")
            confirmed = code == 200
            if "offset" in result:
                confirmed = code in (None, 200) and type(offset) is int and offset == len(image)
            if not confirmed:
                raise CoverError("NetEase did not confirm the image upload.")
    except urllib.error.HTTPError as error:
        error.close()
        raise CoverError("The NetEase image upload failed.") from None
    except (OSError, ValueError):
        raise CoverError("The NetEase image upload could not be verified.") from None
    return document_id
