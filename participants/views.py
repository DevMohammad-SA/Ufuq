from django.shortcuts import render

# Create your views here.

import datetime

import openpyxl
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Max, Min, ProtectedError, Q
from django.db.models.functions import TruncSecond
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_cache_control
from django.views import View
from django.views.generic import FormView, TemplateView

from accounts.models import PasswordResetRequest, Role, User
from .capabilities import can_view_reports
from .forms import (
    CircleAttendanceForm,
    ExtraPointsForm,
    ParticipantImportForm,
    SingleParticipantForm,
    StoreProductForm,
    TaskReturnForRevisionForm,
    TaskSubmissionForm,
    WeeklyTaskEditForm,
    WeeklyTaskForm,
)
from .models import (
    AcademicStage,
    CircleAttendance,
    EliteTripAttendance,
    Group,
    MeetingAttendance,
    Participant,
    PointsLedgerEntry,
    PointsResetSnapshot,
    StoreOrder,
    StoreProduct,
    TaskSubmission,
    WeeklyActivityAttendance,
    WeeklyTask,
)
from .reporting import PrivateReportResponseMixin

# Official weekly points table values for the Horizon program.
CIRCLE_DAY_POINTS = 3
MEETING_FULL_POINTS = 8
MEETING_EARLY_BONUS_POINTS = 2


# ---------------------------------------------------------------------------
# Shared in-app navbar (app_base.html)
# ---------------------------------------------------------------------------
#
# Every post-login page extends participants/app_base.html, which renders a
# role-aware navbar (horizontal on desktop, fixed bottom bar on mobile) from a
# `navbar_items` context list. This helper builds that list; each view calls it
# with the key of the entry that represents the page currently being shown so
# that entry is highlighted. It carries NO business logic — it only produces
# display data for the template.
#
# Navbar icons are hand-written inline SVG (outline style, stroke=currentColor)
# rather than Unicode emoji, so every OS/browser renders them identically and
# they inherit the surrounding text colour (including the `is-active` state)
# with no extra CSS. The template prints these strings through the `|safe`
# filter. Keep them dependency-free — plain geometric paths only.
ICON_HOME = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/></svg>'
)
ICON_TASKS = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<rect x="5" y="4" width="14" height="17" rx="2"/>'
    '<path d="M9 3h6v3H9z"/><path d="M8.5 11h7"/><path d="M8.5 15h7"/></svg>'
)
ICON_STORE = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M6 8h12l1.2 12H4.8z"/><path d="M9 8V6a3 3 0 0 1 6 0v2"/></svg>'
)
ICON_DATA = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<circle cx="9" cy="8" r="3.2"/><path d="M3.5 20c0-3.3 2.5-5.5 5.5-5.5s5.5 2.2 5.5 5.5"/>'
    '<path d="M16 5.2a3 3 0 0 1 0 5.6"/><path d="M17.5 14.7c2 .9 3.5 2.8 3.5 5.3"/></svg>'
)
ICON_IMPORT = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M12 15V4"/><path d="M7 9l5-5 5 5"/><path d="M5 19h14"/></svg>'
)
ICON_ATTENDANCE = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<rect x="4" y="5" width="16" height="16" rx="2"/><path d="M4 9h16"/>'
    '<path d="M8 3v4"/><path d="M16 3v4"/><path d="M9 14.5l2 2 4-4.5"/></svg>'
)
ICON_LOGOUT = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M14 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h8"/>'
    '<path d="M18 8l4 4-4 4"/><path d="M22 12H10"/></svg>'
)
ICON_ARCHIVE = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<rect x="3" y="4" width="18" height="4" rx="1"/>'
    '<path d="M5 8v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8"/>'
    '<path d="M10 12h4"/></svg>'
)
ICON_CART = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<circle cx="9" cy="20" r="1.5"/><circle cx="18" cy="20" r="1.5"/>'
    '<path d="M3 4h2l2.4 12.2a1 1 0 0 0 1 .8h9.2a1 1 0 0 0 1-.8L21 8H6"/></svg>'
)
ICON_QURAN = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M12 6c-1.8-1.2-4-1.8-6.5-1.8V18C8 18 10.2 18.6 12 20"/>'
    '<path d="M12 6c1.8-1.2 4-1.8 6.5-1.8V18C16 18 13.8 18.6 12 20"/>'
    '<path d="M12 6v14"/></svg>'
)
ICON_ACTIVITY = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M12 3l2.6 5.9 6.4.6-4.8 4.3 1.4 6.3L12 16.9l-5.6 3.2 1.4-6.3-4.8-4.3 6.4-.6z"/></svg>'
)
ICON_LOCK = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<rect x="5" y="11" width="14" height="10" rx="2"/>'
    '<path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>'
)
ICON_EXTRA = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<circle cx="12" cy="12" r="9"/><path d="M12 8v8"/><path d="M8 12h8"/></svg>'
)
ICON_LEDGER = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M6 3h9l3 3v15H6z"/><path d="M15 3v3h3"/>'
    '<path d="M9 12h6"/><path d="M9 16h6"/></svg>'
)
ICON_ADD_PARTICIPANT = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<circle cx="9" cy="8" r="3.2"/><path d="M2.5 20c0-3.3 2.9-5.5 6.5-5.5s6.5 2.2 6.5 5.5"/>'
    '<path d="M18 8v6"/><path d="M15 11h6"/></svg>'
)

ICON_SUPPORT = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" width="20" height="20">'
    '<path d="M4 13v-1a8 8 0 0 1 16 0v1"/><rect x="3" y="12" width="4" height="7" rx="2"/>'
    '<rect x="17" y="12" width="4" height="7" rx="2"/><path d="M19 19c0 2-3 2-7 2"/></svg>'
)


def store_orders_for_user(user):
    """Scope both order tables and badges without trusting request filters."""
    from .access import allowed_groups, operational_role
    role = operational_role(user)
    if role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN):
        return StoreOrder.objects.all()
    if role == Role.LIMITED_SUPERVISOR:
        from .capabilities import can_view_store_orders
        if can_view_store_orders(user):
            return StoreOrder.objects.all()
        return StoreOrder.objects.none()
    if role == Role.GROUP_SUPERVISOR:
        return StoreOrder.objects.filter(participant__group__in=allowed_groups(user, _role=role))
    return StoreOrder.objects.none()




def get_notification_counts(user):
    """
    Badge counts for navbar items, keyed by the same entry `key` used in
    build_navbar() below (not by label — several roles reuse the same
    Arabic label, e.g. "tasks", for different URLs). Everything here is
    derived fresh from current data state on every call. Trip attention combines
    open invitations with durable unread trip events, counting each trip once.
    """
    counts = {}

    if user.role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN):
        # The due date closes participant uploads, not a supervisor's duty to
        # decide a submission that was already received.  Count every pending
        # review, including one whose task expired or was later deactivated.
        counts["tasks"] = TaskSubmission.objects.filter(
            status=TaskSubmission.Status.PENDING,
        ).count()
        counts["store_management"] = StoreOrder.objects.filter(
            status=StoreOrder.Status.PENDING
        ).count()

    elif user.role == Role.GROUP_SUPERVISOR:
        counts["store_management"] = store_orders_for_user(user).filter(
            status=StoreOrder.Status.PENDING
        ).count()

    elif user.role == Role.LIMITED_SUPERVISOR:
        from .capabilities import can_follow_tasks, can_view_store_orders
        if can_follow_tasks(user):
            counts["tasks"] = TaskSubmission.objects.filter(
                participant__user__role=Role.PARTICIPANT,
                status=TaskSubmission.Status.PENDING,
            ).count()
        if can_view_store_orders(user):
            counts["store_management"] = store_orders_for_user(user).filter(
                status=StoreOrder.Status.PENDING,
            ).count()

    elif user.role == Role.PARTICIPANT:
        participant = getattr(user, "participant", None)
        if participant:
            tasks_badge = 0
            submissions_by_task = {
                s.task_id: s
                for s in TaskSubmission.objects.filter(participant=participant)
            }
            for task in WeeklyTask.get_active_tasks():
                submission = submissions_by_task.get(task.id)
                # Each active task can only add up to 1: it is either missing,
                # explicitly reopened, or returned to this participant for a
                # correction before the original deadline.
                if submission is None:
                    tasks_badge += 1
                elif (
                    submission.reopened_for_resubmission
                    or submission.status == TaskSubmission.Status.REVISION_REQUIRED
                ):
                    tasks_badge += 1
            counts["tasks"] = tasks_badge

            cutoff = timezone.now() - datetime.timedelta(hours=24)
            counts["store"] = (
                StoreOrder.objects.filter(participant=participant)
                .filter(
                    Q(status=StoreOrder.Status.COMPLETED, completed_at__gte=cutoff)
                    | Q(status=StoreOrder.Status.REFUNDED, refunded_at__gte=cutoff)
                )
                .count()
            )

            from .trip_notifications import trip_attention_count
            counts["student_trips"] = trip_attention_count(user)

    return counts


# Sidebar/drawer section headings, keyed by the `group` field every
# build_navbar() entry carries. "main" is deliberately label-less: its
# entries render at the top of the sidebar with no heading above them.
# The template groups purely on these fields ({% regroup %}) — it never
# matches on item.label, which caused two production regressions before.
NAV_GROUP_LABELS = {
    "main": "",
    "tasks": "المهام",
    "store": "المتجر",
    "students": "الطلاب",
    "points": "النقاط",
    "account": "الحساب",
}


