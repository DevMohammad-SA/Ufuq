"""Fresh database checks for independent supervisor capabilities and reports."""

from django.db import transaction
from django.db.models import Q

from accounts.models import Role, User
from .models import SupervisorCapability, SupervisorReportPermission, SupervisorTaskGradePermission


STORE_FIELDS = ("view_store_orders", "manage_store_products", "complete_store_orders", "refund_store_orders")
TASK_FIELDS = ("view_task_submissions", "accept_task_submissions", "reject_task_submissions")
STUDENT_FIELDS = ("add_students", "edit_students", "deactivate_students")
SUPPORT_FIELDS = ("manage_support_tickets",)
GRANULAR_FIELDS = STORE_FIELDS + TASK_FIELDS + STUDENT_FIELDS + SUPPORT_FIELDS
LEGACY_FIELDS = ("manage_store", "follow_tasks", "manage_students")
CAPABILITY_LABELS = {
    name: SupervisorCapability._meta.get_field(name).verbose_name for name in GRANULAR_FIELDS
}


def _authenticated_identity(user):
    return bool(getattr(user, "is_authenticated", False) and getattr(user, "pk", None) is not None)


def capability_value(capability, name):
    """Resolve an override for display/forms; False never falls back to legacy."""
    if capability is None:
        return False
    value = getattr(capability, name)
    if name in SUPPORT_FIELDS:
        return bool(value)
    legacy = "manage_store" if name in STORE_FIELDS else "follow_tasks" if name in TASK_FIELDS else "manage_students"
    return bool(getattr(capability, legacy) if value is None else value)


def capability_q(name):
    """SQL equivalent of nullable override inheritance (also handles missing rows)."""
    if name in SUPPORT_FIELDS:
        return Q(**{"limited_capabilities__" + name: True})
    legacy = "manage_store" if name in STORE_FIELDS else "follow_tasks" if name in TASK_FIELDS else "manage_students"
    prefix = "limited_capabilities__"
    return Q(**{prefix + name: True}) | Q(**{prefix + name + "__isnull": True, prefix + legacy: True})


def _action_q(name):
    result = capability_q(name)
    if name in ("complete_store_orders", "refund_store_orders"):
        result &= capability_q("view_store_orders")
    if name in ("accept_task_submissions", "reject_task_submissions"):
        result &= capability_q("view_task_submissions")
    return result


def _action_users(name):
    if name in SUPPORT_FIELDS:
        return User.objects.filter(is_active=True).filter(
            Q(role__in=(Role.GENERAL_SUPERVISOR, Role.GROUP_SUPERVISOR))
            | Q(role=Role.LIMITED_SUPERVISOR) & capability_q(name)
        )
    inherited = Q(role__in=(Role.GENERAL_SUPERVISOR, Role.SUPERADMIN))
    delegated = Q(role=Role.LIMITED_SUPERVISOR) & _action_q(name)
    if name in STUDENT_FIELDS:
        delegated = Q(role__in=(Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR)) & _action_q(name)
    elif name == "view_store_orders" or name == "view_task_submissions":
        inherited |= Q(role=Role.GROUP_SUPERVISOR)
    elif name in TASK_FIELDS:
        inherited |= Q(role=Role.GROUP_SUPERVISOR, task_review_permission__enabled=True)
    return User.objects.filter(is_active=True).filter(inherited | delegated)


def can_capability(user, name):
    if name not in GRANULAR_FIELDS or not _authenticated_identity(user) or not getattr(user, "is_active", False):
        return False
    return _action_users(name).filter(pk=user.pk, role=getattr(user, "role", None)).exists()


