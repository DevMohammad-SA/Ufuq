import datetime
import io

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import models
from django.utils import timezone
from PIL import Image

from accounts.models import Role

# Uploaded images are downscaled to fit within this box (px) and re-encoded as
# JPEG at this quality on save. Images are never rejected for size — they are
# compressed instead (see compress_image_field and the save() overrides below).
MAX_IMAGE_DIMENSION = 1600
IMAGE_QUALITY = 80


def compress_image_field(image_field):
    """
    Resizes an uploaded image to fit within MAX_IMAGE_DIMENSION x
    MAX_IMAGE_DIMENSION (preserving aspect ratio, never upscaling smaller
    images), re-encodes it as JPEG at IMAGE_QUALITY, and returns a new
    ContentFile ready to replace the original field's content. Called
    explicitly from save() on models with an ImageField that needs this —
    never runs automatically via a signal, keeping the behavior visible and
    easy to trace from each model's own save() method.

    Returns None when there is nothing to do.
    """
    if not image_field:
        return None

    image_field.seek(0)
    img = Image.open(image_field)
    # JPEG has no alpha channel: flatten anything with transparency (RGBA, LA,
    # palette-with-transparency) onto a white background rather than letting
    # Pillow pick an arbitrary fill. Opaque images convert straight to RGB.
    if img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info
    ):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        img = background
    else:
        img = img.convert("RGB")
    img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.LANCZOS)

    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=IMAGE_QUALITY)
    buffer.seek(0)

    original_name = image_field.name.rsplit(".", 1)[0]
    return ContentFile(buffer.read(), name=f"{original_name}.jpg")


# Create your models here.
class AcademicStage(models.TextChoices):
    GRADE_5 = "grade_5", "خامس ابتدائي"
    GRADE_6 = "grade_6", "سادس ابتدائي"
    GRADE_7 = "grade_7", "أول متوسط"
    GRADE_8 = "grade_8", "ثاني متوسط"
    GRADE_9 = "grade_9", "ثالث متوسط"

class Group(models.Model):
    """
    Represents one of the 3 "بيئات" (environments) in the Horizon program.
    Each environment has ~35 participants and one Group Supervisor.
    """

    class Meta:
        verbose_name = "بيئة"
        verbose_name_plural = "البيئات"

    name = models.CharField(max_length=50,unique=True,verbose_name="اسم البيئة")
    supervisor = models.ManyToManyField(settings.AUTH_USER_MODEL,
                                        blank=True,
                                        limit_choices_to={"role":Role.GROUP_SUPERVISOR},
                                        verbose_name="المشرفون")

    def __str__(self):
        return f"{self.name}"

