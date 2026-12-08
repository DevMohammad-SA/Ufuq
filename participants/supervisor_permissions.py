"""Independent student/report/grade grants without modifying supervisor accounts."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render

from accounts.models import Role, User
from .management_views import AccountManagementView, locked_users, record_management
from .capabilities import STUDENT_FIELDS
from .models import (
    Participant, SupervisorCapability, SupervisorReportPermission, SupervisorTaskGradePermission,
)
from .supervisor_permission_forms import SupervisorStudentReportsForm


STUDENT_REPORT_SUPERVISOR_ROLES = (
    Role.GENERAL_SUPERVISOR, Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR,
)


def student_report_supervisors():
    # is_staff is historical and is preserved, not a grant of platform powers.
    # Avoid nullable joins here: this queryset is also checked under User locks.
    return User.objects.filter(
        role__in=STUDENT_REPORT_SUPERVISOR_ROLES, is_superuser=False,
    ).exclude(pk__in=Participant.objects.values("user_id"))


def can_configure_student_reports(user):
    return bool(
        getattr(user, "is_authenticated", False) and getattr(user, "pk", None) is not None
        and User.objects.filter(pk=user.pk, role=Role.GENERAL_SUPERVISOR, is_active=True).exists()
    )


class SupervisorStudentReportsView(AccountManagementView):
    template_name = "participants/supervisor_student_reports_form.html"
    http_method_names = ["get", "head", "post", "options"]

    def test_func(self):
        return can_configure_student_reports(self.request.user)

    def target(self, pk):
        if pk == self.request.user.pk:
            raise PermissionDenied("لا يمكن استخدام هذا الإجراء على حسابك أنت")
        return get_object_or_404(student_report_supervisors(), pk=pk)

    def form(self, supervisor, data=None, *, locked=False):
        capabilities = SupervisorCapability.objects
        policies = SupervisorReportPermission.objects
        grade_policies = SupervisorTaskGradePermission.objects
        if locked:
            capabilities = capabilities.select_for_update()
            policies = policies.select_for_update()
            grade_policies = grade_policies.select_for_update()
        capability = capabilities.filter(supervisor_id=supervisor.pk).first()
        policy = policies.filter(supervisor_id=supervisor.pk).first()
        grade_policy = grade_policies.filter(supervisor_id=supervisor.pk).first()
        form = SupervisorStudentReportsForm(
            data, supervisor=supervisor, capability=capability, report_permission=policy,
            task_grade_permission=grade_policy,
        )
        return form, capability, policy, grade_policy

    def show(self, form, supervisor, *, status=200):
        return render(self.request, self.template_name, self.context(
            "supervisors", form=form, supervisor=supervisor,
            is_inactive=not supervisor.is_active,
            can_grant_permissions=supervisor.is_active,
            is_general=supervisor.role == Role.GENERAL_SUPERVISOR,
        ), status=status)

    def get(self, request, pk):
        supervisor = self.target(pk)
        form, _, _, _ = self.form(supervisor)
        return self.show(form, supervisor)

    def post(self, request, pk):
        target = self.target(pk)
        # Exact explicit confirmation precedes all locks and writes. Rebuild
        # the form under the locks below, since the target's role may change.
        if request.POST.getlist("confirm") != ["yes"]:
            form, _, _, _ = self.form(target, request.POST)
            form.is_valid()
            if "confirm" not in form.errors:
                form.add_error("confirm", "أكّد حفظ الصلاحيات أولًا")
            return self.show(form, target, status=400)

        with transaction.atomic():
            actor, supervisor = locked_users(request.user.pk, pk, no_key=True)
            if actor.role != Role.GENERAL_SUPERVISOR or not actor.is_active or actor.pk == supervisor.pk:
                raise PermissionDenied
            get_object_or_404(student_report_supervisors(), pk=supervisor.pk)
            form, capability, policy, grade_policy = self.form(supervisor, request.POST, locked=True)
            if not form.is_valid():
                return self.show(form, supervisor, status=400)

            changed = False
            if supervisor.role in (Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR):
                details = {name: form.cleaned_data[name] for name in STUDENT_FIELDS}
                if capability is None:
                    if any(details.values()):
                        SupervisorCapability.objects.create(supervisor=supervisor, **details, granted_by=actor)
                        changed = True
                else:
                    values = dict(details)
                    if not any(details.values()):
                        values["manage_students"] = False
                    changed_fields = [name for name, value in values.items() if getattr(capability, name) != value]
                    if changed_fields:
                        for name in changed_fields:
                            setattr(capability, name, values[name])
                        capability.granted_by = actor
                        capability.save(update_fields=[*changed_fields, "granted_by", "updated_at"])
                        changed = True

            view_reports = form.cleaned_data["view_reports"]
            prepare_reports = form.cleaned_data["prepare_reports"]
            if policy is None:
                # An explicit False is a real denial, not the model's implicit
                # default or a request to restore legacy inheritance.
                SupervisorReportPermission.objects.create(
                    supervisor=supervisor, view_reports=view_reports,
                    prepare_reports=prepare_reports, granted_by=actor,
                )
                changed = True
            elif (policy.view_reports, policy.prepare_reports) != (view_reports, prepare_reports):
                policy.view_reports = view_reports
                policy.prepare_reports = prepare_reports
                policy.granted_by = actor
                policy.save(update_fields=["view_reports", "prepare_reports", "granted_by", "updated_at"])
                changed = True

            # An old form without the marker and checkbox cannot change this
            # independent policy, create a row or update its audit metadata.
            if form.cleaned_data.get("task_grade_permissions_present") == "yes":
                edit_task_grades = form.cleaned_data["edit_task_grades"]
                if grade_policy is None:
                    SupervisorTaskGradePermission.objects.create(
                        supervisor=supervisor, enabled=edit_task_grades, granted_by=actor,
                    )
                    changed = True
                elif grade_policy.enabled != edit_task_grades:
                    grade_policy.enabled = edit_task_grades
                    grade_policy.granted_by = actor
                    grade_policy.save(update_fields=["enabled", "granted_by", "updated_at"])
                    changed = True

            if changed:
                label = "صلاحيات الطلاب والتقارير"
                if form.cleaned_data.get("task_grade_permissions_present") == "yes":
                    label += " والتقييم"
                record_management(actor, supervisor, label)

        if changed:
            messages.success(request, "تم حفظ صلاحيات الطلاب والتقارير والتقييم دون تغيير الدور أو بيانات الحساب")
        else:
            messages.info(request, "الصلاحيات مطابقة للمحفوظ؛ لم يتغير أي حساب")
        return redirect("participants:supervisor_list")
