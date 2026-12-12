# الموديلات

> مستخرج حقلًا حقلًا من `accounts/models.py` و`participants/models.py` (تحقّق مباشر
> من الكود الفعلي، لا من نسخة سابقة). المراجع أدناه بصيغة "اسم الدالة/الكلاس"
> بدل رقم السطر، لأن أرقام الأسطر تتغيّر مع كل تعديل بينما الأسماء لا تتغيّر إلا
> عمدًا. `verbose_name` العربي بين قوسين حيث يفيد.

## تطبيق `accounts`

### `User` — `accounts/models.py`, كلاس `User`

يرث `AbstractBaseUser` + `PermissionsMixin`. `USERNAME_FIELD = "username"`.
مديره `UserManager` المخصص (`create_user` / `create_superuser`).

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `national_id` | `CharField(max_length=10, unique=True, blank=True, null=True)` | الهوية الوطنية / الإقامة. مفتاح دخول المشارك. |
| `username` | `CharField(max_length=30, unique=True, blank=True, null=True)` | اسم المستخدم. مفتاح دخول المشرفين. |
| `role` | `CharField(max_length=30, choices=Role.choices)` | الدور. لا قيمة افتراضية. |
| `full_name` | `CharField(max_length=100, blank=True)` | الاسم الكامل. |
| `is_active` | `BooleanField(default=True)` | يُفحص في الـ backend. تعطيل المشارك الناعم يغيّر هذا العلم فقط، فلا يحذف المستخدم أو صف `Participant`. |
| `is_staff` | `BooleanField(default=False)` | الوصول لواجهة أدمن Django. |
| `must_set_password` | `BooleanField(default=False)` | إذا `True`: المشارك مُجبَر على صفحة تعيين كلمة مرور جديدة. راجع [`authentication.md`](authentication.md). |
| `date_joined` | `DateTimeField(auto_now_add=True)` | — |
| `+ PermissionsMixin` | `is_superuser`, `groups`, `user_permissions` | من Django. |

دالة `User.clean()` ترفض المستخدم بلا `username` **و**بلا `national_id`.

### `Role` — `accounts/models.py`, كلاس `Role` (`TextChoices`)

`participant` / `group_supervisor` / `general_supervisor` / `superadmin` /
`limited_supervisor` (مشرف بصلاحيات محددة، بلا منح افتراضي).
راجع [`roles-and-permissions.md`](roles-and-permissions.md).

### `PasswordResetRequest` — `accounts/models.py`, كلاس `PasswordResetRequest`

طلب استرجاع كلمة مرور من مشارك، يعالجه المشرف العام.

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `user` | `FK(AUTH_USER_MODEL, on_delete=CASCADE, related_name="password_reset_requests")` | صاحب الطلب. |
| `requested_at` | `DateTimeField(auto_now_add=True)` | — |
| `resolved` | `BooleanField(default=False)` | — |
| `resolved_at` | `DateTimeField(null=True, blank=True)` | — |
| `resolved_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, blank=True, related_name="+")` | المشرف الذي وافق. |

`Meta.ordering = ["-requested_at"]`.

---

## تطبيق `participants`

### إضافات الصلاحيات والدعم — طلب6ديسمبر2026

الهجرة0031 تضيف عشرة حقول `BooleanField(null=True, default=None)` إلى `SupervisorCapability`: view_store_orders/manage_store_products/complete_store_orders/refund_store_orders، view_task_submissions/accept_task_submissions/reject_task_submissions، add_students/edit_students/deactivate_students. None يرث العلم القديم المناسب، False منع صريح وTrue منح؛ أسماء الحراس ومجال كل فعل في [دليل التفصيل](granular-permissions.md). لا `RunPython` أو تحويل حسابات/منح/أرصدة. الأعلام العامة القديمة باقية للتوافق، والنموذج الجديد يكتب التفاصيل.

`SupportTicket`: participant FK/PROTECT باسمsupport_tickets، subject CharField150، status مفتوحة/قيد المعالجة/مغلقة، version PositiveInteger≥1، request_nonce UUID فريد وpayload_sha256 CharField64، created_at/updated_at. ترتيب-updated_at/-pk وفهرسا الحالة/التحديث والمالك/الحالة/التحديث، وقيدا الحالة والنسخة.

`SupportMessage`: ticket FK/PROTECT باسمmessages، author FK/PROTECT باسمsupport_messages، author_kind طالب/فريق وauthor_name لقطة100، body TextField4000، image BinaryField خاص nullable غير قابل للتحرير وأعدادimage_size/image_width/image_height، request_nonce UUID فريد وبصمة64، created_at، is_status_update وحالتاstatus_from/status_to. ترتيبcreated_at/pk وفهرس التذكرة/الوقت/المعرف، وقيود الصفة والحالات وحد2MiB. اتساق تحديث الحالة والأبعاد والنص يفحص في الخدمة والنموذج. لا يُسجّل النموذجان في الأدمن، ولاimage فيmedia العام. التفاصيل والحدود والنطاق في [الدعم](support.md).

### `AcademicStage` — `participants/models.py`, كلاس `AcademicStage` (`TextChoices`)

`grade_5`=خامس ابتدائي، `grade_6`=سادس ابتدائي، `grade_7`=أول متوسط،
`grade_8`=ثاني متوسط، `grade_9`=ثالث متوسط.