class Participant(models.Model):
    """
    Program-specific data for a user whose role is PARTICIPANT.
    Kept separate from User (accounts app) so that accounts stays focused
    purely on identity/authentication, while this model owns program data:
    group membership, the triple-currency rewards, and contact info.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL,on_delete=models.CASCADE)
    group = models.ForeignKey(Group,on_delete=models.SET_NULL,null=True,related_name="participants",verbose_name="البيئة")
    miles = models.PositiveIntegerField(default=0,verbose_name="الأميال")
    points = models.PositiveIntegerField(default=0,verbose_name="النقاط")
    purchase_points = models.PositiveIntegerField(default=0,verbose_name="النقاط الشرائية")
    phone = models.CharField(max_length=20,null=True,blank=True,verbose_name="رقم الجوال")
    guardian_phone = models.CharField(max_length=20,null=True,blank=True,verbose_name="رقم جوال ولي الأمر")
    academic_stage = models.CharField(
        max_length=10,
        choices=AcademicStage.choices,
        verbose_name="المرحلة الدراسية"

    )

    class Meta:
        verbose_name = "مشارك"
        verbose_name_plural = "المشاركون"
        ordering = ["user__full_name"]

    def __str__(self):
        group_name = self.group.name if self.group else "بدون بيئة"
        return f"{self.user.full_name} - {group_name}"


class CircleAttendance(models.Model):
    """
    Daily Quran circle attendance record. One record per participant per day
    the circle meets (up to 5 records/week per participant, per the program's
    weekly points table: 15 points total = 3 points/day).

    This model itself has no overridden save() or signals — it only records
    what happened on a given day. Converting attendance into actual
    points/miles/purchase_points happens explicitly in participants/views.py
    (see apply_points_delta and circle_attendance_points), triggered when a
    supervisor submits the attendance form, not automatically whenever this
    model is saved through any other code path (e.g. the admin or a shell).
    """

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="circle_attendances",
        verbose_name="المشارك",
    )
    date = models.DateField(verbose_name="التاريخ")
    attended = models.BooleanField(default=False, verbose_name="حضر؟")
    achieved = models.BooleanField(default=False, verbose_name="إنجاز؟")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={"role": Role.GROUP_SUPERVISOR},
        verbose_name="سجّله",
    )

    class Meta:
        verbose_name = "حضور حلقة"
        verbose_name_plural = "حضور الحلقات"
        constraints = [
            models.UniqueConstraint(
                fields=["participant", "date"],
                name="unique_circle_attendance_per_day",
            )
        ]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.date}"


class MeetingAttendance(models.Model):
    """
    Weekly gathering ("اللقاء الأسبوعي") attendance record. One record per
    participant per week. Full attendance = 8 points, early arrival = extra
    2 points (per the program's weekly points table).
    """

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="meeting_attendances",
        verbose_name="المشارك",
    )
    week_start_date = models.DateField(verbose_name="بداية الأسبوع")
    attended = models.BooleanField(default=False, verbose_name="حضر؟")
    is_early = models.BooleanField(default=False, verbose_name="حضور مبكر؟")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={"role": Role.GROUP_SUPERVISOR},
        verbose_name="سجّله",
    )

    class Meta:
        verbose_name = "حضور لقاء"
        verbose_name_plural = "حضور اللقاءات"
        constraints = [
            models.UniqueConstraint(
                fields=["participant", "week_start_date"],
                name="unique_meeting_attendance_per_week",
            )
        ]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.week_start_date}"


# Maps a file-based format value (WeeklyTask.FORMAT_CHOICES) to the filename
# extensions accepted for it. Shared by TaskSubmissionForm.clean() (extension
# validation) and
# TaskSubmission.get_submitted_format() (labeling an existing submission for
# display) so the two never drift apart. "text" has no entry — a text
# submission has no file at all.
SUBMISSION_FORMAT_EXTENSIONS = {
    "pdf": (".pdf",),
    "image": (".jpg", ".jpeg", ".png"),
    "audio": (".mp3", ".wav", ".m4a"),
    "video": (".mp4", ".mov", ".webm"),
}


class WeeklyTask(models.Model):
    """
    A weekly task assigned to the whole program (not per-group). Several
    tasks can be active in parallel (e.g. "مهمة1" still under review while
    "مهمة2" is already open) — see get_active_tasks() below, which is the
    one source of truth for "which tasks are currently shown" and must be
    used everywhere instead of ordering by created_at and taking the first
    result.
    """

    FORMAT_CHOICES = [
        ("pdf", "ملف PDF"),
        ("image", "صورة"),
        ("audio", "مقطع صوتي"),
        ("video", "مقطع فيديو"),
        ("text", "نص مباشر"),
    ]

    title = models.CharField(max_length=200, verbose_name="عنوان المهمة")
    description = models.TextField(verbose_name="وصف المهمة")
    due_date = models.DateField(verbose_name="موعد التسليم")
    allowed_formats = models.CharField(
        max_length=50,
        verbose_name="الصيغ المسموحة",
        help_text="قائمة مفصولة بفواصل من: pdf, image, audio, video, text",
    )
    require_all_formats = models.BooleanField(
        default=False,
        verbose_name="تتطلب كل الصيغ معًا (AND)",
        help_text=(
            "إذا كان مفعّلًا، يجب على الطالب تقديم كل الصيغ المختارة معًا. "
            "إذا كان معطّلًا، يكفي تقديم صيغة واحدة يختارها الطالب."
        ),
    )
    is_active = models.BooleanField(default=False, verbose_name="مهمة نشطة")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        verbose_name="أنشأها",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الإنشاء")

    class Meta:
        verbose_name = "مهمة أسبوعية"
        verbose_name_plural = "المهام الأسبوعية"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.title} ({self.due_date})"

    def is_past_due(self):
        return datetime.date.today() > self.due_date

    @classmethod
    def get_active_tasks(cls):
        """
        Tasks currently shown to participants and supervisors: manually
        activated (is_active=True) AND not yet past their due date. A task
        past its due date drops out of this list automatically, with no
        need to also flip is_active off.
        """
        return cls.objects.filter(
            is_active=True, due_date__gte=datetime.date.today()
        ).order_by("due_date")

    def get_allowed_formats_list(self):
        return [f.strip() for f in self.allowed_formats.split(",") if f.strip()]

    def has_file_formats(self):
        return any(f != "text" for f in self.get_allowed_formats_list())

    def has_text_format(self):
        return "text" in self.get_allowed_formats_list()

    def get_allowed_formats_display_list(self):
        labels = dict(self.FORMAT_CHOICES)
        return [labels.get(f, f) for f in self.get_allowed_formats_list()]

    def get_allowed_formats_display(self):
        separator = " و" if self.require_all_formats else " أو "
        return separator.join(self.get_allowed_formats_display_list())

    def format_extensions_map(self):
        return {
            "pdf": SUBMISSION_FORMAT_EXTENSIONS["pdf"],
            "image": SUBMISSION_FORMAT_EXTENSIONS["image"],
            "audio": SUBMISSION_FORMAT_EXTENSIONS["audio"],
            "video": SUBMISSION_FORMAT_EXTENSIONS["video"],
        }


class TaskSubmission(models.Model):
    """
    A participant's file submission for a specific WeeklyTask.

    Status is PENDING (awaiting review), a final decision (ACCEPTED/REJECTED),
    or REVISION_REQUIRED when the reviewer returns the same submission to the
    participant for a correction before the original deadline. A returned
    submission never changes a balance or grants an implicit deadline
    extension. Points are NOT applied automatically by this model's save() —
    the review view applies them explicitly and exactly once per decision,
    mirroring the same pattern used for attendance points.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "قيد المراجعة"
        ACCEPTED = "accepted", "مقبولة"
        REJECTED = "rejected", "مرفوضة"
        REVISION_REQUIRED = "returned", "مُعادة للتعديل"

    task = models.ForeignKey(
        WeeklyTask,
        on_delete=models.CASCADE,
        related_name="submissions",
        verbose_name="المهمة",
    )
    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="task_submissions",
        verbose_name="المشارك",
    )
    file = models.FileField(
        upload_to="task_submissions/%Y/%W/",
        blank=True,
        null=True,
        verbose_name="الملف",
    )
    text_content = models.TextField(
        blank=True,
        verbose_name="المحتوى النصي",
        help_text="يُستخدم فقط عند اختيار صيغة (نص مباشر) للتسليم",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name="الحالة",
    )
    is_featured = models.BooleanField(default=False, verbose_name="مميزة")
    points_awarded = models.BooleanField(
        default=False, null=True, verbose_name="احتُسبت نقاط هذه المهمة",
        help_text="علامة دائمة تمنع تكرار المنح؛ القيمة غير المحددة تتطلب تحققًا إداريًا للسجل القديم.",
    )
    award_value = models.PositiveSmallIntegerField(
        null=True, blank=True, editable=False,
        verbose_name="قيمة منحة التسليم المحتسبة",
        help_text="0 أو 10 أو 12؛ السجل القديم غير المحدد يحتاج تحققًا عند تعديل التقييم.",
    )
    rejection_reason = models.TextField(
        blank=True,
        verbose_name="سبب الرفض",
        help_text="يظهر للمشارك عند رفض تسليمه",
    )
    revision_note = models.TextField(
        blank=True,
        verbose_name="ملاحظة التعديل",
        help_text="ملاحظة المشرف عند إعادة التسليم للتعديل قبل الموعد",
    )
    reopened_for_resubmission = models.BooleanField(
        default=False,
        verbose_name="أُتيح للتسليم مجددًا",
    )
    submitted_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الرفع")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="راجعها",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, verbose_name="تاريخ المراجعة")

    class Meta:
        verbose_name = "تسليم مهمة"
        verbose_name_plural = "تسليمات المهام"
        constraints = [
            models.UniqueConstraint(
                fields=["task", "participant"],
                name="unique_submission_per_task_per_participant",
            )
        ]
        ordering = ["-submitted_at"]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.task.title} - {self.get_status_display()}"

    @property
    def grade_revision_token(self):
        return self.reviewed_at.isoformat() if self.reviewed_at else ""

    def save(self, *args, **kwargs):
        # Compress ONLY a freshly uploaded image file — keyed off the file's
        # own extension, not the parent task's allowed formats (a
        # multi-format task might allow "image,pdf", so the task alone
        # doesn't say what this particular file is). `_committed` is False
        # exactly when `self.file` holds a new upload that has not been
        # written to storage yet; a file loaded back from the database is
        # already committed, so later saves (accept/reject, reopen) never
        # re-encode it and cause JPEG generation loss. `self.file` is falsy
        # for a text submission (no file at all), so this is skipped there.
        if (
            self.file
            and not self.file._committed
            and self.file.name.lower().endswith(SUBMISSION_FORMAT_EXTENSIONS["image"])
        ):
            compressed = compress_image_field(self.file)
            if compressed:
                self.file = compressed
        super().save(*args, **kwargs)

    def get_submitted_format(self):
        """
        Which format the *file* preview button should render for this
        submission: the format value whose extensions
        (SUBMISSION_FORMAT_EXTENSIONS) match the uploaded file's name, or ""
        if the file's extension doesn't match anything recognized. Falls
        back to "text" only when there is no file at all. Used by templates
        to pick a preview widget per-submission.

        File is checked before text_content (not the reverse) because a
        require_all_formats task combining a file format with "text" (e.g.
        "image,text") stores both on the same row — the preview button is
        tied to the file, so text_content being present must never shadow
        the file's own format.
        """
        if self.file:
            name = self.file.name.lower()
            for fmt, extensions in SUBMISSION_FORMAT_EXTENSIONS.items():
                if name.endswith(extensions):
                    return fmt
            return ""
        if self.text_content:
            return "text"
        return ""


