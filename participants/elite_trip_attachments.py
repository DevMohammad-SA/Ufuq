"""Bounded private attachments; no filenames, public storage or network access.

Images are re-encoded once on upload. Reviewed data URLs are validated without
re-encoding, so the exact bytes bound to the review token survive confirmation.
PDF validation is a conservative format/action check, not an antivirus scan.
"""
import base64
import binascii
import io
import math
import re
import warnings
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from PIL import Image, ImageOps
from pypdf import PdfReader, apply_configuration
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject

MAX_INPUT_BYTES = 5 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_INPUT_DIMENSION = 10_000
MAX_OUTPUT_DIMENSION = 2000
MAX_PDF_PAGES = 10
MAX_PDF_OBJECTS = 20_000
MAX_PDF_DEPTH = 100
MAX_PDF_DECODED_BYTES = 8 * 1024 * 1024
ATTACHMENT_PREFIXES = {
    "image/jpeg": "data:image/jpeg;base64,",
    "application/pdf": "data:application/pdf;base64,",
}
MAX_ATTACHMENT_DATA_LENGTH = (4 * ((MAX_OUTPUT_BYTES + 2) // 3)
                              + max(map(len, ATTACHMENT_PREFIXES.values())))


@dataclass(frozen=True)
class NormalizedTripAttachment:
    body: bytes
    mime: str

    @property
    def data(self):
        """Alias for callers that refer to the normalized body as data."""
        return self.body


def _read_upload(upload):
    # Browser-provided MIME and filename are deliberately never consulted.
    if isinstance(upload, (bytes, bytearray, memoryview)):
        if len(upload) > MAX_INPUT_BYTES:
            raise ValidationError("حجم الصورة يجب ألا يتجاوز 5 ميبيبايت، وPDF ميبيبايت واحدة.")
        body = bytes(upload)
    else:
        if getattr(upload, "size", 0) > MAX_INPUT_BYTES:
            raise ValidationError("حجم الصورة يجب ألا يتجاوز 5 ميبيبايت، وPDF ميبيبايت واحدة.")
        try:
            upload.seek(0)
            body = upload.read(MAX_INPUT_BYTES + 1)
        except (AttributeError, OSError, ValueError):
            raise ValidationError("تعذر قراءة المرفق؛ أعد رفع ملف صالح.") from None
    if not isinstance(body, bytes) or not body or len(body) > MAX_INPUT_BYTES:
        raise ValidationError("المرفق فارغ أو حجمه يتجاوز الحد المسموح.")
    return body


def _image_pixels(body, *, reviewed=False):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with Image.open(io.BytesIO(body)) as image:
                if image.format not in ("JPEG", "PNG", "WEBP") or getattr(image, "n_frames", 1) != 1:
                    raise ValueError
                width, height = image.size
                if (width < 1 or height < 1 or max(width, height) > MAX_INPUT_DIMENSION
                        or width * height > MAX_IMAGE_PIXELS):
                    raise ValueError
                if reviewed:
                    if (image.format != "JPEG" or max(width, height) > MAX_OUTPUT_DIMENSION
                            or not body.startswith(b"\xff\xd8") or not body.endswith(b"\xff\xd9")
                            or any(key in image.info for key in ("exif", "icc_profile", "comment", "xmp", "photoshop"))):
                        raise ValueError
                image.verify()
            with Image.open(io.BytesIO(body)) as image:
                image.load()
                if reviewed:
                    return None
                oriented = ImageOps.exif_transpose(image)
                rgba = oriented.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, "white")
                flattened.paste(rgba, mask=rgba.getchannel("A"))
                # Copy pixels into a fresh image, not an image carrying source info.
                clean = Image.new("RGB", flattened.size, "white")
                clean.paste(flattened)
        return clean
    except Exception:
        raise ValidationError("أرفق صورة JPEG أو PNG أو WebP سليمة وثابتة بأبعاد مسموحة.") from None


def _normalize_image(body):
    image = _image_pixels(body)
    image.thumbnail((MAX_OUTPUT_DIMENSION, MAX_OUTPUT_DIMENSION), Image.Resampling.LANCZOS)
    for quality in (85, 75, 65, 55, 45, 35):
        stream = io.BytesIO()
        image.save(stream, format="JPEG", quality=quality, optimize=True)
        normalized = stream.getvalue()
        if len(normalized) <= MAX_OUTPUT_BYTES:
            return NormalizedTripAttachment(normalized, "image/jpeg")
    # Preserve the entire frame and aspect ratio; never crop or truncate bytes.
    while max(image.size) > 1:
        image.thumbnail((max(1, int(image.width * 0.8)), max(1, int(image.height * 0.8))),
                        Image.Resampling.LANCZOS)
        stream = io.BytesIO()
        image.save(stream, format="JPEG", quality=35, optimize=True)
        normalized = stream.getvalue()
        if len(normalized) <= MAX_OUTPUT_BYTES:
            return NormalizedTripAttachment(normalized, "image/jpeg")
    raise ValidationError("تعذر تقليل المرفق إلى ميبيبايت واحدة؛ اختر صورة أصغر.")


