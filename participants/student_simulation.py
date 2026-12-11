"""General-supervisor-only student preview; never authenticate as the student."""
from copy import copy
from functools import cache
from importlib import import_module

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import render
from django.urls import Resolver404, get_urlconf, include, path, resolve, reverse, set_urlconf
from django.views import View

from accounts.models import Role, User
from .elite_trip_views import private_response
from .models import Group, Participant


# Opt-in reads only: a new student endpoint does not become a preview implicitly.
STUDENT_READ_VIEWS = frozenset({
    "participants:dashboard", "participants:task_submission", "participants:store",
    "participants:student_trips", "participants:trip_notifications",
    "participants:trip_invitation", "participants:trip_consent_detail",
    "participants:trip_consent_pdf", "participants:trip_consent_attachment",
    "participants:support_list", "participants:support_new",
    "participants:support_detail", "participants:support_image",
})


def can_simulate_students(user):
    return bool(getattr(user, "is_authenticated", False) and User.objects.filter(
        pk=user.pk, role=Role.GENERAL_SUPERVISOR, is_active=True,
    ).exists())


def simulation_students():
    return Participant.objects.filter(
        user__role=Role.PARTICIPANT, user__is_active=True,
        user__is_staff=False, user__is_superuser=False,
    ).select_related("user", "group")


@cache
def _student_urlconf(student_pk):
    """Reuse the same hashable resolver per valid target, including during polls.

    Only participants reverse under the literal preview prefix. Account/PWA
    URLs retain their original roots; assets never depend on script_prefix.
    The live ROOT_URLCONF remains untouched.
    """
    prefix = reverse("participants:student_simulation_start", kwargs={"student_pk": student_pk},
                     urlconf=settings.ROOT_URLCONF).lstrip("/")
    root = import_module(settings.ROOT_URLCONF)
    return (path(prefix + "participants/", include("participants.urls")), *(
        pattern for pattern in root.urlpatterns
        if getattr(pattern, "namespace", None) != "participants"
    ))


class GeneralSimulationView(View):
    """Re-read the real actor before any target data; global CSRF is unchanged."""
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            response = redirect_to_login(request.get_full_path(), reverse("accounts:login_supervisor"))
        elif not can_simulate_students(request.user):
            response = HttpResponse("محاكاة حساب الطالب متاحة للمدير العام فقط.", status=403)
        elif request.method not in ("GET", "HEAD"):
            response = HttpResponseNotAllowed(["GET", "HEAD"], "المحاكاة للعرض فقط؛ لم يُحفظ أي تغيير.")
        else:
            try:
                response = super().dispatch(request, *args, **kwargs)
            except (Http404, Resolver404):
                response = HttpResponse("حساب الطالب أو الصفحة غير متاحين للمحاكاة.", status=404)
            except PermissionDenied:
                response = HttpResponse("هذه الصفحة غير متاحة في محاكاة حساب الطالب.", status=403)
        return private_response(response)


class StudentSimulationListView(GeneralSimulationView):
    def get(self, request):
        from .views import build_navbar
        q = request.GET.get("q", "").strip()[:100]
        group_value = request.GET.get("group", "").strip()
        students = simulation_students().order_by("user__full_name", "pk")
        if q:
            students = students.filter(Q(user__full_name__icontains=q) | Q(user__username__icontains=q))
        groups = Group.objects.order_by("name", "pk")
        if group_value:
            group = groups.filter(pk=int(group_value)).first() if group_value.isdecimal() and len(group_value) < 19 else None
            students = students.filter(group=group) if group else students.none()
        page = Paginator(students, 30).get_page(request.GET.get("page"))
        params = request.GET.copy()
        params.pop("page", None)
        return render(request, "participants/student_simulation_list.html", {
            "students": page, "groups": groups, "q": q, "group_value": group_value,
            "querystring": params.urlencode(),
            "navbar_items": build_navbar(request.user, "student_simulation_list"),
        })


class StudentSimulationView(GeneralSimulationView):
    def get(self, request, student_pk, student_path="participants/dashboard/"):
        if not 0 < student_pk < 2**63:
            raise Http404
        # Actor was checked before this lookup, including ordinary/privileged targets.
        student = simulation_students().filter(pk=student_pk).first()
        if student is None:
            raise Http404
        match = resolve("/" + student_path, urlconf=settings.ROOT_URLCONF)
        if match.view_name not in STUDENT_READ_VIEWS:
            raise PermissionDenied

        shadow = copy(request)
        shadow.user = student.user
        shadow.resolver_match = match
        # Never consume the manager's flash messages or touch a student's session.
        shadow._messages = ()
        shadow.student_simulation = {
            "student": student,
            "exit_url": reverse("participants:student_simulation_list", urlconf=settings.ROOT_URLCONF),
        }
        shadow.urlconf = _student_urlconf(student_pk)
        previous_urlconf = get_urlconf()
        try:
            set_urlconf(shadow.urlconf)
            response = match.func(shadow, *match.args, **match.kwargs)
            # Delayed templates must reverse links while the preview resolver is active.
            if hasattr(response, "render") and not response.is_rendered:
                response.render()
            return response
        finally:
            set_urlconf(previous_urlconf)