### `Group` (بيئة) — `participants/models.py`, كلاس `Group`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `name` | `CharField(max_length=50, unique=True)` | اسم البيئة. المطابقة في الاستيراد تتم بالاسم الدقيق. |
| `supervisor` | `ManyToManyField(AUTH_USER_MODEL, blank=True, limit_choices_to={"role": GROUP_SUPERVISOR})` | **⚠️ تغيّر مؤخرًا من `ForeignKey` إلى `ManyToManyField`** — بيئة واحدة يمكن أن يكون لها **أكثر من مشرف بيئة**، وقد يسند مشرف إلى أكثر من بيئة. بدون `related_name` تكون العلاقة العكسية من `User` هي `group_set`. الواجهات المقيدة لمشرف البيئة تجمع `allowed_groups()` وتعمل على كل بيئاته المسندة، لا على أول عنصر في العلاقة. أدمن Django يعرض الحقل بأداة `filter_horizontal`. **هجرة `0010` التي نفّذت التحويل لا تنقل بيانات العلاقة القديمة** إلى جدول الربط الجديد — راجع [`deployment.md`](deployment.md#5-فحص-توافق-البيانات-قبل-الترقية). |

### `Participant` (مشارك) — `participants/models.py`, كلاس `Participant`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `user` | `OneToOneField(AUTH_USER_MODEL, on_delete=CASCADE)` | **بدون `related_name`** → الوصول عبر `user.participant`. |
| `group` | `FK(Group, on_delete=SET_NULL, null=True, related_name="participants")` | البيئة. |
| `miles` | `PositiveIntegerField(default=0)` | الأميال. |
| `points` | `PositiveIntegerField(default=0)` | النقاط. |
| `purchase_points` | `PositiveIntegerField(default=0)` | النقاط الشرائية. |
| `phone` | `CharField(max_length=20, null=True, blank=True)` | جوال المشارك. |
| `guardian_phone` | `CharField(max_length=20, null=True, blank=True)` | جوال ولي الأمر. |
| `academic_stage` | `CharField(max_length=10, choices=AcademicStage.choices)` | لا قيمة افتراضية. |

`Meta.ordering = ["user__full_name"]`.

تعطيل المشارك ليس حذفًا لهذا الموديل أو للمستخدم المرتبط به: تبقى الأرصدة وكل
العلاقات التاريخية (الحضور، المهام، الملاحظات، الطلبات، دفتر النقاط واللقطات)
كما هي، وتعود بلا تصفير عند إعادة تفعيل الحساب.

> **ملاحظة على واجهة المشارك:** منذ التحديث 1.1.0 لا تُعرض بطاقة "النقاط"
> (`points`) في لوحة المشارك — تُعرض فقط "الأميال" و"النقاط الشرائية". الحقل
> `points` **لا يزال موجودًا ويُحدَّث فعليًا** في قاعدة البيانات (يُستخدم في
> ترتيب مؤشر رحلة النخبة وفي تصفير النقاط)، لكنه اختيار عرض واجهة فقط، وليس
> تغييرًا في الموديل. راجع [`points-system.md`](points-system.md).

### `CircleAttendance` (حضور حلقة) — `participants/models.py`, كلاس `CircleAttendance`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="circle_attendances")` | — |
| `date` | `DateField` | تاريخ اليوم. |
| `attended` | `BooleanField(default=False)` | حضر؟ = 3 نقاط. |
| `achieved` | `BooleanField(default=False)` | أنجز؟ = 2 نقطة. مستقل عن `attended`. |
| `recorded_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, limit_choices_to={"role": GROUP_SUPERVISOR})` | من سجّله (قد يكون مشرفًا عامًا فعليًا — القيد للأدمن فقط، لا يُفرض على مستوى الـ View أو قاعدة البيانات). |

`Meta.constraints`: `UniqueConstraint(fields=["participant", "date"], name="unique_circle_attendance_per_day")` — **سجل واحد لكل مشارك في اليوم**.

### `MeetingAttendance` (حضور لقاء) — `participants/models.py`, كلاس `MeetingAttendance`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="meeting_attendances")` | — |
| `week_start_date` | `DateField` | **اسم الحقل مضلِّل**: يُخزَّن فيه التاريخ المختار في الواجهة حرفيًا كـ "تاريخ اللقاء"، بلا أي حساب لبداية أسبوع (انظر docstring كلاس `SupervisorDashboardView`). |
| `attended` | `BooleanField(default=False)` | حضر؟ = 8 نقاط. |
| `is_early` | `BooleanField(default=False)` | حضور مبكر؟ = 2 نقطة إضافية. |
| `recorded_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, limit_choices_to={"role": GROUP_SUPERVISOR})` | — |

`Meta.constraints`: `UniqueConstraint(fields=["participant", "week_start_date"], name="unique_meeting_attendance_per_week")`.

### `WeeklyActivityAttendance` (فعالية الأسبوع) — `participants/models.py`, كلاس `WeeklyActivityAttendance`

> **جديد** منذ الإصدار 1.1.0. لا علاقة له بـ `MeetingAttendance` أو
> `CircleAttendance` — عملة نقاط ثالثة مستقلة بنمط تحضير مطابق تمامًا (كشف +
> منتقي تاريخ)، لكن بعلم حضور واحد فقط بلا أبعاد إضافية، بلا اسم أو وصف
> للفعالية نفسها (خلافًا لـ `WeeklyTask`).

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="weekly_activity_attendances")` | — |
| `date` | `DateField` | تاريخ الفعالية. |
| `attended` | `BooleanField(default=False)` | حاضر؟ = 10 نقاط (كامل، بلا تدرّج). |
| `recorded_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True)` | **بدون `limit_choices_to`** (خلافًا لـ `CircleAttendance`/`MeetingAttendance`) — منطقي لأن هذه الفعالية يسجّلها أيضًا المشرف العام/النظام، لا مشرف البيئة فقط. |

`Meta.constraints`: `UniqueConstraint(fields=["participant", "date"], name="unique_weekly_activity_per_day")`.

### `EliteTripAttendance` (تحضير رحلة النخبة) — `participants/models.py`

سجل مستقل للحفظ والإحصاء فقط؛ لا يمثل مصدر نقاط ولا يغيّر أي عملة أو مؤشر
ترشيح قائم.

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="elite_trip_attendances")` | الطالب في بيئة مشرفه المسندة. |
| `date` | `DateField` | تاريخ التحضير المختار. |
| `status` | `CharField(max_length=20, choices=Status.choices, default="absent")` | حالة واحدة متبادلة: `present` (حاضر)، `excused` (معتذر)، `absent` (غائب)، أو `not_nominated` (غير مرشح). |
| `recorded_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, limit_choices_to={"role__in": [GROUP_SUPERVISOR, GENERAL_SUPERVISOR]})` | المشرف العام أو مشرف البيئة الذي حفظ آخر حالة. |
| `created_at` / `updated_at` | `DateTimeField(auto_now_add=True)` / `DateTimeField(auto_now=True)` | وقت إنشاء السجل وآخر حفظ له. |