def granular_permissions(user):
    """One fresh display query, never a substitute for locked action checks."""
    permissions = {"can_" + name: False for name in GRANULAR_FIELDS}
    if not _authenticated_identity(user) or not getattr(user, "is_active", False):
        return permissions
    fields = (*GRANULAR_FIELDS, *LEGACY_FIELDS)
    row = User.objects.filter(pk=user.pk, role=getattr(user, "role", None), is_active=True).values(
        "role", "task_review_permission__enabled", *("limited_capabilities__" + name for name in fields),
    ).first()
    if row is None:
        return permissions
    role = row["role"]
    for name in GRANULAR_FIELDS:
        if name in SUPPORT_FIELDS:
            allowed = role in (Role.GENERAL_SUPERVISOR, Role.GROUP_SUPERVISOR) or (
                role == Role.LIMITED_SUPERVISOR and bool(row["limited_capabilities__" + name])
            )
        elif role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN):
            allowed = True
        elif role == Role.GROUP_SUPERVISOR and name in ("view_store_orders", "view_task_submissions"):
            allowed = True
        elif role == Role.GROUP_SUPERVISOR and name in TASK_FIELDS:
            allowed = bool(row["task_review_permission__enabled"])
        elif role == Role.LIMITED_SUPERVISOR or (role == Role.GROUP_SUPERVISOR and name in STUDENT_FIELDS):
            legacy = "manage_store" if name in STORE_FIELDS else "follow_tasks" if name in TASK_FIELDS else "manage_students"
            value = row["limited_capabilities__" + name]
            allowed = bool(row["limited_capabilities__" + legacy] if value is None else value)
        else:
            allowed = False
        permissions["can_" + name] = allowed
    for name, prerequisite in (
        ("complete_store_orders", "view_store_orders"), ("refund_store_orders", "view_store_orders"),
        ("accept_task_submissions", "view_task_submissions"), ("reject_task_submissions", "view_task_submissions"),
    ):
        permissions["can_" + name] &= permissions["can_" + prerequisite]
    return permissions


def can_view_store_orders(user):
    return can_capability(user, "view_store_orders")


def can_manage_store_products(user):
    return can_capability(user, "manage_store_products")


def can_complete_store_orders(user):
    return can_capability(user, "complete_store_orders")


def can_refund_store_orders(user):
    return can_capability(user, "refund_store_orders")


def can_view_task_submissions(user):
    return can_capability(user, "view_task_submissions")


def can_accept_task_submissions(user):
    return can_capability(user, "accept_task_submissions")


def can_reject_task_submissions(user):
    return can_capability(user, "reject_task_submissions")


def can_add_students(user):
    return can_capability(user, "add_students")


def can_edit_students(user):
    return can_capability(user, "edit_students")


def can_deactivate_students(user):
    return can_capability(user, "deactivate_students")


def can_manage_support_tickets(user):
    return can_capability(user, "manage_support_tickets")


def can_manage_store(user):
    """Administrative navigation/entry only; GROUP retains its separate read view."""
    if not _authenticated_identity(user) or not getattr(user, "is_active", False):
        return False
    return User.objects.filter(pk=user.pk, is_active=True).filter(
        Q(role__in=(Role.GENERAL_SUPERVISOR, Role.SUPERADMIN))
        | Q(role=Role.LIMITED_SUPERVISOR) & (
            _action_q("view_store_orders") | _action_q("manage_store_products")
        )
    ).exists()


def can_follow_tasks(user):
    """LIMITED navigation/entry only, not acceptance/rejection/grade authority."""
    if not _authenticated_identity(user) or not getattr(user, "is_active", False):
        return False
    return User.objects.filter(
        pk=user.pk, is_active=True,
    ).filter(Q(role=Role.LIMITED_SUPERVISOR) & capability_q("view_task_submissions")).exists()


def task_grade_edit_users():
    """Independent policy; LIMITED requires viewing plus acceptance OR rejection."""
    return User.objects.filter(is_active=True).filter(
        Q(role=Role.GENERAL_SUPERVISOR) & (
            Q(task_grade_permission__isnull=True) | Q(task_grade_permission__enabled=True)
        )
        | Q(role=Role.GROUP_SUPERVISOR, task_grade_permission__enabled=True,
            task_review_permission__enabled=True)
        | Q(role=Role.LIMITED_SUPERVISOR, task_grade_permission__enabled=True)
        & capability_q("view_task_submissions")
        & (capability_q("accept_task_submissions") | capability_q("reject_task_submissions"))
    )


