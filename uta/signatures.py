"""Signature selections use immutable image versions in the private database."""
import hashlib
from io import BytesIO
from pathlib import Path
from flask import g
from PIL import Image, ImageOps

def prepare(stream):
    try:
        with Image.open(stream, formats=['PNG', 'JPEG', 'WEBP']) as src:
            if src.width * src.height > 16000000:
                raise ValueError("Use an image under 16 megapixels.")
            ink = ImageOps.exif_transpose(src).convert("RGBA")
            bg = Image.new("RGBA", ink.size, "white")
            bg.alpha_composite(ink)
            gray = bg.convert("L")
            bounds = gray.point(lambda p: 255 if p < 175 else 0).getbbox()
            if not bounds:
                raise ValueError("Use a dark signature on a white background.")
            alpha = ImageOps.invert(gray.crop(bounds)).point(lambda p: 0 if p < 23 else p)
            alpha.thumbnail((1000, 600))
            # Retain the original ink colour and remove white paper.
            mark = bg.crop(bounds).convert("RGB").resize(alpha.size, Image.Resampling.LANCZOS)
            mark.putalpha(alpha)
            buf = BytesIO()
            mark.save(buf, "PNG")
            return buf.getvalue()
    except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ValueError("Choose a readable PNG, JPEG or WebP file.") from exc

def replace(db, slot, stream):
    png = prepare(stream)
    key = hashlib.sha256(png).hexdigest()
    db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", ("ink:"+key, png))
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("slot:"+str(slot), key))

def seed(db):
    initial = Path(__file__).with_name("assets") / "initial-signature.webp"
    if initial.exists() and not db.execute("SELECT 1 FROM meta WHERE k='slot:1'").fetchone():
        with initial.open("rb") as stream:
            replace(db, 1, stream)

def current(slot):
    row = g.db.execute("SELECT v FROM meta WHERE k=?", ("slot:"+str(slot),)).fetchone()
    return row[0] if row else None

def selection(kind, data, doc_id):
    choice = _signature(kind, data, doc_id)
    if kind == "invoice":
        seal = data.get("sealVersion") or None
        if seal and seal != current("seal"):
            import json
            row = g.db.execute("SELECT data FROM docs WHERE kind='invoice' AND id=?", (doc_id,)).fetchone()
            if not row or json.loads(row[0]).get("sealVersion") != seal:
                raise ValueError("Seal changed. Remove it and select it again.")
        choice["sealVersion"] = seal
    return choice


def _signature(kind, data, doc_id):
    slot = data.get("signatureSlot")
    if not slot:
        return {"signatureSlot": None, "signatureVersion": None}
    if type(slot) is not int or slot not in (1, 2):
        raise ValueError("Invalid signature selection.")
    version = current(slot)
    requested = data.get("signatureVersion")
    if requested and requested != version:
        import json
        old = g.db.execute("SELECT data FROM docs WHERE kind=? AND id=?", (kind, doc_id)).fetchone()
        saved = json.loads(old[0]) if old else {}
        if (saved.get("signatureSlot"), saved.get("signatureVersion")) != (slot, requested):
            raise ValueError("Signature changed. Select it again.")
        version = requested
    if not version:
        raise ValueError("Upload this signature before using it.")
    return {"signatureSlot": slot, "signatureVersion": version}

def ink(version):
    row = g.db.execute("SELECT v FROM meta WHERE k=?", ("ink:"+version,)).fetchone()
    if not row:
        raise ValueError("Saved signature unavailable.")
    return BytesIO(row[0])