`Meta.constraints`: `UniqueConstraint(fields=["participant", "date"],
name="unique_elite_trip_attendance_per_day")` — صف واحد فقط لكل طالب وتاريخ؛
إعادة حفظ الكشف تعدّل هذا الصف ولا تنشئ تكرارًا. ويمنع
`CheckConstraint(name="elite_trip_status_is_valid")` أي قيمة حالة خارج
الخيارات الأربع حتى خارج واجهة النموذج. يضيفه المسار المخصص لمشرف البيئة أو
المشرف العام النشط داخل معاملة ذرية، ولا يوجد في `save()` أو signals أي استدعاء لـ
`apply_points_delta` أو كتابة في `PointsLedgerEntry`. نطاق العرض يتبع بيئة
المشارك الحالية، مثل كشوف الحضور القائمة؛ لا يحمل هذا السجل لقطة بيئة تاريخية.
تُقفل صفوف المشاركين بترتيب ثابت قبل الحفظ، فتسلسل الطلبات المتزامنة ويحافظ
على القيد الفريد؛ آخر حفظ مكتمل هو الحالة النهائية و`recorded_by` يمثله.

### `TaskReviewPermission` (تفويض تصحيح المهام) — `participants/models.py`

أنشأته الهجرة `0018_student_notes_and_review_permission`. هو تفويض مستقل
وقابل للسحب؛ لا يمنح إنشاء المهام أو تفعيلها أو توسيع نطاق الطلاب.

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `supervisor` | `OneToOneField(AUTH_USER_MODEL, on_delete=CASCADE, related_name="task_review_permission", limit_choices_to={"role": GROUP_SUPERVISOR})` | صف واحد لكل مشرف بيئة. غياب الصف يعادل عدم التفويض. |
| `enabled` | `BooleanField(default=False)` | يفتح قبول/رفض تسليمات طلاب البيئات المسندة فقط. |
| `granted_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, related_name="task_review_permissions_granted")` | من آخر من غيّر التفويض. |
| `updated_at` | `DateTimeField(auto_now=True)` | وقت آخر تعديل. |

واجهة تغيير هذا النموذج للمشرف العام فقط. يعيد مسار القبول/الرفض فحص الصف
وقفله في كل POST، فلا يكفي أن كان مفعّلًا وقت فتح الصفحة.

### `MeetingNote` (ملاحظة لقاء خاصة) — `participants/models.py`

