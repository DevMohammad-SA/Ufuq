"""Native private support forms. File decoding is invoked only AFTER authorization."""
import hashlib
import io
import re
import uuid
import warnings
from dataclasses import dataclass

from django import forms
from django.core.exceptions import ValidationError
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import SupportTicket

MAX_INPUT_BYTES = 5 * 1024 * 1024
MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_AXIS = 10_000
IMAGE_HELP = "اختياري: صورة JPEG أو PNG أو WebP غير متحركة، حتى 5 ميجابايت و20 مليون بكسل. تُصغّر إلى 1600 بكسل وتُنزع بياناتها الوصفية؛ الحد بعد المعالجة 2 ميجابايت."


@dataclass(frozen=True)
class NormalizedSupportImage:
    data: bytes
    width: int
    height: int
    source_sha256: str


def normalize_support_image(upload):
    if upload.size > MAX_INPUT_BYTES:
        raise ValidationError("حجم الصورة يتجاوز 5 ميجابايت.")
    upload.seek(0)
    original = upload.read(MAX_INPUT_BYTES + 1)
    upload.seek(0)
    if not original or len(original) > MAX_INPUT_BYTES:
        raise ValidationError("حجم الصورة غير صالح؛ الحد الأقصى 5 ميجابايت.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(original)) as probe:
                if probe.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValidationError("تُقبل الصور الفعلية بصيغ JPEG أو PNG أو WebP فقط.")
                width, height = probe.size
                if width < 1 or height < 1 or max(width, height) > MAX_AXIS or width * height > MAX_PIXELS:
                    raise ValidationError("أبعاد الصورة كبيرة جدًا؛ الحد 20 مليون بكسل و10000 بكسل لكل ضلع.")
                if getattr(probe, "is_animated", False) or getattr(probe, "n_frames", 1) != 1:
                    raise ValidationError("الصور المتحركة أو متعددة الإطارات غير مسموحة.")
                probe.verify()
            # verify() invalidates the decoder: always reopen and fully load.
            with Image.open(io.BytesIO(original)) as source:
                source.load()
                oriented = ImageOps.exif_transpose(source)
                rgba = oriented.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, "white")
                flattened.paste(rgba, mask=rgba.getchannel("A"))
                flattened.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                # Fresh pixels, not source.info: no EXIF, ICC, text or filename.
                clean = Image.new("RGB", flattened.size)
                clean.paste(flattened)
                stream = io.BytesIO()
                clean.save(stream, format="PNG", optimize=True)
                output = stream.getvalue()
                width, height = clean.size
    except ValidationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
            Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise ValidationError("الصورة تالفة أو غير آمنة. اختر صورة JPEG أو PNG أو WebP سليمة وغير متحركة.") from None
    if len(output) > MAX_OUTPUT_BYTES:
        raise ValidationError("الصورة بعد المعالجة تتجاوز 2 ميجابايت؛ اختر صورة أصغر أو أقل تفاصيل.")
    return NormalizedSupportImage(output, width, height, hashlib.sha256(original).hexdigest())


class SupportImageField(forms.FileField):
    def clean(self, data, initial=None):
        upload = super().clean(data, initial)
        return normalize_support_image(upload) if upload else None


class StrictVersionField(forms.IntegerField):
    def to_python(self, value):
        if not re.fullmatch(r"[1-9][0-9]{0,9}", str(value or "")):
            raise ValidationError("نسخة التذكرة غير صالحة. حدّث الصفحة ثم أعد المحاولة.")
        return super().to_python(value)


class SupportForm(forms.Form):
    request_nonce = forms.UUIDField(label="معرّف الطلب", widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial.setdefault("request_nonce", uuid.uuid4())

    def full_clean(self):
        # Refuse ambiguity before ANY field (notably the binary decoder) runs.
        if self.is_bound:
            invalid = False
            for mapping in (self.data, self.files):
                for key in mapping:
                    values = mapping.getlist(key) if hasattr(mapping, "getlist") else [mapping[key]]
                    if len(values) != 1:
                        invalid = True
            allowed = set(self.fields) | {"csrfmiddlewaretoken"}
            if set(self.data) - allowed or "image" in self.data:
                invalid = True
            if set(self.files) - {"image"} or (self.files and "image" not in self.fields):
                invalid = True
            if invalid:
                self._errors = forms.utils.ErrorDict()
                self.cleaned_data = {}
                self.add_error(None, "بيانات الطلب غير صالحة: لا تُكرر الحقول أو ترفع ملفات خارج حقل الصورة.")
                return
        super().full_clean()


class SupportTicketForm(SupportForm):
    subject = forms.CharField(label="عنوان السؤال", max_length=150,
                              widget=forms.TextInput(attrs={"maxlength": 150, "autocomplete": "off"}))
    body = forms.CharField(label="سؤالك", max_length=4000,
                           widget=forms.Textarea(attrs={"rows": 7, "maxlength": 4000}))
    image = SupportImageField(label="إرفاق صورة", required=False, help_text=IMAGE_HELP,
                              widget=forms.ClearableFileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}))


class SupportReplyForm(SupportForm):
    action = forms.ChoiceField(choices=[("reply", "رد")], initial="reply", widget=forms.HiddenInput)
    version = StrictVersionField(label="نسخة التذكرة", min_value=1, max_value=2147483646, widget=forms.HiddenInput)
    body = forms.CharField(label="الرد", max_length=4000,
                           widget=forms.Textarea(attrs={"rows": 5, "maxlength": 4000}))
    image = SupportImageField(label="إرفاق صورة", required=False, help_text=IMAGE_HELP,
                              widget=forms.ClearableFileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}))

    def __init__(self, *args, staff=False, **kwargs):
        super().__init__(*args, **kwargs)
        if staff:
            self.fields["status"] = forms.ChoiceField(label="الحالة بعد الرد", required=False,
                choices=[("", "الإبقاء على الحالة الحالية"), *SupportTicket.Status.choices])


class SupportStatusForm(SupportForm):
    action = forms.ChoiceField(choices=[("status", "تحديث الحالة")], initial="status", widget=forms.HiddenInput)
    version = StrictVersionField(label="نسخة التذكرة", min_value=1, max_value=2147483646, widget=forms.HiddenInput)
    status = forms.ChoiceField(label="الحالة الجديدة", choices=SupportTicket.Status.choices)
