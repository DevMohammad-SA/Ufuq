"""Explicit checkbox-only student/report/grade policy; no identity or role fields."""

from django import forms

from accounts.models import Role
from .capabilities import STUDENT_FIELDS, CAPABILITY_LABELS, capability_value
from .models import TaskReviewPermission


class SupervisorStudentReportsForm(forms.Form):
    granular_permissions_present = forms.ChoiceField(
        choices=[("yes", "نموذج الصلاحيات التفصيلية")], widget=forms.HiddenInput, initial="yes",
    )
    view_reports = forms.BooleanField(
        label="الاطلاع على التقارير", required=False,
        widget=forms.CheckboxInput(attrs={"value": "yes"}),
    )
    prepare_reports = forms.BooleanField(
        label="إعداد وتصدير التقارير", required=False,
        widget=forms.CheckboxInput(attrs={"value": "yes"}),
        help_text="إعداد وتصدير التقارير يتطلب إذن الاطلاع عليها.",
    )
    edit_task_grades = forms.BooleanField(
        label="تعديل تقييم المهام والتميز", required=False,
        widget=forms.CheckboxInput(attrs={"value": "yes"}),
        help_text="إذن مستقل؛ يتطلب الاطلاع مع القبول أو الرفض للمحدود، وتفويض التصحيح للبيئة.",
    )
    task_grade_permissions_present = forms.ChoiceField(
        choices=[("yes", "نموذج صلاحية التقييم")], required=False,
        widget=forms.HiddenInput, initial="yes",
    )
    confirm = forms.BooleanField(
        label="أؤكد حفظ صلاحيات الطلاب والتقارير والتقييم لهذا المشرف", required=True,
        widget=forms.CheckboxInput(attrs={"value": "yes"}),
    )

    def __init__(self, *args, supervisor, capability=None, report_permission=None,
                 task_grade_permission=None, **kwargs):
        self.supervisor = supervisor
        self.capability = capability
        inherited = supervisor.role in (Role.GROUP_SUPERVISOR, Role.GENERAL_SUPERVISOR)
        kwargs.setdefault("initial", {
            **{name: supervisor.role == Role.GENERAL_SUPERVISOR or capability_value(capability, name)
               for name in STUDENT_FIELDS},
            "view_reports": report_permission.view_reports if report_permission is not None else inherited,
            "prepare_reports": report_permission.prepare_reports if report_permission is not None else inherited,
            "edit_task_grades": task_grade_permission.enabled if task_grade_permission is not None else (
                supervisor.role == Role.GENERAL_SUPERVISOR
            ),
            "task_grade_permissions_present": "yes", "granular_permissions_present": "yes",
        })
        super().__init__(*args, **kwargs)
        for name in STUDENT_FIELDS:
            self.fields[name] = forms.BooleanField(
                label=CAPABILITY_LABELS[name], required=False,
                widget=forms.CheckboxInput(attrs={"value": "yes"}),
            )
            if supervisor.role == Role.GENERAL_SUPERVISOR:
                self.fields[name].disabled = True
                self.fields[name].initial = True
                self.initial[name] = True
                self.fields[name].help_text = "صلاحية موروثة من دور المشرف العام؛ لا تمنح أو تسحب من هذه الصفحة."
        self.order_fields(["granular_permissions_present", *STUDENT_FIELDS, "view_reports", "prepare_reports",
                           "edit_task_grades", "task_grade_permissions_present", "confirm"])

    def values(self, name):
        if hasattr(self.data, "getlist"):
            return self.data.getlist(name)
        if name in self.data:
            value = self.data[name]
            return value if isinstance(value, list) else [value]
        return []

    def clean(self):
        data = super().clean()
        for name in (*STUDENT_FIELDS, "view_reports", "prepare_reports", "edit_task_grades", "confirm"):
            values = self.values(name)
            if values not in ([], ["yes"]) or (name == "confirm" and values != ["yes"]):
                self.add_error(name, "قيمة غير صحيحة؛ استخدم مربع الاختيار مرة واحدة")
        if self.values("granular_permissions_present") != ["yes"]:
            self.add_error("granular_permissions_present", "حدّث الصفحة قبل حفظ الصلاحيات التفصيلية؛ لم تتغير الصلاحيات")
        marker = self.values("task_grade_permissions_present")
        if marker not in ([], ["yes"]) or ("task_grade_permissions_present" in self.data and marker != ["yes"]):
            self.add_error("task_grade_permissions_present", "علامة نموذج التقييم غير صحيحة؛ حدّث الصفحة")
        if "edit_task_grades" in self.data and marker != ["yes"]:
            self.add_error("task_grade_permissions_present", "حدّث الصفحة قبل حفظ صلاحية تعديل التقييم")
        if data.get("prepare_reports") and not data.get("view_reports"):
            self.add_error("prepare_reports", "إعداد وتصدير التقارير يتطلب إذن الاطلاع عليها")
        if not self.supervisor.is_active and (
            data.get("view_reports") or data.get("prepare_reports") or data.get("edit_task_grades")
            or (self.supervisor.role != Role.GENERAL_SUPERVISOR and any(data.get(name) for name in STUDENT_FIELDS))
        ):
            self.add_error(None, "لا يمكن منح صلاحيات لحساب معطل؛ يمكن سحب الصلاحيات فقط")
        if data.get("edit_task_grades"):
            if self.supervisor.role == Role.GROUP_SUPERVISOR and not TaskReviewPermission.objects.filter(
                supervisor_id=self.supervisor.pk, enabled=True,
            ).exists():
                self.add_error("edit_task_grades", "امنح إذن تصحيح المهام لمشرف البيئة أولًا")
            if self.supervisor.role == Role.LIMITED_SUPERVISOR and not (
                capability_value(self.capability, "view_task_submissions") and (
                    capability_value(self.capability, "accept_task_submissions")
                    or capability_value(self.capability, "reject_task_submissions")
                )
            ):
                self.add_error("edit_task_grades", "امنح الاطلاع على التسليمات مع القبول أو الرفض للمشرف المحدود أولًا")
        return data