أنشأته الهجرة `0018_student_notes_and_review_permission`. ليس سجل حضور ولا
سجل نقاط، بل ملاحظة مستقلة يكتبها مشرف البيئة أو المشرف العام فقط.

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="meeting_notes")` | الطالب صاحب الملاحظة. |
| `meeting_date` | `DateField` | تاريخ اللقاء الذي تخصه الملاحظة. |
| `text` | `TextField(max_length=2000)` | النص، بحد خادمي وواجهاتي قدره 2000 حرف. |
| `created_by` / `updated_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True)` | منشئ الملاحظة وآخر من حدّثها. |
| `created_at` / `updated_at` | `DateTimeField(auto_now_add=True)` / `DateTimeField(auto_now=True)` | الطابعان الزمنيان. |

`Meta.ordering = ["-meeting_date", "-updated_at"]` و
`UniqueConstraint(fields=["participant", "meeting_date"],
name="unique_student_meeting_note")`: ملاحظة واحدة لكل طالب في كل تاريخ لقاء.
النص الفارغ في عملية الحفظ يحذف تلك الملاحظة؛ لا يغير أي رصيد أو حضور.

### صيغ تسليم المهام — `SUBMISSION_FORMAT_EXTENSIONS` (`participants/models.py`)

قاموس على مستوى الوحدة يربط **قيمة صيغة ملف** (من `WeeklyTask.FORMAT_CHOICES`)
بامتدادات الملفات
المقبولة لها. يشترك فيه `TaskSubmissionForm.clean()` (التحقق من الامتداد) و
`TaskSubmission.get_submitted_format()` (تصنيف تسليم موجود للعرض) كي لا يتباعدا:

```python
SUBMISSION_FORMAT_EXTENSIONS = {
    "pdf": (".pdf",),
    "image": (".jpg", ".jpeg", ".png"),
    "audio": (".mp3", ".wav", ".m4a"),
    "video": (".mp4", ".mov", ".webm"),
}
```

لا يوجد فيه مدخل لـ `"text"` — التسليم النصي لا ملف له إطلاقًا.

### `WeeklyTask` (مهمة أسبوعية) — `participants/models.py`, كلاس `WeeklyTask`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `title` | `CharField(max_length=200)` | — |
| `description` | `TextField` | — |
| `due_date` | `DateField` | موعد التسليم. |
| `allowed_formats` | `CharField(max_length=50)` | **⚠️ تغيّر جذريًا**: لم يعد اختيار صيغة واحدة عبر `choices=`. الآن **قائمة مفصولة بفواصل** من قيَم `FORMAT_CHOICES` (مثل `"pdf,image"`). عمدًا **ليس** `choices=` (قيمة مجمّعة مثل `"pdf,text"` تفشل مدقّق Django) وعمدًا **ليس** `ManyToManyField` (لا حاجة لجدول ربط منفصل لعدد صغير من القيم النصية الثابتة). مهمة قديمة بقيمة مفردة (مثل `"pdf"` فقط) تبقى صالحة — تُعامَل كقائمة عنصر واحد عبر نفس منطق `split(",")`. الدوال `get_allowed_formats_list()` / `get_allowed_formats_display_list()` تُرجعان القائمة كقيَم/كتسميات عربية. |
| `require_all_formats` | `BooleanField(default=False)` | **جديد في 1.2.0**. يحدّد تأويل `allowed_formats`: `True` = **AND** (على الطالب تقديم كل الصيغ المختارة معًا)، `False` = **OR** (يكفي صيغة واحدة يختارها). يغيّر أيضًا فاصل العرض في `get_allowed_formats_display()` (" و" مقابل " أو "). راجع [`weekly-tasks.md`](weekly-tasks.md). |
| `is_active` | `BooleanField(default=False)` | **جديد في 1.2.0**. المهمة الجديدة تُنشأ **غير نشطة** ولا تظهر لأحد حتى يفعّلها المشرف العام يدويًا (`action=toggle_active`). |
| `created_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True)` | — |
| `created_at` | `DateTimeField(auto_now_add=True)` | — |

`WeeklyTask.FORMAT_CHOICES` — قائمة عادية (وليست `TextChoices`) بالقيَم الخمس
المتاحة اليوم: `pdf` (ملف PDF)، `image` (صورة)، `audio` (مقطع صوتي)،
`video` (مقطع فيديو)، `text` (نص مباشر — لا يتطلب أي ملف).

> **⚠️ أُلغي:** كان هنا كلاس `WeeklyTask.AllowedFormat` (`TextChoices`) بسبع
> قيَم، تشمل قيمتين مركّبتين جاهزتين `image_text` ("صورة + نص") و`pdf_text`
> ("PDF + نص")، ومعه الدالتان `requires_file()` / `requires_text()`. حُذف
> الكلاس والدالتان في 1.2.0 (commit `34da424`) واستُبدلت التركيبات الجاهزة
> بـ`require_all_formats`. **لا توجد هجرة بيانات تحوّل القيَم القديمة** —
> راجع [`weekly-tasks.md`](weekly-tasks.md#7-ما-أُلغي-ومتى) و
> [`known-limitations.md`](known-limitations.md).

`Meta.ordering = ["-created_at"]`. `is_past_due()` = `date.today() > due_date`.

> **⚠️ تصحيح:** كانت نسخة سابقة من هذا الملف تقول إن المهمة "الحالية" **دائمًا
> الأحدث إنشاءً**. هذا **لم يعد صحيحًا** منذ 1.2.0: عدة مهام قد تكون نشطة
> بالتوازي، والمصدر الوحيد لـ"أي المهام مفتوحة" هو
> `WeeklyTask.get_active_tasks()` = `is_active=True` **و** `due_date >= اليوم`،
> مرتَّبة بـ`due_date`. راجع [`weekly-tasks.md`](weekly-tasks.md).

### `TaskSubmission` (تسليم مهمة) — `participants/models.py`, كلاس `TaskSubmission`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `task` | `FK(WeeklyTask, on_delete=CASCADE, related_name="submissions")` | — |
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="task_submissions")` | — |
| `file` | `FileField(upload_to="task_submissions/%Y/%W/", blank=True, null=True)` | اختياري الآن (كان إلزاميًا) — فارغ لتسليم نصي. يُضغط إن كان صورة عبر `save()`. |
| `text_content` | `TextField(blank=True)` | **جديد**. يُستخدم فقط عند اختيار صيغة "نص مباشر". |
| `status` | `CharField(choices=Status.choices, default=PENDING)` | `pending` / `accepted` / `rejected` / `returned` («مُعادة للتعديل»). |
| `is_featured` | `BooleanField(default=False)` | **جديد**. تُفعَّل عند القبول عبر مربع التميز، أو تُضاف/تزال لاحقًا للمقبول بإذن مستقل عبر set_featured — فرق نقطتين فقط (12 بدل10). راجع [`points-system.md`](points-system.md). |
| `points_awarded` | `BooleanField(null=True, default=False)` | علامة المنحة الدائمة: `True` = صُرفت النقاط، `False` = لم تُصرف (الافتراضي للتسليم الجديد)، و`NULL` = حالة تاريخية غير مؤكدة تحتاج قرار `historical_award` صريحًا من المشرف العام/النظام عند القبول. تمنع المنح المتكرر بعد إعادة التسليم. أضافتها الهجرة `0019`. |
| `award_value` | `PositiveSmallIntegerField(null=True, editable=False)` | أضافته0024: قيمة المنحة المحتسبة0/10/12 للمراجعات الجديدة أو التصحيح النهائي الصريح، وNULL للسجل السابق الذي يحتاج تحققًا؛ لا تهيئة تخمينية أو إعادة صرف أثناء الهجرة. |
| `rejection_reason` | `TextField(blank=True)` | **جديد**. يُملأ عند الرفض، ويظهر للمشارك ليفهم سبب الرفض. |
| `revision_note` | `TextField(blank=True)` | أضافته الهجرة `0021`. تُملأ فقط عند `status=returned` من نموذج خادمي إلزامي بحد 2000 حرف؛ تظهر للمشارك أثناء التعديل قبل الموعد وللمراجع كسياق، ولا تغيّر نقاطًا أو الموعد. |
| `reopened_for_resubmission` | `BooleanField(default=False)` | يتيح تسليمًا ثانيًا لمشارك واحد. |
| `submitted_at` | `DateTimeField(auto_now_add=True)` | — |
| `reviewed_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, blank=True, related_name="+")` | — |
| `reviewed_at` | `DateTimeField(null=True, blank=True)` | — |

`Meta.constraints`: `UniqueConstraint(fields=["task", "participant"], name="unique_submission_per_task_per_participant")`.
`Meta.ordering = ["-submitted_at"]`.

