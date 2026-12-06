# المصادقة وكلمات المرور

> مستخرج من `accounts/backends.py`، `accounts/middleware.py`،
> `accounts/forms.py`، `accounts/views.py`، `config/settings.py` (تحقّق
> مباشر من الكود الفعلي). المراجع بصيغة اسم الدالة/الكلاس بدل رقم السطر.

## آلية الدخول المزدوجة — `NationalIDOrUsernameBackend`

في `accounts/backends.py`. مسجّل في `AUTHENTICATION_BACKENDS`
(`config/settings.py`) **قبل** `ModelBackend` الافتراضي (Django يجرّب كل
backend بالترتيب حتى ينجح واحد):

```python
AUTHENTICATION_BACKENDS = [
    "accounts.backends.NationalIDOrUsernameBackend",
    "django.contrib.auth.backends.ModelBackend",
]
```

منطق `authenticate(request, username, password)`:

1. يبحث عن مستخدم بـ `national_id == username`.
2. إن لم يجد، يبحث بـ `username == username`.
3. إن لم يجد أيًا منهما → `None`.
4. إن وجد: يُرجع المستخدم **فقط إذا** `user.check_password(password)` **و**
   `user.is_active`. غير ذلك → `None`.

> **تنبيه:** المشارك يمرّ **بفحص كلمة مرور حقيقي** مثل أي دور آخر. التصميم
> القديم (دخول المشارك برقم الهوية فقط بلا كلمة مرور) **أُلغي نهائيًا** منذ
> commit `9299bfb` ولا يزال كذلك في الكود الحالي. أي توثيق أو تعليق يقول
> "passwordless" **غير صحيح**.

## نظام كلمة مرور المشارك

### كلمة المرور الأولية = رقم الهوية

عند إنشاء أي مشارك، عبر أي من ثلاث طرق:

- **استيراد الإكسل** (طريقة `ParticipantImportView._process_import` في
  `participants/views.py`): `User.objects.create_user(..., password=national_id)`
  ثم `user.must_set_password = True`.
- **إضافة مشارك مفرد** (طريقة `AddParticipantView.form_valid`، **جديدة منذ
  1.1.0** — نموذج `SingleParticipantForm`): نفس النمط بالضبط —
  `password=national_id` ثم `must_set_password = True`.
- **واجهة الأدمن** (طريقة `UserCreationForm.save` في `accounts/forms.py`):
  إذا الدور `PARTICIPANT` وله `national_id` ولم تُدخَل كلمة مرور يدويًا →
  `user.set_password(user.national_id)` + `user.must_set_password = True`.

فكلمة مرور المشارك أول مرة **هي رقم هويته نفسه**، بصرف النظر عن طريقة الإنشاء
الثلاث.

### الإجبار على تعيين كلمة مرور جديدة — `must_set_password` + Middleware

- الحقل `User.must_set_password` (`accounts/models.py`, `BooleanField(default=False)`).
- **`ForcePasswordSetupMiddleware`** (`accounts/middleware.py`) — مُدرج في
  `MIDDLEWARE` **مباشرة بعد** `AuthenticationMiddleware`
  (`config/settings.py`). على **كل طلب**:
  - إذا المستخدم مسجّل دخوله **و** دوره `PARTICIPANT` **و**
    `must_set_password == True` **و** المسار ليس `accounts:set_password` ولا
    `accounts:logout` → إعادة توجيه إجباري إلى `accounts:set_password`.
  - المسارات المستثناة: صفحة تعيين كلمة المرور نفسها (نفس URL لـ GET وPOST)،
    وتسجيل الخروج (كي لا يعلق المستخدم بلا مخرج).
- منذ إضافة التثبيت في8 نوفمبر2026 يُستثنىGET/HEAD فقط للموارد العامة الدقيقة
  `/manifest.webmanifest` و`/service-worker.js` و`/offline/` قبل قراءة المستخدم.
  لا تتضمن حسابًا أوبيانات ولا تقبل نماذج، ولا استثناء بادئة أوتجاوز لتعيين
  كلمة المرور على لوحة المشارك أوالمتجر أوالمهام. التفاصيل في[`pwa.md`](pwa.md).