class TaskGradeRevision(models.Model):
    """Immutable audit of an explicit general-supervisor grading correction."""

    submission = models.ForeignKey(
        TaskSubmission, on_delete=models.PROTECT, related_name="grade_revisions",
        verbose_name="تسليم المهمة",
    )
    old_status = models.CharField(max_length=10, choices=TaskSubmission.Status.choices, verbose_name="التقييم السابق")
    new_status = models.CharField(max_length=10, choices=TaskSubmission.Status.choices, verbose_name="التقييم الجديد")
    old_featured = models.BooleanField(verbose_name="متميز سابقًا")
    new_featured = models.BooleanField(verbose_name="متميز بعد التعديل")
    old_award = models.PositiveSmallIntegerField(verbose_name="المنحة السابقة")
    new_award = models.PositiveSmallIntegerField(verbose_name="المنحة بعد التعديل")
    reason = models.TextField(verbose_name="سبب تعديل التقييم")
    revised_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="+", verbose_name="عدّله",
    )
    revised_at = models.DateTimeField(auto_now_add=True, verbose_name="وقت التعديل")

    class Meta:
        verbose_name = "تعديل تقييم مهمة"
        verbose_name_plural = "تعديلات تقييم المهام"
        ordering = ["-revised_at", "-pk"]