# Inspect decoded PDF names, not raw substring matches (which miss escaped names).
_PDF_FORBIDDEN_KEYS = {
    "/JS", "/JavaScript", "/Launch", "/AA", "/OpenAction", "/EmbeddedFiles",
    "/AcroForm", "/EF", "/AF", "/XFA", "/RichMediaContent", "/RichMediaSettings",
}
_PDF_FORBIDDEN_TYPES = {"/EmbeddedFile", "/Filespec"}
_PDF_FORBIDDEN_ANNOTATIONS = {"/FileAttachment", "/RichMedia", "/Movie", "/Sound", "/Screen"}
_PDF_ACTION_TYPES = {
    "/JavaScript", "/Launch", "/GoToR", "/GoToE", "/URI", "/SubmitForm",
    "/ImportData", "/Rendition", "/RichMediaExecute", "/Sound", "/Movie",
}


def _validate_pdf(body):
    # Context-local limits apply BEFORE pypdf parses/decompresses object streams;
    # a small compressed file must not allocate its unbounded decoded structure.
    with apply_configuration(
        maximum_declared_stream_length=MAX_PDF_DECODED_BYTES,
        array_based_stream_maximum_output_length=MAX_PDF_DECODED_BYTES,
        array_maximum_element_count=MAX_PDF_OBJECTS,
        dictionary_maximum_element_count=MAX_PDF_OBJECTS,
        zlib_maximum_output_length=MAX_PDF_DECODED_BYTES,
        lzw_maximum_output_length=MAX_PDF_DECODED_BYTES,
        run_length_maximum_output_length=MAX_PDF_DECODED_BYTES,
        brotli_maximum_output_length=MAX_PDF_DECODED_BYTES,
        jbig2_maximum_output_length=MAX_PDF_DECODED_BYTES,
        image_maximum_buffer_size=MAX_PDF_DECODED_BYTES,
        stream_decoding_work_maximum_length=2 * MAX_PDF_DECODED_BYTES,
        stream_parsing_work_maximum_count=2 * MAX_PDF_OBJECTS,
        stream_filters_maximum_length=4,
        page_tree_maximum_entries=MAX_PDF_OBJECTS,
        page_tree_maximum_depth=MAX_PDF_DEPTH,
        page_tree_maximum_page_entries=MAX_PDF_OBJECTS,
    ):
        return _validate_pdf_structure(body)