def build_navbar(user, active_key):
    """
    Entries are (key, label, url_name, icon, group, mobile_primary).

    `group` drives the sidebar/drawer section it lands in (heading text
    comes from NAV_GROUP_LABELS), and `mobile_primary` decides whether the
    entry also appears in the fixed bottom bar on phones. Entries of the
    same group MUST stay adjacent in these lists — {% regroup %} only
    merges consecutive runs.
    """
    counts = get_notification_counts(user)
    from .support import support_nav_state
    support_state = support_nav_state(user) if user.role in (
        Role.PARTICIPANT, Role.GENERAL_SUPERVISOR, Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR,
    ) else {"enabled": False, "count": 0}
    counts["support"] = support_state["count"]
    if user.role == Role.PARTICIPANT:
        # Keep the original three bottom-bar primaries. Trip invitations are
        # a secondary entry in the same label-less main group; the shared shell
        # derives the drawer/menu from mobile_primary, never from link labels.
        entries = [
            ("home", "الرئيسية", "participants:dashboard", ICON_HOME, "main", True),
            (
                "tasks",
                "المهام",
                "participants:task_submission",
                ICON_TASKS,
                "main",
                True,
            ),
            ("store", "المتجر", "participants:store", ICON_STORE, "main", True),
            ("student_trips", "رحلاتي", "participants:student_trips", ICON_ACTIVITY, "main", False),
        ]
    elif user.role == Role.LIMITED_SUPERVISOR:
        from .capabilities import can_follow_tasks, can_manage_store
        entries = [
            ("home", "الرئيسية", "participants:limited_supervisor_dashboard", ICON_HOME, "main", True),
        ]
        if can_follow_tasks(user):
            entries.append((
                "tasks", "متابعة وتصحيح المهام", "participants:weekly_task_review",
                ICON_TASKS, "tasks", True,
            ))
        if can_manage_store(user):
            entries.append((
                "store_management", "إدارة المتجر", "participants:store_management",
                ICON_CART, "store", True,
            ))
        entries.append((
            "change_password", "تغيير كلمة المرور", "accounts:change_password",
            ICON_LOCK, "account", False,
        ))
    elif user.role == Role.GROUP_SUPERVISOR:
        # A group supervisor has no dashboard separate from the attendance
        # roster, so "الرئيسية" and "التحضير" would be the exact same link.
        # Rather than list one URL twice, this is a single "التحضير" entry.
        entries = [
            (
                "attendance",
                "التحضير",
                "participants:supervisor_dashboard",
                ICON_ATTENDANCE,
                "main",
                True,
            ),
            (
                "tasks", "مهام طلاب البيئة", "participants:weekly_task_review",
                ICON_TASKS, "tasks", False,
            ),
            (
                "store_management",
                "طلبات المتجر",
                "participants:store_management",
                ICON_CART,
                "store",
                False,
            ),
            (
                "quran",
                "الحلقة القرآنية",
                "participants:quran_circle_attendance",
                ICON_QURAN,
                "students",
                True,
            ),
            (
                "weekly_activity",
                "فعالية الأسبوع",
                "participants:weekly_activity_attendance",
                ICON_ACTIVITY,
                "students",
                True,
            ),
            *([(
                "elite_trip",
                "تحضير رحلة النخبة",
                "participants:elite_trip_attendance",
                ICON_ACTIVITY,
                "students",
                False,
            )] if user.is_active else []),
            (
                "data",
                "بيانات المشاركين",
                "participants:participants_data",
                ICON_DATA,
                "students",
                False,
            ),
            (
                "points_ledger",
                "سجل النقاط",
                "participants:points_ledger",
                ICON_LEDGER,
                "points",
                False,
            ),
            (
                "change_password",
                "تغيير كلمة المرور",
                "accounts:change_password",
                ICON_LOCK,
                "account",
                False,
            ),
        ]
    else:  # GENERAL_SUPERVISOR / SUPERADMIN
        entries = [
            (
                "home",
                "الرئيسية",
                "participants:general_supervisor_dashboard",
                ICON_HOME,
                "main",
                True,
            ),
            (
                "tasks",
                "المهام",
                "participants:weekly_task_review",
                ICON_TASKS,
                "tasks",
                True,
            ),
            (
                "tasks_archive",
                "أرشيف المهام",
                "participants:tasks_archive",
                ICON_ARCHIVE,
                "tasks",
                False,
            ),
            *([(
                "task_review_permissions", "صلاحيات تصحيح المهام",
                "participants:task_review_permissions", ICON_LOCK, "tasks", False,
            )] if user.role == Role.GENERAL_SUPERVISOR else []),
            (
                "store_management",
                "طلبات المتجر",
                "participants:store_management",
                ICON_CART,
                "store",
                True,
            ),
            (
                "import",
                "الاستيراد",
                "participants:import_participants",
                ICON_IMPORT,
                "students",
                False,
            ),
            (
                "add_participant",
                "إضافة طالب",
                "participants:add_participant",
                ICON_ADD_PARTICIPANT,
                "students",
                False,
            ),
            (
                "attendance", "تحضير اللقاءات", "participants:supervisor_dashboard",
                ICON_ATTENDANCE, "students", False,
            ),
            (
                "quran",
                "الحلقة القرآنية",
                "participants:quran_circle_attendance",
                ICON_QURAN,
                "students",
                False,
            ),
            (
                "weekly_activity",
                "فعالية الأسبوع",
                "participants:weekly_activity_attendance",
                ICON_ACTIVITY,
                "students",
                False,
            ),
            *([(
                "elite_trip",
                "تحضير رحلة النخبة",
                "participants:elite_trip_attendance",
                ICON_ACTIVITY,
                "students",
                False,
            )] if user.role == Role.GENERAL_SUPERVISOR and user.is_active else []),
            (
                "data",
                "بيانات المشاركين",
                "participants:participants_data",
                ICON_DATA,
                "students",
                False,
            ),
            (
                "extra_points",
                "نقاط إضافية",
                "participants:extra_points",
                ICON_EXTRA,
                "points",
                False,
            ),
            (
                "points_ledger",
                "سجل النقاط",
                "participants:points_ledger",
                ICON_LEDGER,
                "points",
                False,
            ),
            (
                "supervisors", "إدارة المشرفين", "participants:supervisor_list",
                ICON_DATA, "account", False,
            ),
            (
                "change_password",
                "تغيير كلمة المرور",
                "accounts:change_password",
                ICON_LOCK,
                "account",
                False,
            ),
        ]

    if support_state["enabled"] and user.role == Role.PARTICIPANT:
        entries.append(("support", "الدعم الفني", "participants:support_list", ICON_SUPPORT, "main", False))

    if user.role != Role.PARTICIPANT:
        from .capabilities import can_manage_students, can_add_students, current_report_access

        report_access = current_report_access(user)
        if not report_access["can_view"]:
            entries = [entry for entry in entries if entry[0] != "data"]
        student_entries = []
        if support_state["enabled"]:
            student_entries.append(("support", "الدعم الفني", "participants:support_list", ICON_SUPPORT, "students", False))
        if can_manage_students(user):
            student_entries.append((
                "student_management", "إدارة الطلاب", "participants:student_management",
                ICON_DATA, "students", False,
            ))
            if can_add_students(user) and not any(entry[0] == "add_participant" for entry in entries):
                student_entries.append((
                    "add_participant", "إضافة طالب", "participants:add_participant",
                    ICON_ADD_PARTICIPANT, "students", False,
                ))
        if report_access["can_view"]:
            if not any(entry[0] == "data" for entry in entries):
                student_entries.append((
                    "data", "بيانات المشاركين", "participants:participants_data",
                    ICON_DATA, "students", False,
                ))
            student_entries.append((
                "student_report", "تقرير الطلاب التفصيلي", "participants:student_report",
                ICON_LEDGER, "students", False,
            ))
        if report_access["can_center"]:
            student_entries.append((
                "report_center", "التقارير", "participants:report_center",
                ICON_LEDGER, "students", False,
            ))
        from .elite_trips import can_manage_elite_trips
        from .elite_trip_followup import can_follow_elite_trips
        general_student_tools = can_manage_elite_trips(user)
        if general_student_tools:
            student_entries.append((
                "elite_trip_list", "ترشيح رحلة النخبة", "participants:elite_trip_list",
                ICON_ACTIVITY, "students", False,
            ))
        elif can_follow_elite_trips(user):
            student_entries.append((
                "elite_trip_list", "استمارات الرحلات", "participants:elite_trip_list",
                ICON_ACTIVITY, "students", False,
            ))
        # Both links require the same fresh active general role; avoid a
        # duplicate navbar query. The simulation dispatcher rechecks itself.
        if general_student_tools:
            student_entries.append((
                "student_simulation_list", "محاكاة حساب طالب", "participants:student_simulation_list",
                ICON_DATA, "students", False,
            ))
        # Insert immediately after the existing students run, or before the
        # next section, so Django's consecutive regroup keeps one heading.
        student_indices = [i for i, entry in enumerate(entries) if entry[4] == "students"]
        insert_at = student_indices[-1] + 1 if student_indices else next(
            (i for i, entry in enumerate(entries) if entry[4] in ("points", "account")),
            len(entries),
        )
        entries[insert_at:insert_at] = student_entries

    return [
        {
            "key": key,
            "label": label,
            "url": reverse(url_name),
            "icon": icon,
            "active": key == active_key,
            "badge_count": counts.get(key, 0),
            "group": group,
            "group_label": NAV_GROUP_LABELS[group],
            "mobile_primary": mobile_primary,
        }
        for key, label, url_name, icon, group, mobile_primary in entries
    ]


def apply_points_delta(participant, points_delta, source, description, granted_by=None, *, event_date=None):
    """
    Applies a points delta to a participant's triple-currency balances,
    following the program's fixed conversion rule: miles = points * 10,
    purchase_points = same as points. Accepts negative deltas (for
    corrections that reduce previously awarded points), but never allows
    any balance to drop below zero — clamped at 0 as a safety floor.

    This is the single choke point for points/miles/purchase_points
    mutation, so every call also writes a PointsLedgerEntry describing why
    the change happened. The store is the one exception: it moves
    purchase_points alone and never calls this function.
    """
    participant.points = max(0, participant.points + points_delta)
    participant.miles = max(0, participant.miles + points_delta * 10)
    participant.purchase_points = max(0, participant.purchase_points + points_delta)
    participant.save(update_fields=["points", "miles", "purchase_points"])

    PointsLedgerEntry.objects.create(
        participant=participant,
        points_delta=points_delta,
        source=source,
        description=description,
        granted_by=granted_by,
        event_date=event_date if event_date is not None else timezone.localdate(),
    )


def circle_attendance_points(attended):
    return CIRCLE_DAY_POINTS if attended else 0


# Quran circle daily points, used by QuranCircleAttendanceView. Kept as a
# separate helper from circle_attendance_points() (which only scores
# attendance) because a circle day now scores attendance AND achievement as
# two independent components.
QURAN_ATTENDANCE_POINTS = 3
QURAN_ACHIEVEMENT_POINTS = 2


def quran_circle_points(attended, achieved):
    return (QURAN_ATTENDANCE_POINTS if attended else 0) + (
        QURAN_ACHIEVEMENT_POINTS if achieved else 0
    )


# Flat points for the weekly activity — a single "attended" flag, unlike the
# Quran circle's separate attendance/achievement dimensions.
WEEKLY_ACTIVITY_POINTS = 10


def meeting_attendance_points(attended, is_early):
    points = 0
    if attended:
        points += MEETING_FULL_POINTS
    if is_early:
        points += MEETING_EARLY_BONUS_POINTS
    return points


class HomeView(TemplateView):
    """
    Public landing page (templates/home.html, DIRS-resolved regardless of
    which app this view lives in). Lives here rather than a project-level
    views module purely because it needs Participant for the real
    participants_count stat.
    """

    template_name = "home.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["participants_count"] = Participant.objects.filter(user__is_active=True).count()
        return context