`grade_revision_token` خاصية تعيد reviewed_at بصيغةISO كاملة تتضمن الكسور
والمنطقة الزمنية لمنع تبديل تقييم أحدث بنموذج قديم. تعديل العام النهائي
يحدّث `award_value` و`points_awarded` بتطبيق الفرق فقط؛ لا يؤثر على اللقطات.
منذ24نوفمبر تعرض الواجهة التعديل المباشر وset_featured للمقبول بفرق±2،
مع إذن مستقل ونطاق حديث ونسخة. التعديل/التميز لا يعودانPENDING ولا يغيران
العمل والموعد أو إعادة الفتح الإدارية. الإلغاء القديم للتوافق فقط وفق عقده السابق.

### `TaskGradeRevision` — تدقيق تعديل أو إلغاء التقييم

أضافته0024 بلا بيانات افتراضية أو إعادة حساب. يرتبط بالتسليم عبرFK/PROTECT
و`grade_revisions`، ويحفظ old_status/new_status وold_featured/new_featured
وold_award/new_award وreason وrevised_by (SET_NULL) وrevised_at. تكتبه خدمة
`task_grading.py` داخل معاملة لصاحب إذن تعديل التقييم المستقل ضمن نطاقه، ولا يُسجّل في واجهة الأدمن
للتحرير. حماية المرجع تمنع حذف تسليم له أثر تدقيق؛ أرشفة الطالب الحالية
لا تحذف أيًا منهما.
في `cancel_grade` يسجل الحالة السابقة ثم `PENDING` والمنحة السابقة ثم0؛
يحفظ `reason` الكامل سياق المراجعة السابق وملاحظاته قبل تفريغ حقول التسليم.
لا هجرة جديدة: حقل السببTextField والحالات القائمة تدعم سجل الإلغاء نفسه.