- **`SetPasswordView`** (`accounts/views.py`):
  - `dispatch()` يعيد التوجيه للوحة المشارك إذا `must_set_password == False`
    (لا داعي للصفحة).
  - `form_valid()`: `set_password(new_password1)` → `must_set_password = False`
    → `save(update_fields=["password", "must_set_password"])` →
    **`update_session_auth_hash()`** (وإلا خرج المستخدم من جلسته فور تغيير
    كلمة المرور).
  - النموذج `SetPasswordForm` (`accounts/forms.py`): حقلان
    `new_password1`/`new_password2` بـ **`min_length=8`** فقط + تحقق تطابق.

## استرجاع كلمة المرور (موافقة المشرف العام)

1. **الطلب** — `ForgotPasswordView` (`accounts/views.py`): زائر مجهول
   يُدخل رقم هوية في `/accounts/forgot-password/`. إن وُجد مستخدم
   `role=PARTICIPANT` بهذا الرقم → يُنشأ `PasswordResetRequest`.
   **رسالة النجاح واحدة دائمًا** ("تم إرسال طلبك...") سواء وُجد المستخدم أو لا
   — إجراء أمني يمنع كشف أرقام الهوية المسجّلة.
2. **العرض** — طريقة `GeneralSupervisorDashboardView.get_context_data`
   (`participants/views.py`): بطاقة "طلبات استرجاع كلمة المرور" تعرض
   `PasswordResetRequest.objects.filter(resolved=False)`.
3. **الموافقة** — طريقة `GeneralSupervisorDashboardView.post()` عند
   `action == "approve_password_reset"`:
   - `user.set_password(user.national_id)` — تُعاد كلمة المرور لرقم الهوية.
   - `user.must_set_password = True` — يُجبَر على تعيين كلمة جديدة عند دخوله
     التالي (نفس آلية أول دخول).
   - يُعلَّم الطلب `resolved=True` مع `resolved_at` و`resolved_by`.

## دخول المشرفين

`SupervisorLoginView` (`accounts/views.py`) يستخدم `AuthenticationForm`
القياسي (اسم مستخدم + كلمة مرور). لا يوجد `must_set_password` للمشرفين.

### إدارة حسابات المشرفين من واجهة رحّال

نموذج `SupervisorManagementForm` في `participants/management_forms.py` هو
مسار مستقل لإضافة مشرف بيئة/عام أو تعديل حسابه من الواجهة المخصصة للمشرف العام
ومشرف النظام:

- عند الإنشاء، كلمة المرور وتأكيدها إلزاميان، متطابقان، ويمران عبر
  `django.contrib.auth.password_validation.validate_password` مع سمات الحساب
  المرشح. عند تعديل حساب آخر هما اختياريان؛ تركهما فارغين لا يغير كلمة المرور.
- عند تعديل الحساب الذاتي وتقديم كلمة مرور جديدة، تُطلب كلمة المرور الحالية
  أيضًا. بعد الحفظ يستدعي الـ View `update_session_auth_hash()` كي تبقى جلسة
  المشرف الحالي صالحة.
- إجراء منح صلاحية المشرف العام لمشرف آخر لا يغير كلمات المرور أو جلسة
  المانح، ولا ينشئ حسابًا جديدًا للهدف. يجلب backend المستخدم ودوره الحالي
  من قاعدة البيانات في الطلب التالي؛ لذلك تعمل صلاحيات العام الجديدة
  في الجلسة الموجودة بعد تحديث الصفحة، دون إعادة تعيين كلمة المرور.
- يتحقق النموذج من اسم الدخول والهوية عبر الحسابين معًا حتى لا يطابق أحدهما
  معرّفًا مستخدمًا في الحقل الآخر. رقم الهوية اختياري للمشرف لكنه، إن قُدّم، من
  10 أرقام وغير مكرر.