class ParticipantDashboardView(PrivateReportResponseMixin, LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = "participants/participant_dashboard.html"
    login_url = "accounts:login_participant"

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response["CDN-Cache-Control"] = "no-store"
        response["Cloudflare-CDN-Cache-Control"] = "no-store"
        return response

    def test_func(self):
        return self.request.user.is_active and self.request.user.role == Role.PARTICIPANT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        participant = self.request.user.participant
        context["participant"] = participant

        # Only the program-wide miles comparison is shown on the dashboard;
        # the per-environment miles tab was dropped, so `group_range` is no
        # longer built (it would be an unused extra aggregate query).
        context["program_range"] = self._build_range(
            Participant.objects.filter(user__is_active=True),
            participant,
        )

        # Elite-trip ("رحلة النخبة") indicator: a per-request, never-stored
        # message telling the participant only their distance to / safety
        # margin from the shared nomination cutoff inside their own
        # environment. No other participant's rank, points, or name is
        # exposed — see get_elite_status().
        context["elite_status"] = self.get_elite_status(participant)

        from .competition import build_elite_competition
        context["elite_competition"] = build_elite_competition(participant)

        context["points_ledger"] = participant.points_ledger_entries.filter(points_delta__gt=0)[:50]

        from .elite_trips import student_trip_cards
        from .trip_notifications import notification_context
        context["student_trip_cards"] = student_trip_cards(self.request.user)
        context.update(notification_context(self.request.user))
        context["navbar_items"] = build_navbar(self.request.user, "home")
        return context

    def get_elite_status(self, participant):
        """
        Compute the elite-trip nomination status for `participant` within
        their environment, following آلية_مؤشر_التبشير_برحلة_النخبة.md.

        Returns None when there is no environment or the participant is not
        found in the ranking; otherwise a dict with exactly:
        {"eliteStatus": "qualified"|"not_qualified", "difference": int|None,
         "message": str}. Nothing about other participants is returned.

        Everything is recomputed here on every page load — no value is
        persisted.
        """
        from .competition import ELITE_LIMIT

        if participant.group is None:
            return None

        # Same ordering the rest of the app would use for a ranking:
        # highest points = rank 1. A secondary "-id" would be arbitrary;
        # "id" ascending is a stable, deterministic tie-breaker so two
        # participants on identical points always resolve the same way
        # across repeated requests (the spec does not define tie handling).
        group_ranking = list(
            Participant.objects.filter(group=participant.group, user__is_active=True)
            .order_by("-points", "id")
            .values_list("id", "points")
        )

        participant_index = next(
            (i for i, (pid, _) in enumerate(group_ranking) if pid == participant.id),
            None,
        )
        if participant_index is None:
            return None

        rank = participant_index + 1  # The shared cutoff uses 1-indexed ranks.

        def points_at_rank(target_rank):
            if target_rank < 1 or target_rank > len(group_ranking):
                return None
            return group_ranking[target_rank - 1][1]

        if rank > ELITE_LIMIT:
            cutoff_points = points_at_rank(ELITE_LIMIT)
            if cutoff_points is None:
                return None
            difference = cutoff_points - participant.points
            return {
                "eliteStatus": "not_qualified",
                "difference": difference,
                "message": f"لست ضمن المرشحين لرحلة النخبة حاليًا. فارقك عن خط الترشيح {difference} نقطة؛ اجتهد واحصد المزيد من الأميال.",
            }
        else:
            next_rank_points = points_at_rank(ELITE_LIMIT + 1)
            if next_rank_points is None:
                # There is no participant outside the qualification limit
                # to compare against in this environment.
                return {
                    "eliteStatus": "qualified",
                    "difference": None,
                    "message": "أنت ضمن المرشحين لرحلة النخبة حاليًا. واصل إنجازك!",
                }
            difference = participant.points - next_rank_points
            return {
                "eliteStatus": "qualified",
                "difference": difference,
                "message": f"أنت ضمن المرشحين لرحلة النخبة حاليًا. متقدم عن خط الخروج من الترشيح بـ{difference} نقطة؛ حافظ على تقدّمك.",
            }

    def _build_range(self, queryset, participant):
        aggregates = queryset.aggregate(min_miles=Min("miles"), max_miles=Max("miles"))
        min_miles = aggregates["min_miles"]
        max_miles = aggregates["max_miles"]

        if min_miles is None or max_miles is None:
            return None

        if max_miles == min_miles:
            position_percent = 50
        else:
            position_percent = round(
                (participant.miles - min_miles) / (max_miles - min_miles) * 100
            )

        return {
            "min_miles": min_miles,
            "max_miles": max_miles,
            "position_percent": position_percent,
        }


class SupervisorDashboardView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Weekly-meeting attendance for a whole environment at once.

    One table lists every participant of the supervisor's group with two
    checkbox columns ("early arrival" / "attended"). A date picker at the top
    selects which meeting day is being prepared (defaults to today; any past
    or future date is allowed — no time restriction, per the project owner's
    explicit decision). Changing the date is a plain GET reload; saving is a
    single POST that upserts the whole table in one shot.

    Note on `MeetingAttendance.week_start_date`: the field name is unchanged,
    but this design has no concept of a "week". The date chosen in the UI is
    stored verbatim as `week_start_date` — it is treated purely as "the
    selected meeting date", with no first-day-of-week calculation.
    """

    template_name = "participants/supervisor_dashboard.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import can_access_operational_roster
        return can_access_operational_roster(self.request.user)

    def get_group(self):
        from .access import attendance_group
        return attendance_group(self.request)

    def get_selected_date(self):
        # Defaults to today. The date travels as ?date=YYYY-MM-DD on a GET
        # reload and as a hidden POST field on save, so both are accepted
        # (POST wins when present). Any date parses — past or future — with
        # no restriction, per the explicit decision. A malformed value falls
        # back to today rather than erroring.
        raw = self.request.POST.get("date") or self.request.GET.get("date")
        if raw:
            try:
                return datetime.date.fromisoformat(raw)
            except ValueError:
                pass
        return datetime.date.today()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        group = self.get_group()
        selected_date = self.get_selected_date()

        context["group"] = group
        context["selected_date"] = selected_date

        from .access import allowed_groups, can_view_meeting_notes
        context["all_groups"] = allowed_groups(self.request.user)
        context["show_group_selector"] = (
            self.request.user.role != Role.GROUP_SUPERVISOR
            or context["all_groups"].count() > 1
        )
        context["can_view_notes"] = can_view_meeting_notes(self.request.user)

        if group:
            participants = Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).select_related(
                "user"
            )
            existing_records = {
                record.participant_id: record
                for record in MeetingAttendance.objects.filter(
                    participant__group=group,
                    week_start_date=selected_date,
                )
            }
            notes = {}
            if context["can_view_notes"]:
                from .models import MeetingNote
                notes = dict(MeetingNote.objects.filter(
                    participant__group=group, meeting_date=selected_date,
                ).values_list("participant_id", "text"))
            roster = []
            for participant in participants:
                record = existing_records.get(participant.id)
                roster.append(
                    {
                        "participant": participant,
                        "recorded": record is not None,
                        "attended": record.attended if record else False,
                        "is_early": record.is_early if record else False,
                    }
                )
                if context["can_view_notes"]:
                    roster[-1]["note"] = notes.get(participant.id, "")
            context["roster"] = roster
        else:
            context["roster"] = []

        context["can_view_student_detail"] = can_view_reports(self.request.user)
        context["navbar_items"] = build_navbar(self.request.user, "attendance")
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        patch_cache_control(response, private=True, no_store=True)
        return response

    def save_note(self, participant, selected_date, text):
        from .models import MeetingNote
        if not text:
            MeetingNote.objects.filter(participant=participant, meeting_date=selected_date).delete()
            return
        note, created = MeetingNote.objects.get_or_create(
            participant=participant, meeting_date=selected_date,
            defaults={"text": text, "created_by": self.request.user, "updated_by": self.request.user},
        )
        if not created and note.text != text:
            note.text = text
            note.updated_by = self.request.user
            note.save(update_fields=["text", "updated_by", "updated_at"])

    def post(self, request, *args, **kwargs):
        group = self.get_group()
        selected_date = self.get_selected_date()

        from .attendance_transport import (
            wants_roster_json, selected_roster_ids, roster_error, roster_success,
        )

        if not group:
            if wants_roster_json(request):
                return roster_error(request, "اختر بيئة متاحة قبل حفظ التحضير.")
            # Nothing to save for a supervisor with no environment linked —
            # just re-render the (empty) page.
            return self.get(request, *args, **kwargs)

        # The loop below iterates ONLY over this supervisor's own participant
        # ids and reads POST fields whose names are built from those ids, so
        # a crafted request naming a participant from another environment
        # simply has no effect — it is never looked at.
        participant_ids = set(
            Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).values_list("id", flat=True)
        )
        from .access import can_view_meeting_notes
        may_note = can_view_meeting_notes(request.user)
        if request.POST.get("action") == "save_note":
            if not may_note:
                raise PermissionDenied("الملاحظات متاحة لمشرفي البيئة والمشرف العام فقط.")
            raw_id = request.POST.get("participant_id", "")
            if not raw_id.isdecimal() or int(raw_id) not in participant_ids:
                from django.http import Http404
                raise Http404("طالب غير متاح")
            text = request.POST.get("note_text", "").strip()
            if len(text) > 2000:
                return self.render_to_response(self.get_context_data(
                    note_error="الملاحظة لا يمكن أن تتجاوز 2000 حرف.",
                ), status=400)
            with transaction.atomic():
                participant = get_object_or_404(
                    Participant.objects.select_for_update(of=("self",)).filter(
                        group=group, user__is_active=True, user__role=Role.PARTICIPANT,
                    ), pk=raw_id,
                )
                self.save_note(participant, selected_date, text)
            return redirect(f"{reverse('participants:supervisor_dashboard')}?date={selected_date.isoformat()}&group={group.pk}")

        # Validate before attendance writes. Omitted fields in old clients
        # preserve notes; SUPERADMIN's private note fields are ignored.
        note_values = {}
        if may_note:
            for participant_id in participant_ids:
                key = f"note_{participant_id}"
                if key in request.POST:
                    text = request.POST[key].strip()
                    if len(text) > 2000:
                        return self.render_to_response(self.get_context_data(
                            note_error="الملاحظة لا يمكن أن تتجاوز 2000 حرف.",
                        ), status=400)
                    note_values[participant_id] = text

        try:
            selected_ids = selected_roster_ids(request.POST, participant_ids)
        except ValueError as error:
            return roster_error(request, str(error))
        saved_ids = []
        saved_note_ids = []

        with transaction.atomic():
            for participant_id in sorted(selected_ids | set(note_values)):
                attended = request.POST.get(f"attended_{participant_id}") == "on"
                is_early = request.POST.get(f"early_{participant_id}") == "on"
                participant = Participant.objects.select_for_update(of=("self",)).filter(
                    pk=participant_id, group=group, user__is_active=True,
                    user__role=Role.PARTICIPANT,
                ).first()
                if participant is None:
                    continue  # Archived/reassigned after the initial roster was loaded.

                if participant_id not in selected_ids:
                    self.save_note(participant, selected_date, note_values[participant_id])
                    saved_note_ids.append(participant_id)
                    continue

                existing = MeetingAttendance.objects.filter(
                    participant_id=participant_id,
                    week_start_date=selected_date,
                ).first()

                old_points = (
                    meeting_attendance_points(existing.attended, existing.is_early)
                    if existing
                    else 0
                )
                new_points = meeting_attendance_points(attended, is_early)

                if existing:
                    existing.attended = attended
                    existing.is_early = is_early
                    existing.recorded_by = request.user
                    existing.save()
                else:
                    MeetingAttendance.objects.create(
                        participant_id=participant_id,
                        week_start_date=selected_date,
                        attended=attended,
                        is_early=is_early,
                        recorded_by=request.user,
                    )

                delta = new_points - old_points
                if delta != 0:
                    description_parts = []
                    if attended:
                        description_parts.append("حضور اللقاء")
                    if is_early:
                        description_parts.append("حضور مبكر")
                    description = (
                        " + ".join(description_parts)
                        if description_parts
                        else "تعديل حضور اللقاء"
                    )
                    apply_points_delta(
                        participant,
                        delta,
                        source=PointsLedgerEntry.Source.MEETING_ATTENDANCE,
                        description=description,
                        granted_by=request.user,
                        event_date=selected_date,
                    )
                if participant_id in note_values:
                    self.save_note(participant, selected_date, note_values[participant_id])
                    saved_note_ids.append(participant_id)
                saved_ids.append(participant_id)

        if wants_roster_json(request):
            return roster_success(request, selected_date, group, saved_ids, saved_note_ids)
        messages.success(request, f"تم حفظ تحضير اللقاء بتاريخ {selected_date:%Y/%m/%d} بنجاح.")

        return redirect(
            f"{reverse('participants:supervisor_dashboard')}"
            f"?date={selected_date.isoformat()}&group={group.pk}"
        )


# ---------------------------------------------------------------------------
# Quran circle attendance / achievement (manual entry)
# ---------------------------------------------------------------------------


class QuranCircleAttendanceView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Manual (temporary) interface for recording daily Quran circle
    attendance/achievement — same bulk-roster-with-date-picker pattern as
    SupervisorDashboardView's meeting attendance, but for circle
    attendance/achievement specifically. Available to both GROUP_SUPERVISOR
    (their own group only) and GENERAL_SUPERVISOR/SUPERADMIN (any group,
    selectable).

    Wholly separate from SupervisorDashboardView (weekly gathering) — the two
    share no state and write to different models (CircleAttendance here vs
    MeetingAttendance there).
    """

    template_name = "participants/quran_circle_attendance.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import can_access_operational_roster
        return can_access_operational_roster(self.request.user)

    def get_selected_date(self):
        raw = self.request.POST.get("date") or self.request.GET.get("date")
        if raw:
            try:
                return datetime.date.fromisoformat(raw)
            except ValueError:
                pass
        return datetime.date.today()

    def get_selected_group(self):
        from .access import attendance_group
        return attendance_group(self.request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected_date = self.get_selected_date()
        group = self.get_selected_group()

        context["selected_date"] = selected_date
        context["group"] = group
        context["is_group_locked"] = self.request.user.role == Role.GROUP_SUPERVISOR
        from .access import allowed_groups
        context["all_groups"] = allowed_groups(self.request.user)
        context["show_group_selector"] = (
            not context["is_group_locked"] or context["all_groups"].count() > 1
        )
        context["can_view_student_detail"] = can_view_reports(self.request.user)
        context["navbar_items"] = build_navbar(self.request.user, "quran")

        if group:
            participants = Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).select_related(
                "user"
            )
            existing_records = {
                record.participant_id: record
                for record in CircleAttendance.objects.filter(
                    participant__group=group, date=selected_date
                )
            }
            roster = []
            for participant in participants:
                record = existing_records.get(participant.id)
                roster.append(
                    {
                        "participant": participant,
                        "recorded": record is not None,
                        "attended": record.attended if record else False,
                        "achieved": record.achieved if record else False,
                    }
                )
            context["roster"] = roster
        else:
            context["roster"] = []

        return context

    def post(self, request, *args, **kwargs):
        selected_date = self.get_selected_date()
        group = self.get_selected_group()

        from .attendance_transport import (
            wants_roster_json, selected_roster_ids, roster_error, roster_success,
        )

        if not group:
            if wants_roster_json(request):
                return roster_error(request, "اختر بيئة متاحة قبل حفظ التحضير.")
            return self.get(request, *args, **kwargs)

        # Iterate ONLY over this group's own participant ids and read POST
        # fields built from those ids, so a crafted request naming a
        # participant from another group simply has no effect — exactly the
        # same guard SupervisorDashboardView.post() uses.
        participant_ids = set(
            Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).values_list("id", flat=True)
        )

        try:
            selected_ids = selected_roster_ids(request.POST, participant_ids)
        except ValueError as error:
            return roster_error(request, str(error))
        saved_ids = []

        with transaction.atomic():
            for participant_id in sorted(selected_ids):
                attended = request.POST.get(f"attended_{participant_id}") == "on"
                achieved = request.POST.get(f"achieved_{participant_id}") == "on"
                participant = Participant.objects.select_for_update(of=("self",)).filter(
                    pk=participant_id, group=group, user__is_active=True,
                    user__role=Role.PARTICIPANT,
                ).first()
                if participant is None:
                    continue  # Archived/reassigned after the initial roster was loaded.

                existing = CircleAttendance.objects.filter(
                    participant_id=participant_id, date=selected_date
                ).first()

                old_points = (
                    quran_circle_points(existing.attended, existing.achieved)
                    if existing
                    else 0
                )
                new_points = quran_circle_points(attended, achieved)

                if existing:
                    existing.attended = attended
                    existing.achieved = achieved
                    existing.recorded_by = request.user
                    existing.save()
                else:
                    CircleAttendance.objects.create(
                        participant_id=participant_id,
                        date=selected_date,
                        attended=attended,
                        achieved=achieved,
                        recorded_by=request.user,
                    )

                delta = new_points - old_points
                if delta != 0:
                    description_parts = []
                    if attended:
                        description_parts.append("حضور الحلقة")
                    if achieved:
                        description_parts.append("إنجاز الحلقة")
                    description = (
                        " + ".join(description_parts)
                        if description_parts
                        else "تعديل حضور الحلقة"
                    )
                    apply_points_delta(
                        participant,
                        delta,
                        source=PointsLedgerEntry.Source.QURAN_CIRCLE,
                        description=description,
                        granted_by=request.user,
                        event_date=selected_date,
                    )

                saved_ids.append(participant_id)

        if wants_roster_json(request):
            return roster_success(request, selected_date, group, saved_ids)
        messages.success(request, f"تم حفظ تحضير الحلقة بتاريخ {selected_date:%Y/%m/%d} بنجاح.")

        redirect_url = (
            f"{reverse('participants:quran_circle_attendance')}"
            f"?date={selected_date.isoformat()}&group={group.id}"
        )
        return redirect(redirect_url)


