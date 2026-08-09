"""Developer mode: editing the shop from the page instead of the file.

`store.json` was always meant to be edited by hand, and for one person with a
text editor open that is genuinely the better tool. This exists for the other
half of the time — you are looking at the shelf, the blurb is wrong, and the
gap between noticing and fixing is "find the file, find the row, count the
commas, reload". That gap is where a shop stops getting tended.

**The lock is the owner key, and there is no second way in.** `billing.owner_key()`
returns None unless `STYLE_ENGINE_OWNER_KEY` is set to something at least 16
characters long, and every function here refuses when it is None. That matters
more than usual: this module writes files. A server with no owner key set does
not get a developer mode that is merely inconvenient to reach — it does not have
one at all. The failure that would be unforgivable is the billing one in
reverse, where an unset variable means "open" instead of "off".

Two things are deliberately not offered:

* **No arbitrary filenames.** An upload is renamed to `<product id>.<ext>`, from
  a whitelist of image extensions, after its first bytes are checked against
  what that extension claims. A shop editor that writes a caller-chosen name
  into a web-served folder is a file upload vulnerability with a nice form on
  top — `evil.html` served from your own origin is the whole game.
* **No new keys.** The editor can change the fields the shelf renders and
  nothing else, so a typo in a form cannot invent `"admin": true` or overwrite
  the `_comment` block that documents the file for whoever reads it next.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from pathlib import Path

import billing

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "store.json"
PICTURES = ROOT / "shop"

SHELVES = ("main", "back")
STATUSES = ("live", "soon", "hidden")
KINDS = ("digital", "merch")

# Only the fields the shelf actually renders. Anything else in a submitted body
# is dropped rather than merged, so the file can't grow keys nobody reads.
TEXT_LIMITS = {"name": 80, "blurb": 400, "detail": 600, "code": 12, "currency": 3}
MAX_TAGS, MAX_TAG = 8, 28
MAX_PRICE = 1_000_000          # $10,000, well past anything on this shelf
MAX_IMAGE_BYTES = 5 * 1024 * 1024

ID_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

# An extension is a claim; the first bytes are evidence. Both have to agree.
MAGIC = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),          # plus "WEBP" at offset 8, checked below
}


class EditError(Exception):
    """Something the person editing can fix, phrased for them rather than logged."""


def enabled() -> bool:
    """Whether this server has a developer mode at all."""
    return billing.owner_key() is not None


def authorised(key: str | None) -> bool:
    """The owner key, compared in constant time.

    `compare_digest` rather than `==` because the alternative leaks the key one
    character at a time to anyone patient enough to measure — cheap to do right,
    and this is the only thing standing in front of a file write.
    """
    owner = billing.owner_key()
    if not owner or not key:
        return False
    return secrets.compare_digest(key.strip(), owner)


def load() -> dict:
    try:
        return json.loads(CATALOGUE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EditError(f"The stock list couldn't be read: {exc}") from exc


def save(data: dict) -> None:
    """Write the catalogue, all of it or none of it.

    Through a temp file in the same folder and then `os.replace`, which is
    atomic: a crash or a full disk halfway through leaves the old shop intact
    rather than a truncated JSON file that stops the server from booting. The
    shop being one file is what makes it easy to edit and what makes a partial
    write catastrophic.
    """
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(CATALOGUE.parent), prefix=".store-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, CATALOGUE)
        tmp = None
    except OSError as exc:
        raise EditError(f"The stock list couldn't be written: {exc}") from exc
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _text(body: dict, field: str, *, required: bool = False) -> str | None:
    if field not in body:
        return None
    value = str(body.get(field) or "").strip()
    if required and not value:
        raise EditError(f"{field} can't be empty.")
    limit = TEXT_LIMITS.get(field, 400)
    if len(value) > limit:
        raise EditError(f"{field} is longer than {limit} characters.")
    return value


def clean(body: dict, *, existing: dict | None = None) -> dict:
    """Turn a submitted form into the subset of fields the shelf renders."""
    out = dict(existing or {})
    pid = str(body.get("id") or (existing or {}).get("id") or "").strip().lower()
    if not ID_OK.match(pid):
        raise EditError("An id is lowercase letters, numbers and hyphens — 'nova-hud'.")
    out["id"] = pid

    for field in ("name", "blurb", "detail", "code", "currency"):
        value = _text(body, field, required=(field == "name" and not existing))
        if value is not None:
            out[field] = value.lower() if field == "currency" else value

    if "price" in body:
        try:
            price = int(body["price"])
        except (TypeError, ValueError):
            raise EditError("A price is a whole number of cents — 800 is $8.") from None
        if not 0 <= price <= MAX_PRICE:
            raise EditError(f"A price is between 0 and {MAX_PRICE} cents.")
        out["price"] = price

    for field, allowed in (("status", STATUSES), ("shelf", SHELVES), ("kind", KINDS)):
        if field in body:
            value = str(body[field] or "").strip().lower()
            if value not in allowed:
                raise EditError(f"{field} is one of: {', '.join(allowed)}.")
            out[field] = value

    if "tags" in body:
        raw = body["tags"]
        if isinstance(raw, str):
            raw = [t for t in raw.split(",")]
        if not isinstance(raw, list):
            raise EditError("Tags are a list, or one line with commas between them.")
        tags = [str(t).strip() for t in raw if str(t).strip()]
        if len(tags) > MAX_TAGS:
            raise EditError(f"That's more than {MAX_TAGS} tags.")
        if any(len(t) > MAX_TAG for t in tags):
            raise EditError(f"A tag is at most {MAX_TAG} characters.")
        out["tags"] = tags

    if "image" in body:
        name = str(body.get("image") or "").strip()
        if name and not (PICTURES / name).is_file():
            raise EditError(f"There's no picture called {name} in shop/.")
        if name:
            out["image"] = name
        else:
            out.pop("image", None)     # clearing it removes the frame entirely

    out.setdefault("kind", "digital")
    out.setdefault("status", "soon")
    out.setdefault("shelf", "main")
    out.setdefault("currency", "usd")
    out.setdefault("price", 0)
    return out


def upsert(body: dict) -> dict:
    """Add a product, or change the one whose id matches."""
    data = load()
    products = data.setdefault("products", [])
    pid = str(body.get("id") or "").strip().lower()
    at = next((i for i, p in enumerate(products) if p.get("id") == pid), None)
    product = clean(body, existing=products[at] if at is not None else None)
    if at is None:
        products.append(product)
    else:
        products[at] = product
    save(data)
    return product


def remove(pid: str) -> None:
    data = load()
    products = data.get("products", [])
    kept = [p for p in products if p.get("id") != pid]
    if len(kept) == len(products):
        raise EditError(f"There's nothing on the shelf with the id {pid}.")
    data["products"] = kept
    save(data)
    # Take the picture with it, but only one this module named — a filename
    # typed in by hand might be shared with another row, and shop/ filling up
    # with pictures of things that no longer exist is the smaller problem.
    for orphan in PICTURES.glob(f"{pid}.*"):
        if orphan.suffix.lower() in MAGIC:
            orphan.unlink(missing_ok=True)


def rename_shelf(shelf: str, name: str | None, tagline: str | None) -> dict:
    """The sign over the door. `shop` is the back room, `shop_main` the front."""
    if shelf not in SHELVES:
        raise EditError(f"shelf is one of: {', '.join(SHELVES)}.")
    data = load()
    key = "shop" if shelf == "back" else "shop_main"
    header = dict(data.get(key) or {})
    if name is not None:
        value = name.strip()
        if not value:
            raise EditError("A shop needs a name.")
        if len(value) > TEXT_LIMITS["name"]:
            raise EditError("That name is too long.")
        header["name"] = value
    if tagline is not None:
        if len(tagline.strip()) > 200:
            raise EditError("That tagline is too long.")
        header["tagline"] = tagline.strip()
    data[key] = header
    save(data)
    return header


def save_picture(pid: str, filename: str, blob: bytes) -> str:
    """Store an uploaded picture as `<product id>.<ext>` and return the name.

    The caller's filename is used for one thing only — reading the extension
    off the end of it — and then thrown away.
    """
    if not ID_OK.match((pid or "").strip().lower()):
        raise EditError("Pick which product the picture belongs to first.")
    pid = pid.strip().lower()
    if not blob:
        raise EditError("That file was empty.")
    if len(blob) > MAX_IMAGE_BYTES:
        raise EditError(f"Pictures are capped at {MAX_IMAGE_BYTES // (1024 * 1024)}MB.")

    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in MAGIC:
        raise EditError("Pictures are .png, .jpg, .gif or .webp.")
    if not any(blob.startswith(sig) for sig in MAGIC[ext]):
        raise EditError(f"That file doesn't look like a {ext[1:]} inside.")
    if ext == ".webp" and blob[8:12] != b"WEBP":
        raise EditError("That file doesn't look like a webp inside.")

    PICTURES.mkdir(exist_ok=True)
    # One picture per product, replaced in place. The alternative is a folder
    # that fills up with every draft anyone ever uploaded.
    for old in PICTURES.glob(f"{pid}.*"):
        if old.suffix.lower() in MAGIC:
            old.unlink()
    name = f"{pid}{ext}"
    (PICTURES / name).write_bytes(blob)
    return name