- هذه الضوابط القوية تخص نموذج الإدارة الجديد فقط. لا تُعدّل أو تعيد فحص كلمات
  المرور القديمة المخزنة، ولا تغيّر تحقق النماذج الأقدم الموضح في القسم التالي.

**تغيير كلمة المرور الاختياري** — `SupervisorPasswordChangeView`
(`accounts/views.py`, المسار `accounts:change_password`): صفحة يفتحها
المشرف من قسم "الحساب" في قائمة التنقل متى شاء. النموذج `SupervisorPasswordChangeForm`
(`accounts/forms.py`) يتطلب **كلمة المرور الحالية** (طريقة
`clean_current_password` تفحص `self.user.check_password`) + كلمة جديدة
`min_length=8` + تطابق. `form_valid` يستدعي `update_session_auth_hash` بعد
`set_password`.

## مدقّقات كلمة المرور (`AUTH_PASSWORD_VALIDATORS`)

`config/settings.py` يُفعّل المدقّقات الأربعة الافتراضية
(`UserAttributeSimilarityValidator`, `MinimumLengthValidator`,
`CommonPasswordValidator`, `NumericPasswordValidator`).

> **قيد لا يزال قائمًا:** النماذج المخصصة (`SetPasswordForm`،
> `SupervisorPasswordChangeForm`، `UserCreationForm`) **لا تستدعي**
> `django.contrib.auth.password_validation.validate_password`. تفرض فقط
> `min_length=8` على مستوى حقل النموذج. فعمليًا مدقّقات
> `AUTH_PASSWORD_VALIDATORS` (مثل منع كلمة المرور الرقمية بالكامل، أو
> الشائعة) تُطبَّق في المسارات القياسية مثل `createsuperuser` وبعض تدفقات
> أدمن Django، وفي `SupervisorManagementForm` الجديد باستدعاء صريح لـ
> `validate_password`؛ لا يعني ذلك أن النماذج المخصصة الأقدم تغيرت. راجع
> [`known-limitations.md`](known-limitations.md).

## أدوات جلسة إضافية

`ParticipantAuthenticationForm` (`accounts/forms.py`) نسخة معدّلة من
`AuthenticationForm` تُبقي `clean()` يدويًا لرفع رسالة خطأ عامة
(`get_invalid_login_error()`) لا تكشف أي الحقلين كان خاطئًا (رقم الهوية أم
كلمة المرور).

## تغطية الاختبارات

`accounts/tests.py` يحتوي حاليًا اختبارات فعلية (وليست ملفًا فارغًا) تغطي:
تدفق كلمة مرور المشارك الأول (`ParticipantPasswordFlowTests`)، ورفض تسجيل
دخول المشرف بكلمة مرور خاطئة (`SupervisorLoginUnaffectedTests`). الرقم 37 كان
خط أساس موثقًا للإصدار الموسوم 1.2.0 قبل التحديثات غير الموسومة؛ ليس نتيجة
للكود الحالي. راجع
[`docs/README.md`](README.md) والقسم المخصص للاختبارات في `README.md` بجذر
المشروع.

## إيقاف الجلسات ومنع تعارض معرّفات الإدارة

تتحقق `NationalIDOrUsernameBackend.get_user()` من `is_active` أيضًا، لا عند تسجيل دخول جديد فقط. لذلك يصبح الحساب المعطّل غير مصادق في طلبه التالي حتى لو كانت لديه جلسة قديمة من الخلفية المخصصة؛ وهذا ضروري للحذف الناعم في صفحة إدارة المشرفين.