class WeeklyActivityAttendanceView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Manual interface for recording the weekly activity's attendance — same
    bulk-roster-with-date-picker pattern as QuranCircleAttendanceView, but a
    single flat "attended" flag (10 points) instead of separate
    attendance/achievement dimensions. Available to both GROUP_SUPERVISOR
    (their own group only) and GENERAL_SUPERVISOR/SUPERADMIN (any group,
    selectable).
    """

    template_name = "participants/weekly_activity_attendance.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import can_access_operational_roster
        return can_access_operational_roster(self.request.user)

    def get_selected_date(self):
        raw = self.request.POST.get("date") or self.request.GET.get("date")
        if raw:
            try:
                return datetime.date.fromisoformat(raw)
            except ValueError:
                pass
        return datetime.date.today()

    def get_selected_group(self):
        from .access import attendance_group
        return attendance_group(self.request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected_date = self.get_selected_date()
        group = self.get_selected_group()

        context["selected_date"] = selected_date
        context["group"] = group
        from .access import allowed_groups
        context["all_groups"] = allowed_groups(self.request.user)
        context["is_group_locked"] = (
            self.request.user.role == Role.GROUP_SUPERVISOR
            and context["all_groups"].count() <= 1
        )
        context["can_view_student_detail"] = can_view_reports(self.request.user)
        context["navbar_items"] = build_navbar(self.request.user, "weekly_activity")

        if group:
            participants = Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).select_related(
                "user"
            )
            existing_records = {
                record.participant_id: record
                for record in WeeklyActivityAttendance.objects.filter(
                    participant__group=group, date=selected_date
                )
            }
            roster = []
            for participant in participants:
                record = existing_records.get(participant.id)
                roster.append(
                    {
                        "participant": participant,
                        "recorded": record is not None,
                        "attended": record.attended if record else False,
                    }
                )
            context["roster"] = roster
        else:
            context["roster"] = []

        return context

    def post(self, request, *args, **kwargs):
        selected_date = self.get_selected_date()
        group = self.get_selected_group()

        from .attendance_transport import (
            wants_roster_json, selected_roster_ids, roster_error, roster_success,
        )

        if not group:
            if wants_roster_json(request):
                return roster_error(request, "اختر بيئة متاحة قبل حفظ التحضير.")
            return self.get(request, *args, **kwargs)

        # Iterate ONLY over this group's own participant ids and read POST
        # fields built from those ids, so a crafted request naming a
        # participant from another group simply has no effect — same guard
        # QuranCircleAttendanceView.post() uses.
        participant_ids = set(
            Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).values_list("id", flat=True)
        )

        try:
            selected_ids = selected_roster_ids(request.POST, participant_ids)
        except ValueError as error:
            return roster_error(request, str(error))
        saved_ids = []

        with transaction.atomic():
            for participant_id in sorted(selected_ids):
                attended = request.POST.get(f"attended_{participant_id}") == "on"
                participant = Participant.objects.select_for_update(of=("self",)).filter(
                    pk=participant_id, group=group, user__is_active=True,
                    user__role=Role.PARTICIPANT,
                ).first()
                if participant is None:
                    continue  # Archived/reassigned after the initial roster was loaded.

                existing = WeeklyActivityAttendance.objects.filter(
                    participant_id=participant_id, date=selected_date
                ).first()

                old_points = WEEKLY_ACTIVITY_POINTS if (existing and existing.attended) else 0
                new_points = WEEKLY_ACTIVITY_POINTS if attended else 0

                if existing:
                    existing.attended = attended
                    existing.recorded_by = request.user
                    existing.save()
                else:
                    WeeklyActivityAttendance.objects.create(
                        participant_id=participant_id,
                        date=selected_date,
                        attended=attended,
                        recorded_by=request.user,
                    )

                delta = new_points - old_points
                if delta != 0:
                    apply_points_delta(
                        participant,
                        delta,
                        source=PointsLedgerEntry.Source.WEEKLY_ACTIVITY,
                        description="فعالية الأسبوع" if attended else "تعديل فعالية الأسبوع",
                        granted_by=request.user,
                        event_date=selected_date,
                    )

                saved_ids.append(participant_id)

        if wants_roster_json(request):
            return roster_success(request, selected_date, group, saved_ids)
        messages.success(request, f"تم حفظ تحضير فعالية الأسبوع بتاريخ {selected_date:%Y/%m/%d} بنجاح.")

        redirect_url = (
            f"{reverse('participants:weekly_activity_attendance')}"
            f"?date={selected_date.isoformat()}&group={group.id}"
        )
        return redirect(redirect_url)


class EliteTripAttendanceView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """Data-only elite-trip preparation for active group/general supervisors."""

    template_name = "participants/elite_trip_attendance.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import can_prepare_elite_trip
        return can_prepare_elite_trip(self.request.user)

    @staticmethod
    def parse_selected_date(raw):
        if not raw:
            return None
        try:
            return datetime.date.fromisoformat(raw)
        except ValueError:
            return None

    def get_selected_date(self):
        raw = self.request.POST.get("date") or self.request.GET.get("date")
        return self.parse_selected_date(raw) or datetime.date.today()

    def get_selected_group(self):
        from .access import attendance_group
        return attendance_group(self.request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected_date = self.get_selected_date()
        group = self.get_selected_group()
        from .access import allowed_groups

        context["selected_date"] = selected_date
        context["group"] = group
        context["all_groups"] = allowed_groups(self.request.user)
        context["show_group_selector"] = context["all_groups"].count() > 1
        context["is_group_supervisor"] = (
            self.request.user.role == Role.GROUP_SUPERVISOR
        )
        context["status_choices"] = EliteTripAttendance.Status.choices
        context["can_view_student_detail"] = can_view_reports(self.request.user)
        context["navbar_items"] = build_navbar(self.request.user, "elite_trip")
        context["statistics"] = {
            "total": 0,
            "recorded": 0,
            "present": 0,
            "excused": 0,
            "absent": 0,
            "not_nominated": 0,
        }

        if not group:
            context["roster"] = []
            return context

        participants = list(
            Participant.objects.filter(
                group=group,
                user__is_active=True,
                user__role=Role.PARTICIPANT,
            ).select_related("user")
        )
        existing_records = {
            record.participant_id: record
            for record in EliteTripAttendance.objects.filter(
                participant_id__in=[participant.id for participant in participants],
                date=selected_date,
            )
        }
        status_counts = {
            value: 0 for value, _label in EliteTripAttendance.Status.choices
        }
        for record in existing_records.values():
            if record.status in status_counts:
                status_counts[record.status] += 1
        context["statistics"] = {
            "total": len(participants),
            "recorded": len(existing_records),
            **status_counts,
        }
        context["roster"] = [
            {
                "participant": participant,
                        "recorded": participant.id in existing_records,
                # The recorded flag distinguishes an untouched row from saved absence.
                # Statistics only count database records.
                "status": existing_records.get(participant.id).status
                if participant.id in existing_records
                else EliteTripAttendance.Status.ABSENT,
            }
            for participant in participants
        ]
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        patch_cache_control(response, private=True, no_store=True)
        return response

    def post(self, request, *args, **kwargs):
        selected_date = self.parse_selected_date(request.POST.get("date"))
        if selected_date is None:
            return self.render_to_response(
                self.get_context_data(
                    attendance_error="أدخل تاريخ تحضير صحيحًا قبل الحفظ."
                ),
                status=400,
            )
        group = self.get_selected_group()
        from .attendance_transport import (
            wants_roster_json, selected_roster_ids, roster_error, roster_success,
        )

        if not group:
            if wants_roster_json(request):
                return roster_error(request, "اختر بيئة متاحة قبل حفظ التحضير.")
            return self.get(request, *args, **kwargs)

        participant_ids = set(
            Participant.objects.filter(
                group=group,
                user__is_active=True,
                user__role=Role.PARTICIPANT,
            ).values_list("id", flat=True)
        )
        try:
            selected_ids = selected_roster_ids(request.POST, participant_ids)
        except ValueError as error:
            return roster_error(request, str(error))
        saved_ids = []

        valid_statuses = {
            value for value, _label in EliteTripAttendance.Status.choices
        }
        requested_statuses = {}
        for participant_id in selected_ids:
            values = request.POST.getlist(f"status_{participant_id}")
            if not values:
                requested_statuses[participant_id] = (
                    None if "partial_roster" in request.POST
                    else EliteTripAttendance.Status.ABSENT
                )
            elif len(values) == 1 and values[0] in valid_statuses:
                requested_statuses[participant_id] = values[0]
            else:
                requested_statuses[participant_id] = None
        if any(status not in valid_statuses for status in requested_statuses.values()):
            return self.render_to_response(
                self.get_context_data(
                    attendance_error="حالة التحضير غير صالحة. حدّث الصفحة واختر إحدى الحالات المتاحة."
                ),
                status=400,
            )

        # Lock each active participant first. This serializes competing saves for
        # the same student/date before the unique constraint is reached.
        with transaction.atomic():
            for participant_id in sorted(selected_ids):
                participant = Participant.objects.select_for_update(of=("self",)).filter(
                    pk=participant_id,
                    group=group,
                    user__is_active=True,
                    user__role=Role.PARTICIPANT,
                ).first()
                if participant is None:
                    continue

                record = EliteTripAttendance.objects.select_for_update().filter(
                    participant_id=participant.id,
                    date=selected_date,
                ).first()
                if record:
                    record.status = requested_statuses[participant_id]
                    record.recorded_by = request.user
                    record.save(update_fields=["status", "recorded_by"])
                else:
                    EliteTripAttendance.objects.create(
                        participant=participant,
                        date=selected_date,
                        status=requested_statuses[participant_id],
                        recorded_by=request.user,
                    )

                saved_ids.append(participant_id)

        if wants_roster_json(request):
            return roster_success(request, selected_date, group, saved_ids)

        # Deliberately no apply_points_delta call and no PointsLedgerEntry write.
        messages.success(
            request,
            f"تم حفظ تحضير رحلة النخبة بتاريخ {selected_date:%Y/%m/%d} بنجاح.",
        )
        return redirect(
            f"{reverse('participants:elite_trip_attendance')}"
            f"?date={selected_date.isoformat()}&group={group.pk}"
        )


# ---------------------------------------------------------------------------
# Bulk participant import (Excel)
# ---------------------------------------------------------------------------

# Maps the Arabic display label used in the Excel template's "المرحلة الدراسية"
# column to AcademicStage's internal value. Verified against
# AcademicStage.choices in participants/models.py — matches exactly, no
# correction needed.
ACADEMIC_STAGE_LABEL_TO_VALUE = {
    "خامس ابتدائي": "grade_5",
    "سادس ابتدائي": "grade_6",
    "أول متوسط": "grade_7",
    "ثاني متوسط": "grade_8",
    "ثالث متوسط": "grade_9",
}

# The import template ships with a frozen sheet name and a fixed column order.
IMPORT_SHEET_NAME = "المشاركون"
# Row 1 = headers, row 2 = the italic example row (always skipped regardless of
# its content), so real data begins at row 3.
IMPORT_FIRST_DATA_ROW = 3


def _cell_text(value):
    """
    Normalise a raw openpyxl cell value to a stripped string.

    Excel commonly stores digit strings (national ids, phone numbers) as
    numbers, which openpyxl hands back as int/float — turn an integer-valued
    float like 1234567890.0 into "1234567890" rather than "1234567890.0".
    Returns "" for a blank cell.
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


class ParticipantImportView(LoginRequiredMixin, UserPassesTestMixin, FormView):
    template_name = "participants/import_participants.html"
    form_class = ParticipantImportForm

    def test_func(self):
        # Same access pattern as SupervisorDashboardView.test_func, but this
        # page is open to BOTH general supervisors and superadmins.
        return self.request.user.role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navbar_items"] = build_navbar(self.request.user, "import")
        return context

    def form_valid(self, form):
        result = self._process_import(form.cleaned_data["excel_file"])
        context = self.get_context_data(form=form)
        context["import_result"] = result
        return self.render_to_response(context)

    def _process_import(self, excel_file):
        try:
            workbook = openpyxl.load_workbook(excel_file, data_only=True)
        except Exception:
            return {"error": "تعذّرت قراءة الملف. تأكد أنه ملف إكسل صالح بصيغة xlsx."}

        if IMPORT_SHEET_NAME not in workbook.sheetnames:
            return {"error": f'الملف لا يحتوي على ورقة باسم "{IMPORT_SHEET_NAME}".'}

        sheet = workbook[IMPORT_SHEET_NAME]

        created_count = 0
        rejected_rows = []

        for row_number in range(IMPORT_FIRST_DATA_ROW, sheet.max_row + 1):
            raw = [sheet.cell(row=row_number, column=c).value for c in range(1, 7)]

            # Skip fully empty rows (common trailing rows in a spreadsheet).
            if not any(v not in (None, "") for v in raw):
                continue

            full_name = _cell_text(raw[0])
            national_id = _cell_text(raw[1])
            group_name = _cell_text(raw[2])
            stage_label = _cell_text(raw[3])
            phone = _cell_text(raw[4])
            guardian_phone = _cell_text(raw[5])

            error = self._validate_row(full_name, national_id, stage_label)
            if error:
                rejected_rows.append({"row": row_number, "reason": error})
                continue

            group = None
            if group_name:
                # Exact match on Group.name (the unique name field). A missing
                # environment rejects the row — environments are never created
                # automatically.
                group = Group.objects.filter(name=group_name).first()
                if group is None:
                    rejected_rows.append(
                        {
                            "row": row_number,
                            "reason": f'البيئة "{group_name}" غير موجودة بالنظام',
                        }
                    )
                    continue

            academic_stage_value = ACADEMIC_STAGE_LABEL_TO_VALUE[stage_label]

            try:
                with transaction.atomic():
                    # A new participant's initial password is their own
                    # national_id (create_user hashes it via set_password);
                    # must_set_password forces them to change it on first
                    # login. Mirrors UserCreationForm.save() exactly.
                    user = User.objects.create_user(
                        national_id=national_id,
                        full_name=full_name,
                        role=Role.PARTICIPANT,
                        password=national_id,
                    )
                    user.must_set_password = True
                    user.save(update_fields=["must_set_password"])
                    Participant.objects.create(
                        user=user,
                        group=group,
                        academic_stage=academic_stage_value,
                        phone=phone,
                        guardian_phone=guardian_phone,
                    )
            except IntegrityError:
                # A duplicate national id that slipped past the exists() check
                # — a second occurrence of the same id later in this same file,
                # or a concurrent import of it.
                rejected_rows.append(
                    {
                        "row": row_number,
                        "reason": "رقم الهوية مسجّل مسبقًا في النظام",
                    }
                )
                continue

            created_count += 1

        return {"created_count": created_count, "rejected_rows": rejected_rows}

    def _validate_row(self, full_name, national_id, stage_label):
        if not full_name:
            return "الاسم الكامل مطلوب"

        if not national_id:
            return "رقم الهوية / الإقامة مطلوب"

        if len(national_id) != 10 or not national_id.isdigit():
            return "رقم الهوية / الإقامة يجب أن يتكون من 10 أرقام"

        if User.objects.filter(national_id=national_id).exists():
            return "رقم الهوية مسجّل مسبقًا في النظام"

        if not stage_label:
            return "المرحلة الدراسية مطلوبة"

        if stage_label not in ACADEMIC_STAGE_LABEL_TO_VALUE:
            return "المرحلة الدراسية غير معروفة"

        return None