class StoreProduct(models.Model):
    """
    A store item participants can purchase with purchase_points.
    Managed entirely through the Django admin (Unfold) given the tight
    timeline — no custom management UI beyond what's needed for orders.
    """

    name = models.CharField(max_length=150, verbose_name="اسم المنتج")
    description = models.TextField(blank=True, verbose_name="الوصف")
    image = models.ImageField(
        upload_to="store_products/", blank=True, null=True, verbose_name="الصورة"
    )
    price = models.PositiveIntegerField(verbose_name="السعر (نقاط شرائية)")
    stock = models.PositiveIntegerField(default=0, verbose_name="الكمية المتوفرة")

    class Meta:
        verbose_name = "منتج"
        verbose_name_plural = "المنتجات"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def is_available(self):
        return self.stock > 0

    def save(self, *args, **kwargs):
        # Compress the image only when it is a new upload. `_committed` is
        # False for a just-assigned upload and True for a value loaded from
        # the database, so a plain field edit (e.g. changing price/stock via
        # StoreProductForm without re-picking the image) re-saves the row
        # without ever re-encoding the stored image.
        if self.image and not self.image._committed:
            compressed = compress_image_field(self.image)
            if compressed:
                self.image = compressed
        super().save(*args, **kwargs)


class StoreOrder(models.Model):
    """
    A single participant's order for exactly one unit of one product.
    price_at_order snapshots StoreProduct.price at order time, so later
    price changes never retroactively affect an existing order (same
    snapshot philosophy used elsewhere in the project, e.g. attendance
    points-at-grant time).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "قيد التنفيذ"
        COMPLETED = "completed", "مكتمل"
        REFUNDED = "refunded", "مسترجَع"

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="store_orders",
        verbose_name="المشارك",
    )
    product = models.ForeignKey(
        StoreProduct,
        on_delete=models.PROTECT,
        related_name="orders",
        verbose_name="المنتج",
    )
    price_at_order = models.PositiveIntegerField(verbose_name="السعر وقت الطلب")
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name="الحالة",
    )
    ordered_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الطلب")
    completed_at = models.DateTimeField(
        null=True, blank=True, verbose_name="تاريخ الاكتمال"
    )
    refunded_at = models.DateTimeField(
        null=True, blank=True, verbose_name="تاريخ الاسترجاع"
    )

    class Meta:
        verbose_name = "طلب"
        verbose_name_plural = "الطلبات"
        ordering = ["-ordered_at"]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.product.name} ({self.get_status_display()})"


class PointsLedgerEntry(models.Model):
    """
    Central audit log for every points grant/deduction that flows through
    apply_points_delta, regardless of source (attendance, tasks, Quran
    circle, or manual extra points). Store purchases/refunds are
    deliberately NOT logged here — they're a separate currency movement
    (purchase_points only) tracked via StoreOrder itself.
    """

    class Source(models.TextChoices):
        MEETING_ATTENDANCE = "meeting_attendance", "حضور اللقاء الأسبوعي"
        QURAN_CIRCLE = "quran_circle", "الحلقة القرآنية"
        WEEKLY_TASK = "weekly_task", "المهمة الأسبوعية"
        WEEKLY_ACTIVITY = "weekly_activity", "فعالية الأسبوع"
        EXTRA = "extra", "نقاط إضافية"

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="points_ledger_entries",
        verbose_name="المشارك",
    )
    # Signed on purpose (not PositiveIntegerField) — a correction (e.g. an
    # attendance edit that lowers a previous grant) or a manual deduction
    # must be representable as a negative delta.
    points_delta = models.IntegerField(verbose_name="التغيير في النقاط")
    source = models.CharField(max_length=20, choices=Source.choices, verbose_name="المصدر")
    description = models.CharField(max_length=255, verbose_name="الوصف")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="التاريخ")
    event_date = models.DateField(
        null=True, blank=True, verbose_name="تاريخ الحدث",
        help_text="اليوم الفعلي للنشاط؛ يبقى فارغًا عندما لم يُسجل تاريخ الحدث القديم.",
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        verbose_name="مُنِح بواسطة",
    )

    class Meta:
        verbose_name = "سجل نقاط"
        verbose_name_plural = "سجل النقاط"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.points_delta:+d} - {self.description}"


class PointsResetSnapshot(models.Model):
    """
    A single participant's points value captured at the exact moment of a
    program-wide points reset, BEFORE the reset zeroes it out. One row per
    participant per reset event (not one row per event) — this makes
    querying "who had the most points during period X" a plain filter +
    order_by, with no need to unpack a JSON blob.

    Every row created by one reset click shares the same reset_at timestamp
    down to the microsecond (all inserted in a single bulk_create call), so
    the history view groups rows into "reset events" by truncating reset_at
    to the second — precise enough in practice with no separate batch-id
    column.
    """

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="points_snapshots",
        verbose_name="المشارك",
    )
    points_before_reset = models.PositiveIntegerField(verbose_name="النقاط قبل التصفير")
    reset_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ التصفير")
    reset_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        verbose_name="نفّذه",
    )

    class Meta:
        verbose_name = "لقطة نقاط قبل التصفير"
        verbose_name_plural = "لقطات نقاط قبل التصفير"
        ordering = ["-reset_at", "-points_before_reset"]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.points_before_reset} ({self.reset_at:%Y-%m-%d %H:%M})"


class WeeklyActivityAttendance(models.Model):
    """
    Weekly activity attendance — a single flat 10-point activity with no
    fixed day (recorded whenever the supervisor runs it that week), no
    name/description needed (unlike WeeklyTask). Same bulk-roster-with-
    date-picker UI pattern as CircleAttendance/MeetingAttendance/quran
    circle, but with a single attended flag instead of separate
    attendance/achievement dimensions.
    """

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="weekly_activity_attendances",
        verbose_name="المشارك",
    )
    date = models.DateField(verbose_name="التاريخ")
    attended = models.BooleanField(default=False, verbose_name="حاضر؟")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        verbose_name="سجّله",
    )

    class Meta:
        verbose_name = "فعالية الأسبوع"
        verbose_name_plural = "فعاليات الأسبوع"
        constraints = [
            models.UniqueConstraint(
                fields=["participant", "date"],
                name="unique_weekly_activity_per_day",
            )
        ]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.date}"


class EliteTripAttendance(models.Model):
    """Data-only elite-trip preparation, deliberately separate from rewards."""

    class Status(models.TextChoices):
        PRESENT = "present", "حاضر"
        EXCUSED = "excused", "معتذر"
        ABSENT = "absent", "غائب"
        NOT_NOMINATED = "not_nominated", "غير مرشح"

    participant = models.ForeignKey(
        Participant,
        on_delete=models.CASCADE,
        related_name="elite_trip_attendances",
        verbose_name="المشارك",
    )
    date = models.DateField(verbose_name="تاريخ التحضير")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ABSENT,
        verbose_name="حالة التحضير",
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        limit_choices_to={
            "role__in": [Role.GROUP_SUPERVISOR, Role.GENERAL_SUPERVISOR]
        },
        verbose_name="سجّله",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الإنشاء")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        verbose_name = "تحضير رحلة النخبة"
        verbose_name_plural = "تحضيرات رحلة النخبة"
        constraints = [
            models.UniqueConstraint(
                fields=["participant", "date"],
                name="unique_elite_trip_attendance_per_day",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["present", "excused", "absent", "not_nominated"]
                ),
                name="elite_trip_status_is_valid",
            ),
        ]

    def __str__(self):
        return f"{self.participant.user.full_name} - {self.date} - {self.get_status_display()}"


class TaskReviewPermission(models.Model):
    """Explicit, revocable delegation; never grants task-management access."""
    supervisor = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="task_review_permission",
        limit_choices_to={"role": Role.GROUP_SUPERVISOR},
        verbose_name="مشرف البيئة",
    )
    enabled = models.BooleanField(default=False, verbose_name="يمكنه تصحيح مهام طلابه")
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="task_review_permissions_granted", verbose_name="حدّث الإذن",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        verbose_name = "إذن تصحيح مهام"
        verbose_name_plural = "أذونات تصحيح المهام"


class SupervisorCapability(models.Model):
    """Store/tasks require LIMITED; student management also supports GROUP."""

    supervisor = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="limited_capabilities", verbose_name="المشرف",
    )
    manage_store = models.BooleanField(default=False, verbose_name="إدارة المتجر")
    follow_tasks = models.BooleanField(default=False, verbose_name="متابعة وتصحيح المهام")
    manage_students = models.BooleanField(default=False, verbose_name="إدارة الطلاب")
    view_store_orders = models.BooleanField(null=True, default=None, verbose_name="الاطلاع على طلبات المتجر")
    manage_store_products = models.BooleanField(null=True, default=None, verbose_name="إدارة منتجات المتجر")
    complete_store_orders = models.BooleanField(null=True, default=None, verbose_name="إكمال طلبات المتجر")
    refund_store_orders = models.BooleanField(null=True, default=None, verbose_name="استرجاع طلبات المتجر")
    view_task_submissions = models.BooleanField(null=True, default=None, verbose_name="الاطلاع على تسليمات المهام")
    accept_task_submissions = models.BooleanField(null=True, default=None, verbose_name="قبول تسليمات المهام")
    reject_task_submissions = models.BooleanField(null=True, default=None, verbose_name="رفض تسليمات المهام")
    add_students = models.BooleanField(null=True, default=None, verbose_name="إضافة الطلاب")
    edit_students = models.BooleanField(null=True, default=None, verbose_name="تعديل بيانات الطلاب")
    deactivate_students = models.BooleanField(null=True, default=None, verbose_name="تعطيل حسابات الطلاب")
    manage_support_tickets = models.BooleanField(default=False, verbose_name="متابعة الدعم الفني")
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="+", verbose_name="حدّث الصلاحيات",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        verbose_name = "صلاحيات مشرف محددة"
        verbose_name_plural = "صلاحيات المشرفين المحددة"


class SupervisorReportPermission(models.Model):
    """An explicit report policy, including durable denials of inherited access."""

    supervisor = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="report_permissions", verbose_name="المشرف",
    )
    view_reports = models.BooleanField(default=False, verbose_name="الاطلاع على التقارير")
    prepare_reports = models.BooleanField(default=False, verbose_name="إعداد وتصدير التقارير")
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="+", verbose_name="حدّث أذونات التقارير",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        verbose_name = "إذن تقارير مشرف"
        verbose_name_plural = "أذونات تقارير المشرفين"


class SupervisorTaskGradePermission(models.Model):
    """Independent correction policy; absence inherits GENERAL access only."""

    supervisor = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="task_grade_permission", verbose_name="المشرف",
    )
    enabled = models.BooleanField(default=False, verbose_name="تعديل تقييم المهام والتميز")
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="+", verbose_name="حدّث إذن التقييم",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        verbose_name = "إذن تعديل تقييم مشرف"
        verbose_name_plural = "أذونات تعديل تقييم المشرفين"


class MeetingNote(models.Model):
    """Private staff note independent of attendance and points calculations."""
    participant = models.ForeignKey(
        Participant, on_delete=models.CASCADE, related_name="meeting_notes",
        verbose_name="الطالب",
    )
    meeting_date = models.DateField(verbose_name="تاريخ اللقاء")
    text = models.TextField(max_length=2000, verbose_name="الملاحظة")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="meeting_notes_created", verbose_name="أضافها",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="meeting_notes_updated", verbose_name="حدّثها",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-meeting_date", "-updated_at"]
        constraints = [models.UniqueConstraint(
            fields=["participant", "meeting_date"], name="unique_student_meeting_note",
        )]
        verbose_name = "ملاحظة لقاء خاصة"
        verbose_name_plural = "ملاحظات اللقاء الخاصة"


# Guardian declarations are independent of EliteTripAttendance and all rewards.
import uuid
from decimal import Decimal
from django.core.validators import MinValueValidator


class EliteTrip(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "مسودة"
        APPROVED = "approved", "معتمدة"
        CLOSED = "closed", "مغلقة"
        CANCELLED = "cancelled", "ملغاة"

    class StudentVisibility(models.TextChoices):
        ALL = "all", "المرشحون وغير المرشحين ضمن نطاق الرحلة"
        SELECTED = "selected", "المرشحون فقط"

    title = models.CharField(max_length=150, verbose_name="عنوان الرحلة")
    date = models.DateField(null=True, blank=True, verbose_name="تاريخ الرحلة")
    time = models.TimeField(null=True, blank=True, verbose_name="وقت بدء الرحلة")
    location = models.CharField(max_length=250, blank=True, verbose_name="مكان الرحلة")
    fee = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                              validators=[MinValueValidator(Decimal("0"))], verbose_name="الرسوم بالريال")
    hide_fee = models.BooleanField(default=False, verbose_name="إخفاء الرسوم من الاستمارة")
    meeting_point = models.CharField(max_length=250, blank=True, verbose_name="نقطة التجمع")
    departure_time = models.TimeField(null=True, blank=True, verbose_name="وقت الانطلاق")
    return_time = models.TimeField(null=True, blank=True, verbose_name="وقت العودة")
    instructions = models.TextField(max_length=3000, blank=True, verbose_name="التعليمات")
    details = models.TextField(max_length=5000, blank=True, verbose_name="تفاصيل الرحلة")
    scope_group = models.ForeignKey(Group, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="elite_trips", verbose_name="نطاق البيئة")
    student_visibility = models.CharField(max_length=12, choices=StudentVisibility.choices,
                                          default=StudentVisibility.ALL, verbose_name="ظهور الرحلة للطالب")
    require_attachment = models.BooleanField(default=False, verbose_name="طلب مرفق قبل إرسال الاستمارة")
    attachment_label = models.CharField(max_length=150, blank=True, verbose_name="اسم المرفق المطلوب")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT, verbose_name="الحالة")
    version = models.PositiveIntegerField(default=1, verbose_name="نسخة الرحلة")
    snapshot = models.JSONField(default=dict, blank=True, editable=False, verbose_name="اللقطة المعتمدة")
    snapshot_sha256 = models.CharField(max_length=64, blank=True, editable=False, verbose_name="بصمة الرحلة")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                   related_name="+", verbose_name="أنشأها")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+", verbose_name="اعتمدها")
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name="وقت الاعتماد")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الإنشاء")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "رحلة نخبة"
        verbose_name_plural = "رحلات النخبة"
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=["draft", "approved", "closed", "cancelled"]), name="elite_trip_valid_status"),
            models.CheckConstraint(condition=models.Q(fee__isnull=True) | models.Q(fee__gte=0), name="elite_trip_nonnegative_fee"),
            models.CheckConstraint(condition=models.Q(student_visibility__in=["all", "selected"]), name="elite_trip_valid_visibility"),
        ]

    def __str__(self):
        return self.title


class EliteTripNomination(models.Model):
    trip = models.ForeignKey(EliteTrip, on_delete=models.PROTECT, related_name="nominations", verbose_name="الرحلة")
    participant = models.ForeignKey(Participant, on_delete=models.PROTECT, related_name="trip_nominations", verbose_name="الطالب")
    is_selected = models.BooleanField(default=False, verbose_name="مرشح")
    frozen_member = models.BooleanField(default=False, editable=False, verbose_name="ضمن النطاق المعتمد")
    reason = models.CharField(max_length=250, blank=True, verbose_name="سبب الاختيار اليدوي")
    student_name = models.CharField(max_length=100, blank=True, verbose_name="اسم الطالب وقت الاعتماد")
    group_name = models.CharField(max_length=50, blank=True, verbose_name="اسم البيئة وقت الاعتماد")
    group_snapshot_id = models.PositiveBigIntegerField(null=True, blank=True, verbose_name="مرجع البيئة التاريخي")
    points_snapshot = models.PositiveIntegerField(default=0, verbose_name="لقطة النقاط")
    rank_snapshot = models.PositiveIntegerField(null=True, blank=True, verbose_name="الترتيب في البيئة")
    notified_at = models.DateTimeField(null=True, blank=True, verbose_name="وقت إتاحة الدعوة داخل الحساب")
    read_at = models.DateTimeField(null=True, blank=True, verbose_name="وقت قراءة الدعوة")

    class Meta:
        ordering = ["group_name", "rank_snapshot", "participant_id"]
        verbose_name = "ترشيح رحلة نخبة"
        verbose_name_plural = "ترشيحات رحلات النخبة"
        constraints = [models.UniqueConstraint(fields=["trip", "participant"], name="elite_trip_unique_nomination")]
        indexes = [models.Index(fields=["participant", "frozen_member", "is_selected"], name="elite_trip_own_invites")]


class GuardianTripConsent(models.Model):
    class Decision(models.TextChoices):
        YES = "yes", "موافق"
        NO = "no", "غير موافق"

    class Relation(models.TextChoices):
        FATHER = "father", "الأب"
        MOTHER = "mother", "الأم"
        GUARDIAN = "guardian", "ولي أمر أو مخوّل بالرعاية"

    nomination = models.OneToOneField(EliteTripNomination, on_delete=models.PROTECT, related_name="consent", verbose_name="الدعوة")
    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, verbose_name="مرجع الرد")
    decision = models.CharField(max_length=3, choices=Decision.choices, verbose_name="قرار ولي الأمر")
    guardian_name = models.CharField(max_length=100, verbose_name="اسم ولي الأمر")
    guardian_relation = models.CharField(max_length=10, choices=Relation.choices, verbose_name="صفة ولي الأمر")
    notes = models.TextField(max_length=1500, blank=True, verbose_name="ملاحظات ولي الأمر")
    declaration_accepted = models.BooleanField(default=False, verbose_name="إقرار ولي الأمر")
    signature = models.BinaryField(editable=False, verbose_name="التوقيع الخاص بصيغة PNG")
    signature_sha256 = models.CharField(max_length=64, editable=False, verbose_name="بصمة التوقيع")
    attachment = models.BinaryField(null=True, blank=True, default=None, editable=False, verbose_name="المرفق الخاص")
    attachment_mime = models.CharField(max_length=50, blank=True, default="", verbose_name="نوع المرفق")
    attachment_sha256 = models.CharField(max_length=64, blank=True, default="", verbose_name="بصمة المرفق")
    trip_sha256 = models.CharField(max_length=64, editable=False, verbose_name="بصمة الرحلة المعتمدة")
    content_sha256 = models.CharField(max_length=64, editable=False, verbose_name="بصمة محتوى الرد")
    verification_method = models.CharField(max_length=30, default="account_declaration", editable=False, verbose_name="طريقة الإرسال غير الموثقة")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+", verbose_name="حساب الطالب المرسل")
    submitted_at = models.DateTimeField(auto_now_add=True, verbose_name="وقت استلام القرار")

    class Meta:
        ordering = ["-submitted_at", "-pk"]
        verbose_name = "إقرار ولي أمر لرحلة"
        verbose_name_plural = "إقرارات أولياء الأمور للرحلات"
        constraints = [
            models.CheckConstraint(condition=models.Q(decision__in=["yes", "no"]), name="elite_consent_valid_decision"),
            models.CheckConstraint(condition=models.Q(guardian_relation__in=["father", "mother", "guardian"]), name="elite_consent_valid_relation"),
            models.CheckConstraint(condition=models.Q(declaration_accepted=True), name="elite_consent_declaration_required"),
            models.CheckConstraint(condition=models.Q(verification_method="account_declaration"), name="elite_consent_account_declaration"),
        ]


class EliteTripAudit(models.Model):
    trip = models.ForeignKey(EliteTrip, on_delete=models.PROTECT, related_name="audit_events", verbose_name="الرحلة")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+", verbose_name="منفذ الإجراء")
    event = models.CharField(max_length=30, verbose_name="الإجراء")
    data = models.JSONField(default=dict, verbose_name="مراجع الإجراء دون بيانات حساسة")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="وقت الإجراء")

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = "تدقيق رحلة نخبة"
        verbose_name_plural = "تدقيق رحلات النخبة"


class EliteTripNotification(models.Model):
    class Kind(models.TextChoices):
        NOMINATED = "nominated", "مرشح"
        NOT_NOMINATED = "not_nominated", "غير مرشح"
        CLOSED = "closed", "رحلة مغلقة"
        CANCELLED = "cancelled", "رحلة ملغاة"

    nomination = models.ForeignKey(EliteTripNomination, on_delete=models.PROTECT,
                                    related_name="notifications", verbose_name="الدعوة")
    kind = models.CharField(max_length=20, choices=Kind.choices, verbose_name="نوع الإشعار")
    trip_version = models.PositiveIntegerField(verbose_name="نسخة الرحلة عند الإشعار")
    message = models.CharField(max_length=600, verbose_name="نص الإشعار")
    created_at = models.DateTimeField(default=timezone.now, verbose_name="وقت الإشعار")
    read_at = models.DateTimeField(null=True, blank=True, verbose_name="وقت قراءة الإشعار")

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "إشعار حالة رحلة"
        verbose_name_plural = "إشعارات حالات الرحلات"
        constraints = [
            models.UniqueConstraint(fields=["nomination", "trip_version"], name="elite_trip_notification_unique"),
            models.CheckConstraint(condition=models.Q(kind__in=["nominated", "not_nominated", "closed", "cancelled"]),
                                   name="elite_trip_notification_kind"),
        ]
        indexes = [models.Index(fields=["nomination", "read_at", "created_at"], name="elite_trip_notification_read")]


class SupportTicket(models.Model):
    """Private support thread; routing follows the owner's CURRENT environment."""

    class Status(models.TextChoices):
        OPEN = "open", "مفتوحة"
        IN_PROGRESS = "in_progress", "قيد المعالجة"
        CLOSED = "closed", "مغلقة"

    participant = models.ForeignKey(
        Participant, on_delete=models.PROTECT, related_name="support_tickets",
        verbose_name="صاحب التذكرة",
    )
    subject = models.CharField(max_length=150, verbose_name="عنوان السؤال")
    status = models.CharField(max_length=12, choices=Status.choices,
                              default=Status.OPEN, verbose_name="حالة التذكرة")
    version = models.PositiveIntegerField(default=1, verbose_name="نسخة التذكرة")
    request_nonce = models.UUIDField(unique=True, editable=False, verbose_name="معرّف طلب الإنشاء")
    payload_sha256 = models.CharField(max_length=64, editable=False, verbose_name="بصمة طلب الإنشاء")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="وقت الإنشاء")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        ordering = ["-updated_at", "-pk"]
        verbose_name = "تذكرة دعم فني خاصة"
        verbose_name_plural = "تذاكر الدعم الفني الخاصة"
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=["open", "in_progress", "closed"]),
                                   name="support_ticket_valid_status"),
            models.CheckConstraint(condition=models.Q(version__gte=1), name="support_ticket_positive_version"),
        ]
        indexes = [
            models.Index(fields=["participant", "status", "updated_at"], name="support_owner_status_updated"),
            models.Index(fields=["status", "updated_at"], name="support_status_updated"),
        ]

    def __str__(self):
        # A private question must never appear in a generic object label/log.
        return f"تذكرة #{self.pk}"