def _validate_pdf_structure(body):
    if not body or len(body) > MAX_OUTPUT_BYTES:
        raise ValidationError("حجم PDF يجب ألا يتجاوز ميبيبايت واحدة.")
    try:
        if (not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)(?:\r|\n)", body)
                or not body.rstrip(b" \t\r\n\x00").endswith(b"%%EOF")):
            raise ValueError
        reader = PdfReader(io.BytesIO(body), strict=True)
        if reader.is_encrypted or "/Encrypt" in reader.trailer:
            raise ValueError
        # Do not permit pypdf's missing-reference or wrong-offset recovery paths.
        references = []
        for generation, entries in reader.xref.items():
            for number, offset in entries.items():
                if number == 0 or reader.xref_free_entry.get(generation, {}).get(number, False):
                    continue
                if not 0 < offset < len(body):
                    raise ValueError
                header = re.match(rb"(\d+)\s+(\d+)\s+obj\b", body[offset:offset + 80])
                if not header or (int(header[1]), int(header[2])) != (number, generation):
                    raise ValueError
                references.append(IndirectObject(number, generation, reader))
                if len(references) > MAX_PDF_OBJECTS:
                    raise ValueError
        references.extend(IndirectObject(number, 0, reader) for number in reader.xref_objStm)
        if len(references) > MAX_PDF_OBJECTS:
            raise ValueError
        root_reference = reader.trailer.raw_get("/Root")
        if not isinstance(root_reference, IndirectObject):
            raise ValueError
        root = reader.get_object(root_reference)
        if not isinstance(root, DictionaryObject) or root.get("/Type") != "/Catalog":
            raise ValueError
        pages_root = root["/Pages"]
        if not isinstance(pages_root, DictionaryObject) or pages_root.get("/Type") != "/Pages":
            raise ValueError
        declared_count = pages_root["/Count"]
        if not isinstance(declared_count, int) or not 1 <= declared_count <= MAX_PDF_PAGES:
            raise ValueError
        # Iterate every object, including unused objects in the cross-reference
        # table, so inactive-looking embedded/action dictionaries cannot hide.
        stack = [(reader.trailer, 0, False)] + [(ref, 0, False) for ref in references]
        seen_references = set()
        seen_containers = set()
        visited = 0
        while stack:
            obj, depth, in_annotation = stack.pop()
            # Count references and scalar elements too, not only containers.
            visited += 1
            if depth > MAX_PDF_DEPTH or visited > MAX_PDF_OBJECTS:
                raise ValueError
            if isinstance(obj, IndirectObject):
                key = (obj.idnum, obj.generation, in_annotation)
                if key in seen_references:
                    continue
                seen_references.add(key)
                present = (obj.idnum in reader.xref.get(obj.generation, {})
                           and not reader.xref_free_entry.get(obj.generation, {}).get(obj.idnum, False))
                if not present and not (obj.generation == 0 and obj.idnum in reader.xref_objStm):
                    raise ValueError
                resolved = reader.get_object(obj)
                if resolved is None or isinstance(resolved, NullObject):
                    raise ValueError
                stack.append((resolved, depth + 1, in_annotation))
            elif isinstance(obj, (DictionaryObject, ArrayObject)):
                key = (id(obj), in_annotation)
                if key in seen_containers:
                    continue
                seen_containers.add(key)
                # Enforce the pending-work budget BEFORE materializing children.
                if len(obj) + len(stack) > MAX_PDF_OBJECTS - visited:
                    raise ValueError
                if isinstance(obj, DictionaryObject):
                    if (any(name in obj for name in _PDF_FORBIDDEN_KEYS)
                            or obj.get("/Type") in _PDF_FORBIDDEN_TYPES
                            or obj.get("/S") in _PDF_ACTION_TYPES
                            or ((in_annotation or obj.get("/Type") == "/Annot")
                                and ("/A" in obj or obj.get("/Subtype") in _PDF_FORBIDDEN_ANNOTATIONS))):
                        raise ValueError
                    # /P points back to a page. Do not classify that page's
                    # ordinary resource dictionaries as annotation dictionaries.
                    stack.extend((value, depth + 1, name == "/Annots")
                                 for name, value in obj.items())
                else:
                    stack.extend((value, depth + 1, in_annotation) for value in obj)
        pages = reader.pages
        if len(pages) != declared_count or not 1 <= len(pages) <= MAX_PDF_PAGES:
            raise ValueError
        for page in pages:
            if page.get("/Type") != "/Page":
                raise ValueError
            rectangle = page.mediabox
            coordinates = tuple(float(value) for value in rectangle)
            if (len(coordinates) != 4 or not all(math.isfinite(value) for value in coordinates)
                    or coordinates[2] <= coordinates[0] or coordinates[3] <= coordinates[1]):
                raise ValueError
    except Exception:
        raise ValidationError("أرفق PDF سليمًا غير مشفر، حتى 10 صفحات ودون نماذج أو مرفقات أو إجراءات نشطة.") from None
    return NormalizedTripAttachment(body, "application/pdf")


def normalize_attachment(upload):
    """Normalize one bounded upload based only on its actual file contents."""
    body = _read_upload(upload)
    if body.startswith(b"%PDF-"):
        return _validate_pdf(body)
    return _normalize_image(body)


def attachment_data_url(body, mime):
    """Encode already-normalized bytes for the private, transient review form."""
    if mime not in ATTACHMENT_PREFIXES:
        raise ValidationError("نوع المرفق غير مسموح.")
    if not body or len(body) > MAX_OUTPUT_BYTES:
        raise ValidationError("حجم المرفق بعد المعالجة يجب ألا يتجاوز ميبيبايت واحدة.")
    return ATTACHMENT_PREFIXES[mime] + base64.b64encode(bytes(body)).decode("ascii")


def decode_attachment_data(value):
    """Validate final reviewed JPEG/PDF and retain its exact canonical bytes."""
    if not isinstance(value, str) or not value or len(value) > MAX_ATTACHMENT_DATA_LENGTH:
        raise ValidationError("بيانات المرفق غير صالحة أو حجمها يتجاوز الحد المسموح.")
    mime = next((mime for mime, prefix in ATTACHMENT_PREFIXES.items() if value.startswith(prefix)), None)
    if mime is None:
        raise ValidationError("صيغة المرفق المراجع غير مسموحة.")
    encoded = value[len(ATTACHMENT_PREFIXES[mime]):]
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValidationError("بيانات المرفق غير صالحة.") from None
    if not body or len(body) > MAX_OUTPUT_BYTES:
        raise ValidationError("حجم المرفق يجب ألا يتجاوز ميبيبايت واحدة.")
    if base64.b64encode(body).decode("ascii") != encoded:
        raise ValidationError("ترميز المرفق غير قياسي؛ أعد رفعه للمراجعة.")
    if mime == "application/pdf":
        return _validate_pdf(body)
    _image_pixels(body, reviewed=True)
    return NormalizedTripAttachment(body, "image/jpeg")