class AddParticipantView(LoginRequiredMixin, UserPassesTestMixin, FormView):
    template_name = "participants/add_participant.html"
    form_class = SingleParticipantForm

    def get_login_url(self):
        return reverse("accounts:login_supervisor")

    def test_func(self):
        from .capabilities import can_add_students
        return can_add_students(self.request.user)

    def get_form_kwargs(self):
        from .student_management import student_management_groups
        kwargs = super().get_form_kwargs()
        kwargs["group_queryset"] = student_management_groups(self.request.user)
        kwargs["lock_group"] = None
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navbar_items"] = build_navbar(self.request.user, "home")
        return context

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        from .capabilities import can_add_students
        actor = User.objects.select_for_update(no_key=True).filter(pk=request.user.pk).first()
        if actor is None or actor.role != request.user.role or not can_add_students(actor):
            raise PermissionDenied
        request.user = actor
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        from .management_locking import lock_login_identifiers
        from .management_views import record_management
        from .student_management import student_management_groups

        group = form.cleaned_data["group"]
        if not student_management_groups(self.request.user).filter(pk=group.pk).exists():
            raise PermissionDenied
        try:
            with transaction.atomic():
                lock_login_identifiers(form.cleaned_data)
                user = User.objects.create_user(
                    national_id=form.cleaned_data["national_id"],
                    full_name=form.cleaned_data["full_name"],
                    role=Role.PARTICIPANT,
                    password=form.cleaned_data["national_id"],
                )
                user.must_set_password = True
                user.save(update_fields=["must_set_password"])
                participant = Participant.objects.create(
                    user=user, group=group,
                    academic_stage=form.cleaned_data["academic_stage"],
                    phone=form.cleaned_data.get("phone", ""),
                    guardian_phone=form.cleaned_data.get("guardian_phone", ""),
                )
                record_management(self.request.user, participant, "إضافة طالب")
        except IntegrityError:
            form.add_error("national_id", "تعذر الحفظ؛ تحقق من عدم استخدام رقم الهوية لحساب آخر.")
            return self.form_invalid(form)
        messages.success(self.request, f"تمت إضافة {form.cleaned_data['full_name']} بنجاح")
        return redirect("participants:add_participant")


# ---------------------------------------------------------------------------
# General supervisor dashboard
# ---------------------------------------------------------------------------


class GeneralSupervisorDashboardView(
    LoginRequiredMixin, UserPassesTestMixin, TemplateView
):
    template_name = "participants/general_supervisor_dashboard.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .capabilities import student_management_role
        return student_management_role(self.request.user) in (
            Role.GENERAL_SUPERVISOR, Role.SUPERADMIN,
        )

    def get_context_data(self, **kwargs):
        from .capabilities import current_report_access
        context = super().get_context_data(**kwargs)
        report_access = current_report_access(self.request.user)
        if not self.test_func():
            raise PermissionDenied
        context["navbar_items"] = build_navbar(self.request.user, "home")
        context["can_compare_groups"] = report_access["can_center"]
        context["can_view_reports"] = report_access["can_view"]
        from .elite_trips import can_manage_elite_trips
        context["can_manage_elite_trips"] = can_manage_elite_trips(self.request.user)
        if not report_access["can_view"]:
            # Basic operational counters remain part of the general role;
            # no group/points/status breakdown or chart dataset is queried.
            context["charts_data"] = {}
            context["kpi_total_participants"] = Participant.objects.filter(user__is_active=True).count()
            context["kpi_open_tasks"] = TaskSubmission.objects.filter(status=TaskSubmission.Status.PENDING).count()
            context["kpi_pending_orders"] = StoreOrder.objects.filter(status=StoreOrder.Status.PENDING).count()
            context["pending_password_resets"] = PasswordResetRequest.objects.filter(
                resolved=False,
            ).select_related("user")
            return context

        # ----------------------------------------------------------------
        # Overview charts. Every series below is derived from existing
        # models with one aggregate query each (no per-row Python loops);
        # the whole bundle is handed to the template as a single dict and
        # rendered via {{ ...|json_script }} so the browser gets valid,
        # XSS-safe JSON (group names are user-entered — a raw |safe on a
        # Python list repr would neither be valid JSON nor script-safe).
        # ----------------------------------------------------------------

        # Chart 1: participant count per group.
        # Group.participants -> Participant.group has related_name="participants"
        # (participants/models.py: Participant.group ForeignKey).
        group_counts = list(
            Group.objects.annotate(participant_count=Count(
                "participants", filter=Q(participants__user__is_active=True),
            ))
            .order_by("name")
            .values_list("name", "participant_count")
        )

        # Chart 3: average points per group (same reverse relation).
        group_avg_points = list(
            Group.objects.annotate(avg_points=Avg(
                "participants__points", filter=Q(participants__user__is_active=True),
            ))
            .order_by("name")
            .values_list("name", "avg_points")
        )

        # Chart 2: submission-status breakdown for the most recently created
        # active task. TaskSubmission has UniqueConstraint(task, participant),
        # so each participant has at most one submission per task —
        # "not submitted" is a clean subtraction with no double-counting.
        latest_task = WeeklyTask.get_active_tasks().order_by("-created_at").first()
        if latest_task:
            total_participants = Participant.objects.filter(user__is_active=True).count()
            status_counts = {
                row["status"]: row["n"]
                for row in TaskSubmission.objects.filter(task=latest_task, participant__user__is_active=True)
                .values("status")
                .annotate(n=Count("id"))
            }
            accepted = status_counts.get(TaskSubmission.Status.ACCEPTED, 0)
            rejected = status_counts.get(TaskSubmission.Status.REJECTED, 0)
            revision_required = status_counts.get(TaskSubmission.Status.REVISION_REQUIRED, 0)
            pending = status_counts.get(TaskSubmission.Status.PENDING, 0)
            not_submitted = max(
                0, total_participants - (accepted + rejected + revision_required + pending)
            )
            latest_task_title = latest_task.title
            task_data = [accepted, rejected, revision_required, pending, not_submitted]
        else:
            latest_task_title = None
            task_data = [0, 0, 0, 0, 0]

        # Chart 4: store orders by status, program-wide.
        order_status_counts = {
            row["status"]: row["n"]
            for row in StoreOrder.objects.values("status").annotate(n=Count("id"))
        }

        context["latest_task_title"] = latest_task_title
        context["charts_data"] = {
            "groupLabels": [name for name, _ in group_counts],
            "groupCounts": [count for _, count in group_counts],
            "latestTaskTitle": latest_task_title,
            "taskData": task_data,
            "avgLabels": [name for name, _ in group_avg_points],
            "avgPoints": [round(float(avg or 0), 1) for _, avg in group_avg_points],
            "ordersData": [
                order_status_counts.get(StoreOrder.Status.PENDING, 0),
                order_status_counts.get(StoreOrder.Status.COMPLETED, 0),
                order_status_counts.get(StoreOrder.Status.REFUNDED, 0),
            ],
        }

        # Headline KPI tiles (rendered above the charts). "Open tasks" counts
        # every pending submission across ALL weekly tasks, not just the
        # latest one — a different figure from chart 2's pending slice.
        context["kpi_total_participants"] = Participant.objects.filter(user__is_active=True).count()
        context["kpi_open_tasks"] = TaskSubmission.objects.filter(
            status=TaskSubmission.Status.PENDING
        ).count()
        context["kpi_pending_orders"] = StoreOrder.objects.filter(
            status=StoreOrder.Status.PENDING
        ).count()

        # Pending "forgot password" requests from participants, awaiting
        # this supervisor's approval (see the POST handler below).
        context["pending_password_resets"] = PasswordResetRequest.objects.filter(
            resolved=False
        ).select_related("user")

        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")

        # A full, program-wide points reset. Confirmation happens client-side
        # (a JS confirm() dialog in the template) before the form ever
        # submits — this is a deliberate, wide-reaching action affecting
        # every participant.
        if action == "reset_points":
            # Only `points` is reset — `miles` (permanent) and
            # `purchase_points` (never reset, spent in the store) must never
            # be touched by this action.
            with transaction.atomic():
                # Snapshot every participant's current points BEFORE zeroing
                # them, one row per participant, all sharing this batch's
                # timestamp. This is what later lets us answer "who scored
                # highest between reset A and reset B" even though `points`
                # itself is long gone. Snapshot + reset are one atomic unit:
                # if the snapshot insert fails, the reset never happens.
                snapshots = [
                    PointsResetSnapshot(
                        participant=participant,
                        points_before_reset=participant.points,
                        reset_by=request.user,
                    )
                    for participant in Participant.objects.all()
                ]
                PointsResetSnapshot.objects.bulk_create(snapshots)

                Participant.objects.update(points=0)

        elif action == "approve_password_reset":
            # Approve a participant's forgot-password request: reset their
            # password back to their national_id and force them through the
            # set-password flow again on their next login.
            reset_id = request.POST.get("reset_id")
            reset_request = PasswordResetRequest.objects.filter(
                id=reset_id, resolved=False
            ).first()
            if reset_request:
                user = reset_request.user
                user.set_password(user.national_id)
                user.must_set_password = True
                user.save(update_fields=["password", "must_set_password"])

                reset_request.resolved = True
                reset_request.resolved_at = timezone.now()
                reset_request.resolved_by = request.user
                reset_request.save(
                    update_fields=["resolved", "resolved_at", "resolved_by"]
                )

        return redirect("participants:general_supervisor_dashboard")