class SupportMessage(models.Model):
    """Append-only messages and status audits; never expose these via public media."""

    class AuthorKind(models.TextChoices):
        STUDENT = "student", "الطالب"
        STAFF = "staff", "فريق الدعم"

    ticket = models.ForeignKey(SupportTicket, on_delete=models.PROTECT,
                               related_name="messages", verbose_name="التذكرة")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                               related_name="support_messages", verbose_name="المرسل")
    author_kind = models.CharField(max_length=7, choices=AuthorKind.choices, verbose_name="صفة المرسل وقت الإرسال")
    author_name = models.CharField(max_length=100, blank=True, editable=False, verbose_name="اسم المرسل وقت الإرسال")
    body = models.TextField(max_length=4000, blank=True, verbose_name="نص الرسالة")
    image = models.BinaryField(null=True, blank=True, editable=False, verbose_name="صورة خاصة منزوعة البيانات الوصفية")
    image_size = models.PositiveIntegerField(default=0, editable=False, verbose_name="حجم الصورة بالبايت")
    image_width = models.PositiveSmallIntegerField(default=0, editable=False, verbose_name="عرض الصورة")
    image_height = models.PositiveSmallIntegerField(default=0, editable=False, verbose_name="ارتفاع الصورة")
    # A blank body is permitted only for an explicit staff status audit.
    is_status_update = models.BooleanField(default=False, editable=False, verbose_name="تحديث الحالة فقط")
    status_from = models.CharField(max_length=12, choices=SupportTicket.Status.choices,
                                   blank=True, editable=False, verbose_name="الحالة السابقة")
    status_to = models.CharField(max_length=12, choices=SupportTicket.Status.choices,
                                 blank=True, editable=False, verbose_name="الحالة بعد الإجراء")
    request_nonce = models.UUIDField(unique=True, editable=False, verbose_name="معرّف طلب الرسالة")
    payload_sha256 = models.CharField(max_length=64, editable=False, verbose_name="بصمة طلب الرسالة")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="وقت الإرسال")

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = "رسالة دعم خاصة"
        verbose_name_plural = "رسائل الدعم الخاصة"
        constraints = [
            models.CheckConstraint(condition=models.Q(author_kind__in=["student", "staff"]),
                                   name="support_message_valid_author"),
            models.CheckConstraint(condition=models.Q(status_from__in=["", "open", "in_progress", "closed"]),
                                   name="support_message_valid_from"),
            models.CheckConstraint(condition=models.Q(status_to__in=["", "open", "in_progress", "closed"]),
                                   name="support_message_valid_to"),
            models.CheckConstraint(condition=models.Q(image_size__lte=2097152), name="support_image_size_limit"),
        ]
        indexes = [models.Index(fields=["ticket", "created_at", "id"], name="support_thread_chronological")]

    def __str__(self):
        return f"رسالة دعم #{self.pk}"