تستخدم عمليات تعديل المشارك وإضافة/تعديل المشرف في `management_views.py` دالة `lock_login_identifiers()` من `management_locking.py` داخل المعاملة وقبل `form.is_valid()`. على PostgreSQL يُكتسب `pg_advisory_xact_lock` للقيم المطبعة بترتيب ثابت؛ القيمة نفسها لها القفل نفسه سواء كانت اسم مستخدم أو رقم هوية. يعاد فحص تعارض العمودين بعد القفل، فتمنع العمليات الإدارية الجديدة من حفظ معرّف متصادم تحت التزامن. تنتهي الأقفال تلقائيًا مع المعاملة، ولا تتطلب جدولًا أو هجرة. هذا عقد خاص بهذه العمليات؛ ليس قيدًا جديدًا على مستوى قاعدة البيانات لكل سكربت قديم أو تعديل مباشر خارجها.

## دخول المشرف بصلاحيات محددة — 10 نوفمبر 2026

يستخدم `limited_supervisor` صفحة دخول المشرفين وكلمة مرور فعلية مثل الأدوار
الأخرى؛ يوجه `SupervisorLoginView` إلى `limited_supervisor_dashboard` بدل
لوحة العام أو كشف البيئة. إنشاءه من إدارة المشرفين يطبّق متطلبات كلمات
المرور والمعرّفات القوية القائمة، ويبدأ بلا منح حتى يحددها العام. إدارة
صلاحياته لا تعيد تعيين كلمة مروره ولا هوية دخوله ولا دور أو جلسة المانح.

لا يعتمد الإذن على علم `is_staff` أو `is_superuser`، ولا تمنح الصلاحيات أعلام
أدمن جديدة؛ إذا حمل هدف قديم مؤهل علامة staff فتبقى امتيازاته السابقة كما هي
وتظل صفحات تعديل بياناته الإدارية محمية. المنح لرحّال فقط، والهدف الأعلى
superuser أو ملف الطالب محظور. حالة الدور والأذونات تُقرأ من قاعدة البيانات
في الطلب اللاحق، فتنعكس المنحة أو السحب على الجلسة القائمة دون تسجيل جديد.
تعطيل الحساب يبقى مبطلًا للمصادقة بالـbackend الحالي، ولا تعيد إعادة التفعيل
الصلاحيات المحددة التي سُحبت. نموذج تغيير كلمة المرور الذاتي يُستخدم كما كان.

## صلاحيات الطلاب والتقارير — 11 نوفمبر2026

صفحة الصلاحيات الجديدة لا تغيّر الدور أو كلمة المرور أوis_staff/is_superuser
أو مجموعات وصلاحياتDjango ولا تفصل جلسة المشرف. تُقرأ الأذونات الحديثة
والنشاط في الطلب التالي ومن جديد بعد قفل الحساب في الكتابات؛ لا يجيز سجل
قديم أو علاقة prefetched عمليةً بعد السحب. تعطيل الطالب يُبقي سجلاته ويوقف
جلساته عبرbackend الحالي؛ الاستعادة ليست ضمن التفويض. تعرض قائمة الإدارة
الأساسية البيانات اللازمة للعمل عندما يُمنع التقرير، بلا أرصدة أو إحصاءات.
راجع[تفويض الطلاب والتقارير](student-report-permissions.md) لسياسة الوراثة
والمنع الصريح حتى على العام كهدف آخر وحفظ الأعمدة والمراجع التاريخية.

## محاكاة الطالب دون تسجيل دخول جديد — طلب4ديسمبر2026

يمكن للمشرف العام النشط معاينة صفحات الطالب للقراءة فقط تحت رابط مستقل؛
لا يُستدعىloginكطالب ولا تتغيرpassword/last_login/must_set_passwordأو جلساته.
تبقى جلسة المدير هي المصادقة الفعلية، ويعاد فحص دوره والهدف في كلGET/HEAD.
نسخة العرض لا تستهلك رسائله أو تستبدل تبويبه الإداري، وتمنع كل كتابة حتى
بطلب ملفق. الطالب الحقيقي الذي يحتاج إعداد كلمة المرور ما زال مجبرًا عليها؛
المعاينة تعرض صفحات ما بعد الإعداد مع تنبيه دون تغيير العلم.
انظر[المحاكاة وحدودها](student-simulation.md).