class PointsSnapshotHistoryView(PrivateReportResponseMixin, LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Read-only history of every program-wide points reset. Each reset click
    writes one PointsResetSnapshot row per participant (see
    GeneralSupervisorDashboardView.post reset_points branch); this view
    lists those resets as distinct "events" and, on selecting one, shows
    every participant's points at that moment ranked high-to-low.
    """

    template_name = "participants/points_snapshot_history.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .capabilities import current_report_access
        access = current_report_access(self.request.user)
        return access["can_view"] and access["role"] in (
            Role.GENERAL_SUPERVISOR, Role.SUPERADMIN,
        )

    def get_context_data(self, **kwargs):
        if not self.test_func():
            raise PermissionDenied
        context = super().get_context_data(**kwargs)

        # Group distinct reset events by truncating reset_at to the second
        # — every row from one bulk_create() call lands within the same
        # second in practice, so this is a reliable way to list "reset
        # events" without a separate batch-id column.
        reset_events = (
            PointsResetSnapshot.objects.annotate(reset_second=TruncSecond("reset_at"))
            .values("reset_second")
            .distinct()
            .order_by("-reset_second")
        )
        context["reset_events"] = [e["reset_second"] for e in reset_events]

        selected_event = self.request.GET.get("event")
        selected_snapshots = []
        if selected_event:
            try:
                event_dt = datetime.datetime.fromisoformat(selected_event)
                selected_snapshots = (
                    PointsResetSnapshot.objects.filter(
                        reset_at__gte=event_dt,
                        reset_at__lt=event_dt + datetime.timedelta(seconds=1),
                    )
                    .select_related("participant__user", "participant__group")
                    .order_by("-points_before_reset")
                )
            except ValueError:
                pass

        context["selected_event"] = selected_event
        context["selected_snapshots"] = selected_snapshots
        context["navbar_items"] = build_navbar(self.request.user, "home")
        return context


# ---------------------------------------------------------------------------
# Manual "extra points" grant + points ledger
# ---------------------------------------------------------------------------


class ExtraPointsView(LoginRequiredMixin, UserPassesTestMixin, FormView):
    """
    Manual points grant/deduction with a free-text reason, available to a
    group supervisor (their own group's participants only) and to the
    general supervisor/superadmin (any participant). Goes through
    apply_points_delta like every other points-affecting action, so it is
    fully captured in the PointsLedgerEntry audit trail with
    source=EXTRA.
    """

    template_name = "participants/extra_points.html"
    form_class = ExtraPointsForm
    login_url = "accounts:login_supervisor"

    def test_func(self):
        return self.request.user.role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN)

    def get_participant_queryset(self):
        # A group supervisor may only grant points to their own group's
        # participants — this queryset is both the form's visible choices
        # AND the security boundary re-checked in ExtraPointsForm.clean_participant.
        if self.request.user.role == Role.GROUP_SUPERVISOR:
            group = self.request.user.group_set.first()
            return (
                Participant.objects.filter(group=group, user__is_active=True, user__role=Role.PARTICIPANT).select_related("user")
                if group
                else Participant.objects.none()
            )
        return Participant.objects.select_related("user").all()

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["participant_queryset"] = self.get_participant_queryset()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navbar_items"] = build_navbar(self.request.user, "extra_points")
        return context

    def form_valid(self, form):
        apply_points_delta(
            form.cleaned_data["participant"],
            form.cleaned_data["points"],
            source=PointsLedgerEntry.Source.EXTRA,
            description=form.cleaned_data["reason"],
            granted_by=self.request.user,
            event_date=timezone.localdate(),
        )
        messages.success(self.request, "تم منح النقاط بنجاح.")
        return redirect("participants:extra_points")


class PointsLedgerView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Read-only points ledger for supervisors: a group supervisor sees their
    own group's entries, general supervisor/superadmin see every entry.
    Capped at the 200 most recent rows — a simple, temporary limit with no
    pagination, acceptable for now given the ledger's current volume.
    """

    template_name = "participants/points_ledger.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import can_access_operational_roster
        return can_access_operational_roster(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        from .access import allowed_groups, operational_role
        role = operational_role(self.request.user)
        if role == Role.GROUP_SUPERVISOR:
            entries = PointsLedgerEntry.objects.filter(
                participant__group__in=allowed_groups(self.request.user, _role=role),
            )
        elif role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN):
            entries = PointsLedgerEntry.objects.all()
        else:
            entries = PointsLedgerEntry.objects.none()

        context["entries"] = entries.select_related(
            "participant__user", "participant__group", "granted_by"
        )[:200]
        context["show_participant_column"] = True
        context["navbar_items"] = build_navbar(self.request.user, "points_ledger")
        return context


# ---------------------------------------------------------------------------
# Participants data table (scoped by role)
# ---------------------------------------------------------------------------


class ParticipantsDataView(PrivateReportResponseMixin, LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Read-only, searchable/sortable table of participant data.

    Open to all three admin roles. A GROUP_SUPERVISOR only sees their own
    environment's participants; a GENERAL_SUPERVISOR and a SUPERADMIN see
    every participant across every environment, unfiltered.

    The two attendance-count columns are cumulative totals since the start of
    the program (no date window): each is the number of that participant's
    attendance records with attended=True. They are computed with annotated
    Count(..., distinct=True) — distinct is required because both counts are
    joined onto the same Participant row in one query, and without it each
    count would be multiplied by the number of rows in the other join.
    """

    template_name = "participants/participants_data.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .capabilities import can_view_reports
        return can_view_reports(self.request.user)

    def get_queryset(self):
        from .capabilities import current_report_access
        access = current_report_access(self.request.user)
        if not access["can_view"]:
            raise PermissionDenied
        if access["role"] == Role.GROUP_SUPERVISOR:
            base_queryset = Participant.objects.filter(
                group__supervisor__pk=self.request.user.pk,
            )
        else:
            base_queryset = Participant.objects.all()

        from .participant_lifecycle import filter_participant_status
        base_queryset = filter_participant_status(
            base_queryset.filter(user__role=Role.PARTICIPANT), self.request,
        )

        # CircleAttendance.participant / MeetingAttendance.participant carry
        # explicit related_name values ("circle_attendances" /
        # "meeting_attendances"), so those are the reverse accessors used here.
        from .roster_ordering import annotate_roster_attendance
        return annotate_roster_attendance(
            base_queryset.select_related("user", "group"),
        ).order_by(
            "user__full_name", "pk",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["participants"] = self.get_queryset()
        from .capabilities import current_report_access
        context["is_scoped_to_group"] = current_report_access(self.request.user)["role"] == Role.GROUP_SUPERVISOR
        # Unique environment names present in the rows above, for the
        # client-side environment filter dropdown. Built from the already
        # evaluated queryset — get_queryset() itself is untouched.
        context["group_names"] = sorted(
            {p.group.name for p in context["participants"] if p.group}
        )
        context["navbar_items"] = build_navbar(self.request.user, "data")
        from .management_views import can_manage_accounts
        from .capabilities import can_manage_students, can_prepare_reports, granular_permissions
        context["can_manage_accounts"] = can_manage_accounts(self.request.user)
        context["can_manage_students"] = can_manage_students(self.request.user)
        context.update(granular_permissions(self.request.user))
        context["can_prepare_reports"] = can_prepare_reports(self.request.user)
        from .student_simulation import can_simulate_students
        context["can_simulate_students"] = can_simulate_students(self.request.user)
        from .participant_lifecycle import participant_status
        context["participant_status"] = participant_status(self.request)
        return context


class ParticipantsDataPDFExportView(PrivateReportResponseMixin, LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Exports the participants roster as a PDF on the official association
    letterhead. Scoped by role exactly like ParticipantsDataView (a group
    supervisor only ever sees their own group, regardless of any group
    filter submitted), and further filtered by the group NAMES the request
    explicitly selects via ?group=<name> (repeatable) — this mirrors the
    checkbox filter state at click time, since that filter is client-side
    JS and the server has no other way to know it. The checkbox `value` in
    participants_data.html is the group's name, so this endpoint filters by
    `group__name__in` to match with zero template changes.

    Column sort_by/sort_dir choices use a fixed allowlist and match the
    browser's stable ordering. Without a valid choice, miles descending is
    retained. Search remains client-side only; access and filters are unchanged.
    """

    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .capabilities import can_prepare_reports
        return can_prepare_reports(self.request.user)

    def _get_participants(self, request):
        from .capabilities import current_report_access
        access = current_report_access(request.user)
        if not access["can_prepare"]:
            raise PermissionDenied
        if access["role"] == Role.GROUP_SUPERVISOR:
            # Keep the original untrusted-name-filter behavior, but include
            # every assigned environment rather than just the first one.
            queryset = Participant.objects.filter(group__supervisor__pk=request.user.pk)
        else:
            queryset = Participant.objects.all()
            selected_group_names = request.GET.getlist("group")
            if selected_group_names:
                queryset = queryset.filter(group__name__in=selected_group_names)

        from .participant_lifecycle import filter_participant_status
        # Use the SAME fresh role as report authorization, not request.user's
        # potentially stale account-manager role after a concurrent demotion.
        queryset = filter_participant_status(
            queryset.filter(user__role=Role.PARTICIPANT), request,
            allow_archived=access["role"] in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN),
        )
        from .roster_ordering import annotate_roster_attendance
        return annotate_roster_attendance(
            queryset.select_related("user", "group"),
        ).order_by("user__full_name", "pk")

    def get(self, request, *args, **kwargs):
        from .roster_ordering import order_roster_for_export
        participants = order_roster_for_export(
            self._get_participants(request), request.GET,
        )

        html_string = render_to_string(
            "participants/participants_data_pdf.html",
            {
                "participants": participants,
                "generated_at": timezone.now(),
                "generated_by": request.user,
            },
        )

        # Imported lazily: WeasyPrint pulls in native libraries (Pango,
        # Cairo, GObject) at import time, which are a host-level dependency
        # separate from the Python package. Keeping the import here means a
        # host missing those libraries only fails this one endpoint, not the
        # whole site (and `manage.py check` / every other view stay fine).
        from weasyprint import HTML

        pdf_file = HTML(
            string=html_string, base_url=request.build_absolute_uri("/")
        ).write_pdf()

        response = HttpResponse(pdf_file, content_type="application/pdf")
        response["Content-Disposition"] = (
            'attachment; filename="participants_report.pdf"'
        )
        return response


class ParticipantsDataExcelExportView(ParticipantsDataPDFExportView):
    """Reuse PDF's fresh permission/scope contract, never its PDF renderer."""

    def get(self, request, *args, **kwargs):
        # Recheck before evaluating participant data or importing the renderer.
        queryset = self._get_participants(request)
        try:
            from zoneinfo import ZoneInfo
            from .roster_ordering import order_roster_for_export
            from .participant_exports import export_participants_xlsx
            participants = order_roster_for_export(queryset, request.GET)
            body = export_participants_xlsx(
                participants, timezone.now().astimezone(ZoneInfo("Asia/Riyadh")),
            )
        except Exception:
            # Never attach a partial workbook or log private cell/exception text.
            return HttpResponse(
                "تعذر تصدير بيانات المشاركين إلى Excel الآن. يرجى المحاولة لاحقًا.",
                status=503, content_type="text/plain; charset=utf-8",
            )
        response = HttpResponse(
            body, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="participants_report.xlsx"'
        return response


# ---------------------------------------------------------------------------
# Weekly task (upload + review)
# ---------------------------------------------------------------------------


class WeeklyTaskReviewView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = "participants/weekly_task_review.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import can_view_task_submissions
        return can_view_task_submissions(self.request.user)

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        patch_cache_control(response, private=True, no_store=True)
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .access import (
            can_manage_tasks, can_review_task_submissions,
            task_participants, scoped_submissions, operational_role,
        )
        limited = operational_role(self.request.user) == Role.LIMITED_SUPERVISOR
        context["limited_task_followup"] = limited
        from .capabilities import can_view_reports
        context["can_view_student_detail"] = can_view_reports(self.request.user)
        context["can_manage_tasks"] = can_manage_tasks(self.request.user)
        context["can_review_submissions"] = can_review_task_submissions(self.request.user)
        context["can_return_submissions"] = not limited and context["can_review_submissions"]
        from .capabilities import can_accept_task_submissions, can_reject_task_submissions
        context["can_accept_submissions"] = can_accept_task_submissions(self.request.user)
        context["can_reject_submissions"] = can_reject_task_submissions(self.request.user)
        from .task_grading import can_revise_grades
        context["can_revise_grades"] = can_revise_grades(self.request.user)
        status_options = (
            ("all", "الكل"), ("pending", "تحت المعالجة"),
            ("rejected", "المرفوضة"), ("accepted", "المقبولة"),
            ("returned", "المعادة للتعديل"),
        )
        status = self.request.GET.get("status", "all")
        if status not in dict(status_options):
            status = "all"
        context["selected_status"] = status
        context["status_label"] = dict(status_options)[status]
        context["status_options"] = status_options
        context["show_not_submitted"] = status == "all"
        full_scope = scoped_submissions(self.request.user)
        if context["can_manage_tasks"]:
            context.setdefault("create_form", WeeklyTaskForm())
            edit_task_id = self.request.GET.get("edit_task", "")
            if edit_task_id:
                if not edit_task_id.isdecimal():
                    from django.http import Http404
                    raise Http404("مهمة غير متاحة")
                edit_task = get_object_or_404(WeeklyTask, pk=edit_task_id)
                context["edit_task"] = edit_task
                context["edit_form"] = WeeklyTaskEditForm(
                    instance=edit_task,
                    auto_id=f"edit_task_{edit_task.pk}_%s",
                )
        if status != "all":
            # Status search includes preserved work on expired/inactive tasks,
            # but task IDs come only from submissions in this user's scope.
            matching_task_ids = full_scope.filter(status=status).values("task_id")
            tasks = WeeklyTask.objects.filter(pk__in=matching_task_ids).order_by("due_date", "-created_at")
        elif context["can_manage_tasks"]:
            # A due date controls *student upload availability*.  It must not
            # make an already-received, pending submission disappear from the
            # reviewer.  Keep normally open tasks, then append exactly the
            # tasks that still need a decision in this user's allowed scope.
            pending_task_ids = full_scope.filter(
                status=TaskSubmission.Status.PENDING,
            ).values("task_id")
            tasks = (
                WeeklyTask.get_active_tasks()
                | WeeklyTask.objects.filter(pk__in=pending_task_ids)
            ).distinct().order_by("due_date", "-created_at")
        else:
            tasks = WeeklyTask.objects.all().order_by("-created_at")
        raw_task = self.request.GET.get("task")
        if raw_task:
            if not raw_task.isdecimal():
                from django.http import Http404
                raise Http404("مهمة غير متاحة")
            # Explicit task selection retains the old all-status behavior;
            # it must intersect, not replace, a status-scoped task selection.
            tasks = tasks.filter(pk=raw_task) if status != "all" else WeeklyTask.objects.filter(pk=raw_task)
        context["selected_task"] = raw_task or ""

        tasks_with_submissions = []
        tasks = list(tasks)
        # Evaluate the active roster once; a returned/re-uploaded submission
        # still counts as submitted, irrespective of status or award history.
        available_participants = list(
            task_participants(self.request.user).filter(user__is_active=True)
            .select_related("user", "group").order_by("user__full_name", "pk")
        )
        submissions_by_task = {task.pk: [] for task in tasks}
        for submission in full_scope.filter(
            task_id__in=submissions_by_task,
        ).select_related("participant__user", "participant__group").order_by("-submitted_at", "-pk"):
            submissions_by_task[submission.task_id].append(submission)
        for task in tasks:
            submissions = submissions_by_task[task.pk]
            submitted_ids = {s.participant_id for s in submissions}
            not_submitted = [
                p for p in available_participants if p.pk not in submitted_ids
            ]
            if status != "all":
                submissions = [s for s in submissions if s.status == status]
                if not submissions:
                    continue
            group_names = sorted(
                {s.participant.group.name for s in submissions if s.participant.group}
                | ({p.group.name for p in not_submitted if p.group} if status == "all" else set())
            )
            tasks_with_submissions.append(
                {
                    "task": task, "submissions": submissions,
                    "not_submitted": not_submitted, "group_names": group_names,
                }
            )
        context["tasks_with_submissions"] = tasks_with_submissions
        context["all_tasks"] = WeeklyTask.objects.all().order_by("-created_at")
        context["task_review_url"] = self.task_review_url()
        if context["can_manage_tasks"]:
            for task in context["all_tasks"]:
                task.review_filter_url = self.task_review_url(task_id=task.pk)
                task.edit_filter_url = self.task_review_url(edit_task_id=task.pk)
        context["navbar_items"] = build_navbar(self.request.user, "tasks")
        return context

    def task_review_url(self, task_id=None, edit_task_id=None):
        """Carry only the two recognized filters; never accept a return URL."""
        from urllib.parse import urlencode
        query = {}
        status = self.request.GET.get("status")
        if status in ("all", "pending", "rejected", "accepted", "returned"):
            query["status"] = status
        raw_task = self.request.GET.get("task", "")
        if raw_task and raw_task.isdecimal():
            query["task"] = raw_task
        if task_id is not None:
            query["task"] = str(task_id)
        if edit_task_id is not None:
            query["edit_task"] = str(edit_task_id)
        url = reverse("participants:weekly_task_review")
        return f"{url}?{urlencode(query)}" if query else url

    def task_review_redirect(self, task_id=None):
        url = self.task_review_url(task_id=task_id)
        # Preserve exactly the historical no-query redirect (including the
        # cancellation exception selecting its original submission task).
        if url == reverse("participants:weekly_task_review"):
            return redirect("participants:weekly_task_review")
        return redirect(url)

    def post(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.is_active:
            raise PermissionDenied
        with transaction.atomic():
            # Match capability grants/revocations: User -> submission ->
            # participant. NO KEY UPDATE permits audit FK KEY SHARE checks.
            # Recheck other callers too: a stale GENERAL/GROUP object must
            # not bypass LIMITED boundaries after a persisted role change.
            actor = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)
            if not actor.is_active or actor.role != request.user.role:
                raise PermissionDenied("لم تعد صلاحية مراجعة المهام متاحة لهذا الحساب.")
            from .capabilities import can_follow_tasks
            if actor.role == Role.LIMITED_SUPERVISOR and not can_follow_tasks(actor):
                raise PermissionDenied("لم تعد صلاحية الاطلاع على تسليمات المهام متاحة لك.")
            action = request.POST.get("action")
            request.user = actor
            try:
                self.require_action(actor, action)
            except PermissionDenied:
                if actor.role == Role.GROUP_SUPERVISOR and action in ("accept", "reject", "return_for_revision"):
                    messages.error(request, "لم يُحفظ القرار: التصحيح غير مفعّل لك من المشرف العام أو أُلغي تفويضك. يمكنك المعاينة فقط.")
                    return self.render_to_response(self.get_context_data(), status=403)
                raise
            return self._post_authorized(request, *args, **kwargs)

    def require_action(self, actor, action):
        from .access import can_view_task_submissions, can_manage_tasks, can_review_task_submissions
        from .capabilities import can_accept_task_submissions, can_reject_task_submissions
        if not can_view_task_submissions(actor):
            raise PermissionDenied("لم تعد صلاحية الاطلاع على تسليمات المهام متاحة لك.")
        if action in ("revise_grade", "cancel_grade", "set_featured"):
            from .task_grading import can_revise_grades
            allowed = can_revise_grades(actor)
        elif action == "accept":
            allowed = can_accept_task_submissions(actor)
        elif action == "reject":
            allowed = can_reject_task_submissions(actor)
        elif action == "return_for_revision":
            allowed = actor.role != Role.LIMITED_SUPERVISOR and can_review_task_submissions(actor)
        else:
            allowed = can_manage_tasks(actor)
        if not allowed:
            raise PermissionDenied("ليست لديك صلاحية هذا الإجراء على المهام.")

    def _post_authorized(self, request, *args, **kwargs):
        from django.db import connection
        if not connection.in_atomic_block or not request.user.is_authenticated:
            raise PermissionDenied
        limited = request.user.role == Role.LIMITED_SUPERVISOR
        # Recheck inside the transaction, even for callers of this private
        # helper. The authenticated POST retains the actor lock until commit.
        action = request.POST.get("action")
        self.require_action(request.user, action)
        grade_actions = ("revise_grade", "cancel_grade", "set_featured")
        if action in grade_actions:
            from .task_grading import can_revise_grades
            if not can_revise_grades(request.user):
                raise PermissionDenied("لم تعد صلاحية تعديل تقييم المهام متاحة لك.")
        if limited and action not in ("accept", "reject", *grade_actions):
            raise PermissionDenied("يمكنك قبول التسليمات المعلقة أو رفضها فقط.")
        from .access import can_manage_tasks, scoped_submissions
        may_manage = can_manage_tasks(request.user)
        if not may_manage and action not in ("accept", "reject", "return_for_revision", *grade_actions):
            raise PermissionDenied("لا يمكنك إنشاء المهام أو تفعيلها أو إعادة فتح التسليمات.")

        if action in grade_actions:
            # Direct edits and absolute featured changes share the independent
            # permission and scoped actor/submission/participant lock contract.
            # Keep cancellation protected for older open pages, not as the UI.
            from .task_grading import (
                revise_submission_grade, cancel_submission_grade, set_submission_featured,
            )
            operation = {
                "revise_grade": revise_submission_grade,
                "cancel_grade": cancel_submission_grade,
                "set_featured": set_submission_featured,
            }[action]
            saved, message = operation(request)
            if not saved:
                messages.error(request, message)
                return self.render_to_response(self.get_context_data(), status=400)
            messages.success(request, message)
            submission = TaskSubmission.objects.filter(pk=request.POST.get("submission_id")).first()
            if submission:
                return self.task_review_redirect(task_id=submission.task_id)
            return self.task_review_redirect()
        elif action == "create_task":
            form = WeeklyTaskForm(request.POST)
            if form.is_valid():
                task = form.save(commit=False)
                task.created_by = request.user
                task.save()
            else:
                context = self.get_context_data(create_form=form)
                return self.render_to_response(context)

        elif action == "toggle_active":
            task = WeeklyTask.objects.filter(id=request.POST.get("task_id")).first()
            if task:
                task.is_active = not task.is_active
                task.save(update_fields=["is_active"])

        elif action == "update_task":
            task_id = request.POST.get("task_id", "")
            if not task_id.isdecimal():
                from django.http import Http404
                raise Http404("مهمة غير متاحة")
            task = get_object_or_404(WeeklyTask, pk=task_id)
            form = WeeklyTaskEditForm(
                request.POST,
                instance=task,
                auto_id=f"edit_task_{task.pk}_%s",
            )
            if form.is_valid():
                form.save()
                messages.success(request, "تم تعديل بيانات المهمة بنجاح.")
                return self.task_review_redirect()
            context = self.get_context_data()
            context["edit_task"] = task
            context["edit_form"] = form
            return self.render_to_response(context)

        elif action in ("accept", "reject", "return_for_revision"):
            # Recheck and lock delegation on every POST; an already-open page
            # cannot bypass revocation, and concurrent reviews cannot re-award.
            from .models import TaskReviewPermission
            from django.http import Http404
            with transaction.atomic():
                if not may_manage and not limited and not TaskReviewPermission.objects.select_for_update().filter(
                    supervisor=request.user, enabled=True,
                ).first():
                    messages.error(request, "لم يُحفظ القرار: التصحيح غير مفعّل لك من المشرف العام أو أُلغي تفويضك. يمكنك المعاينة فقط.")
                    return self.render_to_response(self.get_context_data(), status=403)
                submission_id = request.POST.get("submission_id", "")
                if (not submission_id.isdecimal() or len(submission_id) > 19
                        or int(submission_id) > 9223372036854775807):
                    raise Http404("تسليم غير متاح")
                submission = get_object_or_404(
                    scoped_submissions(request.user).select_for_update(of=("self",)), pk=submission_id,
                )
                if submission.status != TaskSubmission.Status.PENDING:
                    messages.warning(request, "لم يُحفظ قرار جديد: هذا التسليم لم يعد قيد المراجعة. حدّث الصفحة للاطلاع على حالته.")
                    return self.task_review_redirect()

                if action == "return_for_revision":
                    if not WeeklyTask.get_active_tasks().filter(pk=submission.task_id).exists():
                        messages.error(
                            request,
                            "لا يمكن إعادة المهمة للتعديل بعد انتهاء موعدها أو تعطيلها. استخدم إعادة الفتح عند الحاجة.",
                        )
                        return self.task_review_redirect()
                    revision_form = TaskReturnForRevisionForm(request.POST)
                    if not revision_form.is_valid():
                        messages.error(request, revision_form.errors["revision_note"][0])
                        return self.task_review_redirect()
                    submission.status = TaskSubmission.Status.REVISION_REQUIRED
                    submission.revision_note = revision_form.cleaned_data["revision_note"]
                    submission.rejection_reason = ""
                    submission.is_featured = False
                else:
                    if action == "accept" and submission.points_awarded is None:
                        if not may_manage:
                            messages.error(request, "لم يُحفظ القبول: هذا التسليم قديم ويحتاج تحقق المشرف العام من نقاطه قبل القبول.")
                            return self.render_to_response(self.get_context_data(), status=403)
                        historical_award = request.POST.get("historical_award")
                        if historical_award not in ("already_awarded", "not_awarded"):
                            messages.error(request, "تحقق أولًا هل صُرفت نقاط هذا التسليم القديم، ثم حدد القرار قبل القبول.")
                            return self.task_review_redirect()
                        submission.points_awarded = historical_award == "already_awarded"
                    submission.status = (
                        TaskSubmission.Status.ACCEPTED
                        if action == "accept"
                        else TaskSubmission.Status.REJECTED
                    )
                    if action == "reject":
                        submission.rejection_reason = request.POST.get(
                            "rejection_reason", ""
                        ).strip()
                    else:
                        submission.rejection_reason = ""
                    is_featured = action == "accept" and request.POST.get("is_featured") == "on"
                    submission.is_featured = is_featured
                submission.reviewed_by = request.user
                submission.reviewed_at = timezone.now()
                participant = None
                if limited or (action == "accept" and not submission.points_awarded):
                    participant = Participant.objects.select_for_update().get(pk=submission.participant_id)
                submission.save()

                if action == "return_for_revision":
                    messages.success(request, "أُعيدت المهمة للتعديل وحُفظت الملاحظة إن وُجدت.")
                if action == "accept" and not submission.points_awarded:
                    points = 12 if is_featured else 10
                    description = f'قبول مهمة "{submission.task.title}"'
                    if is_featured:
                        description += " (مميزة ⭐)"
                    apply_points_delta(
                        participant,
                        points,
                        source=PointsLedgerEntry.Source.WEEKLY_TASK,
                        description=description,
                        granted_by=request.user,
                        event_date=timezone.localdate(submission.submitted_at),
                    )
                    submission.points_awarded = True
                    submission.award_value = points
                    submission.save(update_fields=["points_awarded", "award_value"])
                if action == "accept":
                    messages.success(request, "تم قبول التسليم كمتميز." if is_featured else "تم قبول التسليم.")
                elif action == "reject":
                    messages.success(request, "تم رفض التسليم وحفظ سبب الرفض إن وُجد، دون منح نقاط.")

        return self.task_review_redirect()


class TaskSubmissionView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = "participants/task_submission_form.html"
    login_url = "accounts:login_participant"

    def test_func(self):
        return self.request.user.is_active and self.request.user.role == Role.PARTICIPANT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        participant = self.request.user.participant

        own_submissions = TaskSubmission.objects.filter(participant=participant)
        active_tasks = list(WeeklyTask.get_active_tasks().order_by("due_date", "pk"))
        active_task_ids = [task.pk for task in active_tasks]
        reopened_task_ids = own_submissions.filter(
            reopened_for_resubmission=True,
        ).values("task_id")
        # The currently active tasks remain above older, individually reopened
        # tasks, even when the latter have an earlier deadline.
        visible_tasks = active_tasks + list(
            WeeklyTask.objects.filter(pk__in=reopened_task_ids)
            .exclude(pk__in=active_task_ids).order_by("due_date", "pk")
        )
        visible_task_ids = [task.pk for task in visible_tasks]
        submissions_by_task = {
            submission.task_id: submission
            for submission in own_submissions.filter(
                task_id__in=visible_task_ids,
            ).select_related("task")
        }

        tasks_data = []
        for task in visible_tasks:
            existing = submissions_by_task.get(task.id)
            needs_form = (
                existing is None
                or existing.reopened_for_resubmission
                or existing.status == TaskSubmission.Status.REVISION_REQUIRED
            )
            tasks_data.append(
                {
                    "task": task,
                    "existing_submission": existing,
                    # A unique auto_id prefix per task avoids duplicate
                    # element ids now that several task forms render on the
                    # same page at once.
                    "form": (
                        TaskSubmissionForm(task=task, auto_id=f"id_{task.id}_%s")
                        if needs_form
                        else None
                    ),
                }
            )
        context["tasks_data"] = tasks_data
        # Archive only this account's saved submissions, not the program-wide
        # task archive. Rows shown above are excluded to avoid duplicate previews.
        history = own_submissions.exclude(task_id__in=visible_task_ids).select_related(
            "task",
        ).order_by("-submitted_at", "-pk")
        context["submission_history"] = Paginator(history, 10).get_page(
            self.request.GET.get("history_page"),
        )
        context["navbar_items"] = build_navbar(self.request.user, "tasks")
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        patch_cache_control(response, private=True, no_store=True)
        return response

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        task_id = request.POST.get("task_id")
        participant = request.user.participant
        task = WeeklyTask.objects.filter(id=task_id).first()

        if not task:
            return redirect("participants:task_submission")

        existing = TaskSubmission.objects.select_for_update().filter(
            task=task, participant=participant
        ).first()

        normally_open = WeeklyTask.get_active_tasks().filter(pk=task.pk).exists()
        explicitly_reopened = bool(existing and existing.reopened_for_resubmission)
        returned_before_deadline = bool(
            existing
            and existing.status == TaskSubmission.Status.REVISION_REQUIRED
            and normally_open
        )

        # A second attempt is only allowed following an explicit archive reopen
        # (which may extend beyond the due date) or a reviewer return while the
        # original task remains normally open. Every check is server-side so a
        # crafted request cannot convert a return-for-revision into an extension.
        if not normally_open and not explicitly_reopened:
            return redirect("participants:task_submission")
        if existing and not (explicitly_reopened or returned_before_deadline):
            return redirect("participants:task_submission")

        # instance=existing makes a successful save UPDATE the same row
        # (respecting the task+participant UniqueConstraint) instead of
        # trying to insert a second one. On a fresh submission existing is
        # None and this behaves exactly like the old create path.
        form = TaskSubmissionForm(
            request.POST, request.FILES, task=task, instance=existing
        )
        if form.is_valid():
            submission = form.save(commit=False)
            submission.task = task
            submission.participant = participant
            # A new upload always goes back to the review queue from scratch,
            # even if the previous decision was ACCEPTED, and consumes the
            # one-time reopen grant.
            submission.status = TaskSubmission.Status.PENDING
            submission.reviewed_by = None
            submission.reviewed_at = None
            submission.reopened_for_resubmission = False
            if existing:
                # Uploads never overwrite the award metadata owned by reviewers.
                submission.save(update_fields=[
                    "file", "text_content", "status", "reviewed_by", "reviewed_at",
                    "reopened_for_resubmission",
                ])
            else:
                submission.save()
        else:
            # The page lists every active task's form at once, so a failed
            # form can't simply be re-rendered in place of the whole list
            # without losing the others — surface the error via messages
            # and redirect back to the full list instead.
            for error in form.non_field_errors():
                messages.error(request, error)

        return redirect("participants:task_submission")


class TasksArchiveView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """
    Full archive of every WeeklyTask (not just the latest), for the general
    supervisor / superadmin. Picking a task via ?task=<id> lists, for that
    task, who submitted (with their current status) and who did not — the
    weekly task is program-wide, so "not submitted" spans every Participant.

    The one POST action is `reopen`: it flips a chosen submission's
    `reopened_for_resubmission` flag on, letting that one participant upload
    again (even past the deadline). The old file/status/dates stay untouched
    until the participant actually re-uploads.
    """

    template_name = "participants/tasks_archive.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        return self.request.user.role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["tasks"] = WeeklyTask.objects.all()

        selected_task_id = self.request.GET.get("task")
        selected_task = None
        submitted = []
        not_submitted = []
        group_names = []

        if selected_task_id:
            selected_task = WeeklyTask.objects.filter(id=selected_task_id).first()

        if selected_task:
            submissions_by_participant = {
                s.participant_id: s
                for s in TaskSubmission.objects.filter(
                    task=selected_task
                ).select_related("participant__user", "participant__group")
            }
            all_participants = Participant.objects.select_related("user", "group").all()

            for p in all_participants:
                if p.id in submissions_by_participant:
                    submitted.append(submissions_by_participant[p.id])
                else:
                    not_submitted.append(p)

            # Union of environment names across both tables (every
            # participant above appears in exactly one of them), for the
            # shared client-side environment filter.
            group_names = sorted({p.group.name for p in all_participants if p.group})

        context["selected_task"] = selected_task
        context["submitted"] = submitted
        context["not_submitted"] = not_submitted
        context["group_names"] = group_names
        context["navbar_items"] = build_navbar(self.request.user, "tasks_archive")
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "reopen":
            submission_id = request.POST.get("submission_id")
            submission = TaskSubmission.objects.filter(id=submission_id).first()
            if submission:
                submission.reopened_for_resubmission = True
                submission.save(update_fields=["reopened_for_resubmission"])

        task_id = request.POST.get("task_id", "")
        return redirect(f"{reverse('participants:tasks_archive')}?task={task_id}")


# ---------------------------------------------------------------------------
# Store (products, orders, refunds)
# ---------------------------------------------------------------------------
#
# The store touches only `purchase_points`. It never calls apply_points_delta
# (which moves points/miles/purchase_points together on a fixed ratio) — every
# balance change here is a direct, isolated write to `purchase_points` alone,
# with `points` and `miles` untouched. Stock and balance are always enforced
# server-side regardless of any disabled-button hint in the UI.


class StoreView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = "participants/store.html"
    login_url = "accounts:login_participant"

    def test_func(self):
        return self.request.user.role == Role.PARTICIPANT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        participant = self.request.user.participant

        context["participant"] = participant
        context["products"] = StoreProduct.objects.filter(stock__gt=0)
        context["my_orders"] = StoreOrder.objects.filter(
            participant=participant
        ).select_related("product")
        context["navbar_items"] = build_navbar(self.request.user, "store")
        return context

    def post(self, request, *args, **kwargs):
        participant = request.user.participant
        product_id = request.POST.get("product_id")
        product = StoreProduct.objects.filter(id=product_id).first()

        if product is None:
            messages.error(request, "المنتج مو موجود 🤔")
            return redirect("participants:store")

        # Server-side enforcement — never trust the disabled-button UI hint.
        if product.stock <= 0:
            messages.error(request, f'خلص المخزون من "{product.name}" 😥')
            return redirect("participants:store")

        if participant.purchase_points < product.price:
            messages.error(
                request,
                f'رصيدك ما يكفي لطلب "{product.name}" 💰',
            )
            return redirect("participants:store")

        with transaction.atomic():
            # Re-check stock inside the transaction to guard against a race
            # between two participants ordering the last unit at nearly the
            # same time.
            product = StoreProduct.objects.select_for_update().get(id=product.id)
            if product.stock <= 0:
                messages.error(
                    request,
                    f'خلص المخزون من "{product.name}" 😥',
                )
                return redirect("participants:store")

            # Re-read the participant under lock and re-check the balance so a
            # second concurrent order cannot overspend purchase_points.
            participant = Participant.objects.select_for_update().get(id=participant.id)
            if participant.purchase_points < product.price:
                messages.error(
                    request,
                    f'رصيدك ما يكفي لطلب "{product.name}" 💰',
                )
                return redirect("participants:store")

            product.stock -= 1
            product.save(update_fields=["stock"])

            # purchase_points ONLY — points and miles are unrelated currencies
            # and are never touched by the store.
            participant.purchase_points -= product.price
            participant.save(update_fields=["purchase_points"])

            StoreOrder.objects.create(
                participant=participant,
                product=product,
                price_at_order=product.price,
            )

        messages.success(
            request,
            f'تمّ طلبك "{product.name}" ✅ تقدر تتابعه من تبويب "طلباتي"',
        )
        return redirect("participants:store")


class StoreManagementView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = "participants/store_management.html"
    login_url = "accounts:login_supervisor"

    def test_func(self):
        from .access import operational_role
        role = operational_role(self.request.user)
        return (
            role == Role.GROUP_SUPERVISOR
            or (role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN, Role.LIMITED_SUPERVISOR)
                and self.can_manage_store())
        )

    def can_manage_store(self):
        from .capabilities import can_manage_store

        return can_manage_store(self.request.user)

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        patch_cache_control(response, private=True, no_store=True)
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .capabilities import (
            can_view_store_orders, can_manage_store_products,
            can_complete_store_orders, can_refund_store_orders,
        )
        context["can_view_store_orders"] = can_view_store_orders(self.request.user)
        context["can_manage_store_products"] = can_manage_store_products(self.request.user)
        context["can_complete_store_orders"] = can_complete_store_orders(self.request.user)
        context["can_refund_store_orders"] = can_refund_store_orders(self.request.user)
        if context["can_view_store_orders"]:
            orders = store_orders_for_user(self.request.user).select_related(
                "participant__user", "participant__group", "product"
            )
            context["pending_orders"] = orders.filter(status=StoreOrder.Status.PENDING)
            context["all_orders"] = orders
        context["can_manage_store"] = self.can_manage_store()
        context["navbar_items"] = build_navbar(self.request.user, "store_management")
        # Group supervisors never load administrative product forms or honor
        # ?edit=, even if an edit URL is supplied directly.
        if not context["can_manage_store_products"]:
            return context

        # Product management section (added on top of the orders view). The
        # setdefault calls mirror SupervisorDashboardView: post() can hand an
        # errored form / an in-progress edit target / a delete error message
        # back through **kwargs and it must not be clobbered by a fresh one.
        context["products"] = StoreProduct.objects.all()
        context.setdefault("product_form", StoreProductForm())
        context.setdefault("editing_product", None)
        context.setdefault("delete_error", None)

        # GET ?edit=<id> puts the section into edit mode: the form is
        # pre-filled with that product's data. Only honoured when post()
        # hasn't already supplied its own editing_product via **kwargs.
        edit_id = self.request.GET.get("edit")
        if edit_id and "editing_product" not in kwargs:
            editing_product = StoreProduct.objects.filter(id=edit_id).first()
            if editing_product:
                context["editing_product"] = editing_product
                context["product_form"] = StoreProductForm(instance=editing_product)

        return context

    def post(self, request, *args, **kwargs):
        # Use the same User-first lock order as capability grants/revocations.
        # A previously opened page (or a cached user/relation) cannot authorize
        # any write after a revocation, role change, or account deactivation.
        with transaction.atomic():
            actor = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)
            if actor.role != request.user.role:
                raise PermissionDenied("ليست لديك صلاحية إدارة المتجر.")
            self.require_action(actor, request.POST.get("action"))
            request.user = actor
            return self._post_authorized(request, *args, **kwargs)

    def require_action(self, actor, action):
        from .capabilities import (
            can_manage_store_products, can_complete_store_orders, can_refund_store_orders,
        )
        check = {
            "add_product": can_manage_store_products,
            "edit_product": can_manage_store_products,
            "delete_product": can_manage_store_products,
            "complete": can_complete_store_orders,
            "refund": can_refund_store_orders,
        }.get(action)
        if check is None or not check(actor):
            raise PermissionDenied("ليست لديك صلاحية هذا الإجراء في المتجر.")

    def _post_authorized(self, request, *args, **kwargs):
        from django.db import connection
        if not connection.in_atomic_block or not request.user.is_authenticated:
            raise PermissionDenied
        action = request.POST.get("action")
        self.require_action(request.user, action)

        # --- Product management actions (add / edit / delete) ---------------
        # These are wholly independent of the complete/refund order handling
        # below; an early return keeps the two paths from ever overlapping.
        if action == "add_product":
            form = StoreProductForm(request.POST, request.FILES)
            if form.is_valid():
                form.save()
                return redirect("participants:store_management")
            context = self.get_context_data(product_form=form)
            return self.render_to_response(context)

        if action == "edit_product":
            product = StoreProduct.objects.filter(
                id=request.POST.get("product_id")
            ).first()
            if product is None:
                return redirect("participants:store_management")
            form = StoreProductForm(request.POST, request.FILES, instance=product)
            if form.is_valid():
                form.save()
                return redirect("participants:store_management")
            context = self.get_context_data(product_form=form, editing_product=product)
            return self.render_to_response(context)

        if action == "delete_product":
            product = StoreProduct.objects.filter(
                id=request.POST.get("product_id")
            ).first()
            if product is not None:
                # A product may be deleted only if every related order (if
                # any) is refunded — a refund already restored both the
                # participant's purchase_points and the product's stock, so
                # nothing of value is lost. Any pending/completed order is a
                # real historical record and must keep protecting the
                # product, exactly as before.
                has_non_refunded_orders = product.orders.exclude(
                    status=StoreOrder.Status.REFUNDED
                ).exists()

                if has_non_refunded_orders:
                    context = self.get_context_data(
                        delete_error=(
                            "لا يمكن حذف هذا المنتج لوجود طلبات غير مسترجعة "
                            "مرتبطة به (قيد التنفيذ أو مكتملة). يمكنك تصفير "
                            "المخزون بدلًا من ذلك، أو استرجاع الطلبات "
                            "المتبقية أولًا."
                        )
                    )
                    return self.render_to_response(context)

                # Only refunded orders (or none) remain. on_delete=PROTECT
                # on StoreOrder.product blocks deletion as long as ANY
                # related row exists, regardless of its status — a refunded
                # order's points/stock were already restored at refund
                # time, so its record no longer needs to keep protecting
                # the product. It is deleted here, in the same transaction
                # as the product itself, only after the check above
                # confirmed no pending/completed order exists.
                try:
                    with transaction.atomic():
                        product.orders.filter(
                            status=StoreOrder.Status.REFUNDED
                        ).delete()
                        product.delete()
                except ProtectedError:
                    # Defensive fallback only — the check above should make
                    # this unreachable, but on_delete=PROTECT stays the
                    # authority on the DB, so a 500 is still avoided if the
                    # manual check above is ever wrong.
                    context = self.get_context_data(
                        delete_error=(
                            "تعذّر حذف المنتج لسبب غير متوقع. راجع طلباته المرتبطة."
                        )
                    )
                    return self.render_to_response(context)
            return redirect("participants:store_management")

        # --- Existing order actions (unchanged) ----------------------------
        order_id = request.POST.get("order_id")
        order = StoreOrder.objects.filter(id=order_id).first()

        if order is None:
            return redirect("participants:store_management")

        if action == "complete" and order.status == StoreOrder.Status.PENDING:
            # Two operators lock different User rows. Recheck the order state
            # in the write itself so a stale completion cannot undo a refund.
            StoreOrder.objects.filter(
                pk=order.pk, status=StoreOrder.Status.PENDING,
            ).update(status=StoreOrder.Status.COMPLETED, completed_at=timezone.now())

        elif action == "refund" and order.status != StoreOrder.Status.REFUNDED:
            # Refund is allowed from BOTH pending and completed (a participant
            # may have already received the item before an error surfaced),
            # but the status != REFUNDED guard blocks a double refund — a
            # second click never re-credits points or re-adds stock.
            with transaction.atomic():
                order = StoreOrder.objects.select_for_update().get(id=order.id)
                if order.status == StoreOrder.Status.REFUNDED:
                    return redirect("participants:store_management")

                order.status = StoreOrder.Status.REFUNDED
                order.refunded_at = timezone.now()
                order.save(update_fields=["status", "refunded_at"])

                # Refund restores BOTH the participant's purchase_points and
                # the product's stock — purchase_points only, never points or
                # miles (unrelated currencies).
                participant = Participant.objects.select_for_update().get(
                    id=order.participant_id
                )
                participant.purchase_points += order.price_at_order
                participant.save(update_fields=["purchase_points"])

                product = StoreProduct.objects.select_for_update().get(
                    id=order.product_id
                )
                product.stock += 1
                product.save(update_fields=["stock"])

        return redirect("participants:store_management")