def can_edit_task_grades(user):
    if not _authenticated_identity(user):
        return False
    return task_grade_edit_users().filter(pk=user.pk, role=getattr(user, "role", None)).exists()


def student_management_role(user):
    """Basic list/scope entry if any student action is authorized, not an action grant."""
    if not _authenticated_identity(user):
        return None
    return User.objects.filter(pk=user.pk, is_active=True).filter(
        Q(role__in=(Role.GENERAL_SUPERVISOR, Role.SUPERADMIN))
        | Q(role__in=(Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR)) & (
            capability_q("add_students") | capability_q("edit_students") | capability_q("deactivate_students")
        )
    ).values_list("role", flat=True).first()


def can_manage_students(user):
    return student_management_role(user) is not None


def current_report_access(user):
    """Resolve role, activity and explicit policy in ONE fresh database read.

    None means legacy inheritance, not an explicit denial. Preparation always
    requires viewing, even for inconsistent rows written outside the form.
    SUPERADMIN retains student reports/PDF but never gains report-center access.
    """
    access = {"role": None, "can_view": False, "can_prepare": False, "can_center": False}
    if not _authenticated_identity(user):
        return access
    row = User.objects.filter(pk=user.pk).values(
        "role", "is_active", "report_permissions__pk",
        "report_permissions__view_reports", "report_permissions__prepare_reports",
    ).first()
    if row is None:
        return access
    role = row["role"]
    access["role"] = role
    if not row["is_active"] or role not in (
        Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR,
        Role.GENERAL_SUPERVISOR, Role.SUPERADMIN,
    ):
        return access
    explicit = row["report_permissions__pk"] is not None
    if explicit:
        view = bool(row["report_permissions__view_reports"])
        prepare = view and bool(row["report_permissions__prepare_reports"])
    else:
        view = prepare = role != Role.LIMITED_SUPERVISOR
    access.update(
        can_view=view, can_prepare=prepare,
        can_center=view and (
            role == Role.GENERAL_SUPERVISOR
            or (explicit and role in (Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR))
        ),
    )
    return access


def can_view_reports(user):
    return current_report_access(user)["can_view"]


def can_prepare_reports(user):
    return current_report_access(user)["can_prepare"]


def can_view_report_center(user):
    return current_report_access(user)["can_center"]


@transaction.atomic
def revoke_capabilities(user, actor):
    """Retain explicit denies and clear both legacy flags and every override."""
    capability = SupervisorCapability.objects.select_for_update().filter(supervisor_id=user.pk).first()
    fields = LEGACY_FIELDS + GRANULAR_FIELDS
    if capability is None or not any(getattr(capability, name) is True for name in fields):
        return False
    for name in fields:
        setattr(capability, name, False)
    capability.granted_by = actor
    capability.save(update_fields=[*fields, "granted_by", "updated_at"])
    return True


@transaction.atomic
def revoke_report_grants(user, actor):
    """Revoke only explicit positives; preserve missing policies and denied rows.

    Lifecycle callers must hold the User lock first, as permission configuration
    does, so a positive grant cannot race a role/activity change. A denial row is
    durable across those changes; no inherited False policy is created here.
    """
    policy = SupervisorReportPermission.objects.select_for_update().filter(
        supervisor_id=user.pk,
    ).first()
    if policy is None or not (policy.view_reports or policy.prepare_reports):
        return False
    policy.view_reports = False
    policy.prepare_reports = False
    policy.granted_by = actor
    policy.save(update_fields=["view_reports", "prepare_reports", "granted_by", "updated_at"])
    return True


@transaction.atomic
def revoke_task_grade_grants(user, actor):
    """Clear existing positive policies only, after the caller's User lock.

    Explicit denials remain durable through role/activity changes. Missing and
    already denied policies are exact no-ops, including audit actor/timestamps.
    """
    policy = SupervisorTaskGradePermission.objects.select_for_update().filter(
        supervisor_id=user.pk,
    ).first()
    if policy is None or not policy.enabled:
        return False
    policy.enabled = False
    policy.granted_by = actor
    policy.save(update_fields=["enabled", "granted_by", "updated_at"])
    return True