طريقة `save()`: تضغط الصورة فقط لرفع جديد (`file._committed is False`) **وعندما
يكون امتداد الملف نفسه امتداد صورة** (`SUBMISSION_FORMAT_EXTENSIONS["image"]) —
وليس بناءً على صيغ المهمة المسموحة، لأن مهمة متعددة الصيغ (مثل `"image,pdf"`)
لا تخبرنا وحدها بنوع هذا الملف تحديدًا.

طريقة `get_submitted_format()`: تُستخدم في القوالب لاختيار عنصر معاينة مناسب
لكل تسليم، بعد أن باتت المهمة تقبل أكثر من صيغة. ترتيب الفحص:

1. **إن وُجد `file`** → تطابق امتداده مع `SUBMISSION_FORMAT_EXTENSIONS`، وتُرجع
   الصيغة المطابقة، أو `""` إن لم يطابق شيئًا معروفًا.
2. وإلا، إن وُجد `text_content` → `"text"`.
3. وإلا → `""`.

> **⚠️ تصحيح:** كانت نسخة سابقة من هذا الملف تصف الترتيب معكوسًا (`text_content`
> أولًا ثم الملف). هذا كان **خطأً فعليًا في الكود** ظهر في الإنتاج وأُصلح في
> 1.2.0 (hotfix `ff10fc2`): مهمة AND تجمع صيغة ملف مع `text` (مثل
> `"image,text"`) تخزّن الاثنين على نفس الصف، فكان النص يغطّي على الملف وتظهر
> الصورة/الـPDF على أنها "نص". **الملف يُفحص أولًا**، لأن زر المعاينة مرتبط
> بالملف.

### `StoreProduct` (منتج) — `participants/models.py`, كلاس `StoreProduct`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `name` | `CharField(max_length=150)` | — |
| `description` | `TextField(blank=True)` | — |
| `image` | `ImageField(upload_to="store_products/", blank=True, null=True)` | يُضغط لرفع جديد. |
| `price` | `PositiveIntegerField` | بالنقاط الشرائية. |
| `stock` | `PositiveIntegerField(default=0)` | الكمية. |

`Meta.ordering = ["name"]`. `is_available()` = `stock > 0`.

### `StoreOrder` (طلب) — `participants/models.py`, كلاس `StoreOrder`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="store_orders")` | — |
| `product` | `FK(StoreProduct, on_delete=PROTECT, related_name="orders")` | **`PROTECT`**: لا يمكن حذف منتج له طلب **قيد التنفيذ أو مكتمل**. طلب مسترجَع لا يمنع الحذف بعد الآن — راجع الملاحظة أدناه. |
| `price_at_order` | `PositiveIntegerField` | لقطة سعر المنتج وقت الطلب — تغيير السعر لاحقًا لا يؤثر على الطلبات القديمة. |
| `status` | `CharField(choices=Status.choices, default=PENDING)` | `pending` / `completed` / `refunded`. |
| `ordered_at` / `completed_at` / `refunded_at` | `DateTimeField` (الأخيران `null=True, blank=True`) | — |

`Meta.ordering = ["-ordered_at"]`.

> **تحديث سلوك الحذف:** `on_delete=PROTECT` يمنع حذف منتج له **أي** طلب مرتبط،
> بصرف النظر عن حالته — هذا سلوك Django الثابت على مستوى قاعدة البيانات ولم
> يتغيّر. لكن `StoreManagementView.post()` (فرع `delete_product`) أصبح الآن
> **يحذف الطلبات المسترجَعة أولًا** ثم المنتج، داخل نفس المعاملة، بشرط ألا
> توجد أي طلبات قيد التنفيذ أو مكتملة — فمنتج طلباته كلها مسترجَعة أصبح قابلًا
> للحذف فعليًا رغم `PROTECT`. راجع [`features.md`](features.md#المتجر).

### `PointsLedgerEntry` (سجل نقاط) — `participants/models.py`, كلاس `PointsLedgerEntry`

> **جديد بالكامل** منذ الإصدار 1.1.0. سجل تدقيق مركزي لكل حركة نقاط تمرّ عبر
> `apply_points_delta`، أيًا كان مصدرها. مشتريات/استرجاعات المتجر **غير مسجّلة
> هنا عمدًا** — فهي حركة عملة منفصلة (`purchase_points` فقط) تُتابَع عبر
> `StoreOrder` نفسه، لا عبر هذا السجل.

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="points_ledger_entries")` | — |
| `points_delta` | `IntegerField` | **موقّع عمدًا** (وليس `PositiveIntegerField`) — تصحيح يخفّض منحة سابقة أو خصم يدوي يجب أن يكون قابلًا للتمثيل كدلتا سالبة. |
| `source` | `CharField(max_length=20, choices=Source.choices)` | مصدر الحركة — انظر أدناه. |
| `description` | `CharField(max_length=255)` | وصف نصي حر (مثل "حضور اللقاء + حضور مبكر" أو سبب النقاط الإضافية). |
| `event_date` | `DateField(null=True, blank=True)` | تاريخ وقوع الحدث، أضافته الهجرة `0020_points_event_date`. يبقى `NULL` في السجلات القديمة ويُعرض «غير مسجل»؛ لا ترحيل عكسيًا من الوصف أو وقت التسجيل. |
| `created_at` | `DateTimeField(auto_now_add=True)` | وقت تسجيل صف الدفتر فعليًا، لا تاريخ وقوع الحدث. |
| `granted_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, related_name="+")` | من نفّذ الإجراء الذي ولّد الحركة. |

كلاس `PointsLedgerEntry.Source` (`TextChoices`): `meeting_attendance` (حضور اللقاء
الأسبوعي)، `quran_circle` (الحلقة القرآنية)، `weekly_task` (المهمة الأسبوعية)،
`weekly_activity` (فعالية الأسبوع)، `extra` (نقاط إضافية).

`Meta.ordering = ["-created_at"]`. راجع [`points-system.md`](points-system.md)
لتفاصيل متى يُكتب كل نوع سجل.

### `PointsResetSnapshot` (لقطة نقاط قبل التصفير) — `participants/models.py`, كلاس `PointsResetSnapshot`

| الحقل | النوع | ملاحظات |
|-------|------|---------|
| `participant` | `FK(Participant, on_delete=CASCADE, related_name="points_snapshots")` | — |
| `points_before_reset` | `PositiveIntegerField` | قيمة `points` لحظة التصفير. |
| `reset_at` | `DateTimeField(auto_now_add=True)` | كل صفوف نفس التصفير تشترك في نفس الطابع الزمني (نفس `bulk_create`). |
| `reset_by` | `FK(AUTH_USER_MODEL, on_delete=SET_NULL, null=True, related_name="+")` | من نفّذ التصفير. |

`Meta.ordering = ["-reset_at", "-points_before_reset"]`. صف واحد لكل مشارك لكل
عملية تصفير. عرض السجل يجمّع "الأحداث" بتقريب `reset_at` إلى الثانية
(`TruncSecond`) — لا يوجد عمود مُعرِّف دفعة منفصل.

---

## الموديلات المسجّلة في واجهة الأدمن (Unfold)

من `participants/admin.py` و`accounts/admin.py` الفعليَّين:

مسجّلة: `User`, `Group`, `Participant`, `WeeklyTask`, `TaskSubmission`,
`StoreProduct`, `WeeklyActivityAttendance` (**جديد التسجيل**), `PointsResetSnapshot`
(الأخير للقراءة فقط: `has_add_permission` و`has_change_permission` يرجعان
`False`).

**غير مسجّلة** في الأدمن: `CircleAttendance`, `MeetingAttendance`,
`EliteTripAttendance`, `StoreOrder`, `PasswordResetRequest`, `PointsLedgerEntry`
(تُدار/تُعرض عبر واجهات التطبيق
المخصصة فقط — مثلًا `PointsLedgerEntry` تُعرض في `PointsLedgerView`، لا في
الأدمن).

### `SupervisorCapability` — الصلاحيات المحددة للمشرف

| الحقل | النوع | المعنى |
|---|---|---|
| `supervisor` | `OneToOneField(AUTH_USER_MODEL, CASCADE, related_name="limited_capabilities")` | صف واحد للمشرف؛ غياب الصف لا يمنح شيئًا. |
| `manage_store` | `BooleanField(default=False)` | إدارة المتجر ومنتجاته وطلباته فقط. |
| `follow_tasks` | `BooleanField(default=False)` | متابعة ومعاينة التسليمات وقبول المعلّق عاديًا/متميزًا أو رفضه، دون إدارة المهمة أو الإعادة أو إلغاء التقييم. |
| `granted_by` | `FK(AUTH_USER_MODEL, SET_NULL, null=True, related_name="+")` | المشرف العام الذي عدّل المنح، أو مدير سحبها ضمن تغيير الحساب. |
| `updated_at` | `DateTimeField(auto_now=True)` | تاريخ آخر تغيير فعلي؛ لا يحدّثه تكرار النتيجة نفسها. |

تُطبّق العلامات للدور `LIMITED_SUPERVISOR` النشط فقط. تغيّر الدور أو إيقاف
الحساب يسحبها دون حذف المستخدم أو كلمات المرور أو إسنادات تدقيق الطلاب؛
إعادة التفعيل لا تعيد المنح. هجرة إضافة choices في accounts وإنشاء هذا
الجدول في participants فقط، بلا تحويل أدوار أو نسخ grants أو إعادة حساب أرصدة
قديمة. تحقق الفاعل والهدف والتأكيد والأقفال في عرض الصلاحيات، والتدقيق في
`LogEntry` وفق إدارة الحسابات القائمة، لا في حقل كلمة المرور أو signals.

منذ توسيع الصلاحية في10 نوفمبر2026، يستعمل التصحيح العلم نفسه والمنح الموجودة؛
`0026_limited_task_grading_label` تغير وصف الحقل فقط بـ`AlterField` ولا تنقل
بيانات أو تعدّل أعلام منح أو أرصدة أو حسابات. الإذن الفعلي يعاد فحصه تحت
قفل حساب المشرف قبل أي قبول أو رفض.

### صلاحيات الطلاب والتقارير — 11 نوفمبر2026

الهجرة`0027_supervisor_student_report_permissions` تضيف
`SupervisorCapability.manage_students` (`BooleanField(default=False)`) ونموذج
`SupervisorReportPermission`: علاقةOneToOne للمشرف باسم`report_permissions`،
وعلما`view_reports` و`prepare_reports` افتراضيهماFalse، و`granted_by` و`updated_at`.
غياب السجل يعني وراثة السلوك السابق، وFalse الصريح منع قابل للتطبيق حتى على
العام؛ الإعداد يتطلب الاطلاع. علم الطلاب للمحدود أو البيئة المفوضين فقط،
بينما إدارة العام/النظام موروثة. علمَا المتجر والمهام يبقيان للمحدود فقط.
لا بيانات تحويل أو سياسات تلقائية أو تعديلUser/أرصدة، والسحب يحفظ سجل المنع.
تفاصيل النطاق والتأكيد في[صلاحيات الطلاب والتقارير](student-report-permissions.md).

## جداول استمارات رحلة النخبة — 16 نوفمبر2026

الهجرة0028تضيف أربع جداول مستقلة، بلا بيانات تحويل أو إعادة احتساب أرصدة/حضور. لا تُسجل فيأدمنDjangoلفتح التواقيع خارج صلاحيات الرحلة. خدماتها[موثقة هنا](elite-trip-consents.md).

### EliteTrip — رحلة ونسخة اعتماد

| الحقول | النوع والمعنى |
|---|---|
| title / location / meeting_point | CharFieldبحد150/250/250؛ الاسم والموقع والتجمع |
| date / time / departure_time / return_time | DateField/TimeFieldاختيارية في المسودة؛ يتطلبها الاعتماد |
| fee | DecimalField8أرقام ومنزلتان،nullable؛ يلزم للاعتماد عند الإظهار فقط، معMinValueValidator0وقيدelite_trip_nonnegative_fee؛ صفر يظهر مجانيًا إذا كانت الرسوم ظاهرة |
| hide_fee | BooleanFieldافتراضيFalse؛ إخفاء خانة الرسوم من الاستمارة مع بقاء المبلغ محفوظًا، ويثبت في لقطة الاعتماد |
| instructions / details | TextFieldبحد3000/5000 |
| scope_group | FKGroupPROTECTnullable؛NULLكل البيئات |
| student_visibility | CharField12بخياريall/selectedوافتراضيall؛ ظهور الحالة للمرشحين وغيرهم داخل النطاق أو للمرشحين فقط |
| require_attachment / attachment_label | BooleanFieldافتراضيFalse وCharField150معblank؛ طلب مرفق واحد عند الموافقةyes فقط وفق عقد12ديسمبر2026، واسم مخصص مطلوب عند التفعيل |
| status / version | draft/approved/closed/cancelled؛نسخةPositiveIntegerافتراضي1وقيدelite_trip_valid_status |
| snapshot / snapshot_sha256 | JSONFieldوبصمة64حرفًا غير قابلين للتحرير؛ ثابتان بعد الاعتماد |
| created_by / approved_by | FKUserSET_NULLلحفظ المرجع إن أزيل الحساب |
| approved_at / created_at / updated_at | وقت الاعتماد وauto_now_addوauto_now؛الترتيب الأحدث ثمpk |

أضافت `0033_elite_trip_visibility_attachments` الحقول الثلاثة وقيد `elite_trip_valid_visibility` لقيمall/selected. تثبت الإعدادات الجديدة فيsnapshotعند الاعتماد، ولا تغير العضوية المجمدة أو المنافسة. الهجرة إضافة فقط بلاRunPython؛ الرحلات القديمة تبقىallوبلا طلب مرفق، ولا تعاد كتابة لقطاتها أو بصماتها.

تضيف `0034_elite_trip_hide_fee` الحقل `hide_fee` فقط بافتراضيFalse وبلاRunPython. تحفظه `TRIP_FIELDS` كقيمة منطقية فيsnapshot؛ اللقطة القديمة التي تفتقده تعني الرسوم ظاهرة، دون الرجوع إلى الحقل الحي أو إعادة كتابة البصمات. لا يغيّر الإخفاء المبلغ أو التحقق من عدم سالبية أي مبلغ مدخل.

### EliteTripNomination — اختيار وعضوية تاريخية

trip وparticipantعلاقتاFKPROTECTباسميnominationsوtrip_nominations؛ unique(trip,participant)باسمelite_trip_unique_nomination. is_selectedBooleanللمسودة، وfrozen_memberBooleanغيرقابل للتحريرلتثبيت أهلية النطاق؛ لا يكفيis_selectedوحده لإتاحة دعوة. reasonحتى250حرفًا. student_name100وgroup_name50وgroup_snapshot_idعددتاريخياختياري ونقاطpoints_snapshotوترتيبrank_snapshotاختياري: لقطة اعتماد لا علاقةبيئة حية. notified_atوقتإتاحةالدعوة،read_atاختياريغيرمستخدملتغييرGET. الفهرسelite_trip_own_invitesعلىparticipant/frozen_member/is_selected. ترتيبgroup_name/rank_snapshot/participant_id.

### GuardianTripConsent — رد ولي محفوظ

nominationOneToOnePROTECTباسمconsent؛ ردواحدلكلدعوة. referenceUUIDفريدافتراضيuuid4وغيرقابل للتحرير. decisionyes/noبحد3،guardian_name100وguardian_relationfather/mother/guardianبحد10،notes1500اختيارية،declaration_acceptedBooleanويُفرضTrueبقيد. signatureBinaryFieldغيرقابل للتحريرPNGخاص، لاImageFieldأوmediaعام. signature_sha256/trip_sha256/content_sha256بصمات64حرفًا. verification_methodثابتaccount_declarationغيرقابل للتحرير؛ لاOTPأوشهادة. submitted_byFKUserSET_NULLبوصفهحسابالطالب،submitted_atauto_now_add. قيودelite_consent_valid_decision/relation/declaration_required/account_declarationتفرضالقيمحتىخارجالنموذج. ترتيبأحدثردثمpk.

تضيف0033 `attachment` مننوعBinaryFieldغيرقابل للتحرير معnull/blankوافتراضيNone، و`attachment_mime` مننوعCharField50 و`attachment_sha256` مننوعCharField64، كلاهماblankوافتراضيه نص فارغ. الملف خاص داخل الرد بحد محفوظ1MiB، لاFileFieldأوmediaأوتخزين عامأوstagingدائمأوجلسة؛ لا يكتب الرد في قاعدة البيانات قبل التأكيد. قد يستخدم محلل رفعDjangoملفًا مؤقتًا خاصًا أثناء الطلب. الصور تُحفظJPEGبعد التطبيع، وPDFيبقى ملفًا محدودًا مفحوصًا. البصمة والنوع يدخلان رمز المراجعة وcontent_sha256عند وجود ملف فقط؛ حساب المحتوى بلا مرفق كما كان، ولا إعادة حفظ للردود السابقة أو مرفق رجعي.

وفق عقد12ديسمبر2026، يفرض النموذج وخدمة إصدار رمز المراجعة شرط المرفق لقرارyes فقط إذا كانتrequire_attachmentفيsnapshotتساويTrue، ويُعاد الشرط تحت الأقفال قبل الحفظ. قرارno يراجع ويؤكد بلا ملف؛ وإن قدم ملفًا اختياريًا في رحلة تطلبه، يبقى مفحوصًا ومربوطًا بالرمز والبصمة ومحفوظًا كالسابق. عند عدم الطلب يرفض أي ملف أو بيانات مرفق إضافية. لا تغيير للحقول أو هجرة جديدة أو إعادة كتابة لقطات وبصمات وردود محفوظة؛ إلزام الملف للقرارين كان عقد11ديسمبر2026. قوائم العام والطالب تؤجلsignature/attachment، ومتابعة البيئةvaluesمحددة لا تختارblobأوmetadataالملف. التنزيل للعام أو الطالب المالك غير الملغى فقط، مع إعادة التفويضفيSQLقبل البايتات؛ [حدود الصيغ والخصوصية](elite-trip-consents.md#المرفق-المطلوب-وحدوده--11-ديسمبر2026).

### EliteTripAudit — أحداث الإدارة والرد

tripFKPROTECTباسمaudit_events،actorFKUserSET_NULL،eventCharField30،dataJSONبمراجعوأعداد/نسخدونالتوقيعأوملاحظةالولي،created_atauto_now_addوترتيبالوقتثمpk. لايكتبأيجدولمنالأربعةفيPointsLedgerEntryأويستدعيapply_points_delta. التعطيلالناعملايحذفالردودواللقطات.

### EliteTripNotification — إشعار حالة خاص بالطالب

تضيف الهجرة `0029` جدولًا مستقلاً دون تحويل بيانات أو ملء إشعارات قديمة. `nomination` علاقة FK بـPROTECT وباسم `notifications`؛ منها يُحصر صاحب الحساب والنطاق المجمد. `kind` أحد `nominated/not_nominated/closed/cancelled` بقيد قيمة صالحة، و`trip_version` النسخة وقت الحدث؛ قيد فريد على الدعوة/النسخة يمنع التكرار. `message` نص ثابت حتى 600 حرف دون ملاحظات أو توقيع، و`created_at` بوقت الخادم، و`read_at` اختياري لا يُضبط إلا بإقرار POST مملوك. الفهرس على الدعوة/القراءة/الوقت، والترتيب الافتراضي الأحدث ثم PK؛ عرض اللوحة يعطي غير المقروء أولوية كي لا تبقى رسالة قديمة خارج حد العرض. لا تسجيل في الأدمن أو ربط بسجل النقاط.

### SupervisorTaskGradePermission — 24 نوفمبر2026

هجرة0030: supervisor OneToOne/CASCADE بrelated_name=task_grade_permission، enabled Boolean/defaultFalse، granted_by FK/SET_NULL nullable بrelated_name=+، وupdated_at auto_now. غياب السجل يرث العام فقط، وFalse منع صريح دائم. البيئة/المحدود يحتاجان True وإذن التصحيح القائم. لا RunPython أو إعادة احتساب أو تسجيل تحرير في الأدمن؛ صفحة صلاحيات رحّال تحرس المنح والسحب ودورة الحياة. انظر [العقد](task-grade-edits.md).

## منحة متابعة الدعم — 8 ديسمبر2026

`SupervisorCapability.manage_support_tickets` هو `BooleanField(default=False)` بوسم«متابعة الدعم الفني»، تضيفه0032 فقط بلاRunPython. لا يرثmanage_store/follow_tasks/manage_students أوالحقولnullable العشرة، ولا ينشئ منحًا أويسجل تغييرهويةأورصيدأومحادثة. للمحدود الممنوح كل التذاكر والردود والحالات والصور؛العاموالبيئةباقيانوفقنطاقهما،والنظاملايرثه. يدخلالحقلضمنالسحبالمؤكدوالتدقيقعندتغييردور/نشاطالحساب،والسياقالمجمعفيcapabilities. سياسةالتقييموجدولTaskGradeRevisionلايتغيرانبنيويًا؛تدعمخدمةالتعديلالنهائيحالةreturnedالقائمةومنحة0وفرقهاالمؤكدوملاحظةاختيارية،دونهجرةإضافيةللتقييم.
