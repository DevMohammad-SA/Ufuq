"""Synthetic student previews: session/identity/ownership and no-write contracts."""
import datetime
from unittest import mock

from django.contrib import messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import get_urlconf, reverse, set_urlconf

from accounts.models import Role, User
from . import elite_trips as trips
from .models import (
    EliteTripNotification, PointsLedgerEntry, StoreOrder, StoreProduct,
    SupervisorReportPermission, TaskSubmission, WeeklyTask,
)
from .student_simulation import StudentSimulationView, _student_urlconf
from .test_elite_trip_consents import EliteTripFixtureMixin


class StudentSimulationTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=2)
        cls.current = WeeklyTask.objects.create(title="مهمة نشطة تركيبية", description="وصف نشط",
            due_date=datetime.date.today() + datetime.timedelta(days=10), is_active=True, allowed_formats="text")
        cls.past = WeeklyTask.objects.create(title="مهمة سابقة تركيبية", description="وصف سابق",
            due_date=datetime.date.today() - datetime.timedelta(days=10), is_active=False, allowed_formats="text")
        cls.work = TaskSubmission.objects.create(task=cls.past, participant=cls.a[0], text_content="عمل صاحب الحساب <b>تركيبي</b>")
        cls.other_work = TaskSubmission.objects.create(task=cls.past, participant=cls.b[0], text_content="عمل طالب آخر سري")
        cls.product = StoreProduct.objects.create(name="منتج مصطنع", description="وصف", price=2, stock=20)
        cls.order = StoreOrder.objects.create(participant=cls.a[0], product=cls.product, price_at_order=2)
        cls.other_order = StoreOrder.objects.create(participant=cls.b[0], product=cls.product, price_at_order=2)
        for delta, description in ((3, "إضافة ظاهرة"), (-2, "خصم غير ظاهر")):
            PointsLedgerEntry.objects.create(participant=cls.a[0], points_delta=delta,
                source=PointsLedgerEntry.Source.EXTRA, description=description)

    def setUp(self):
        self.client.force_login(self.general)

    def sim(self, route=None, obj=None, student=None):
        student = student or self.a[0]
        if route is None:
            return reverse("participants:student_simulation_start", kwargs={"student_pk": student.pk})
        return reverse("participants:student_simulation", kwargs={
            "student_pk": student.pk, "student_path": self.url(route, obj).lstrip("/"),
        })

    def state(self):
        return self.domain_state(), list(Session.objects.order_by("pk").values())

    def test_role_matrix_and_navigation_are_general_only(self):
        from .views import build_navbar
        for user in (self.system, self.group_supervisor, self.limited, self.a[0].user):
            c = self.login(user)
            for route in (self.url("student_simulation_list"), self.sim()):
                response = c.get(route)
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)
            self.assertNotIn("student_simulation_list", {n["key"] for n in build_navbar(user, "home")})
        anon = Client().get(self.sim())
        self.assertEqual(anon.status_code, 302)
        self.assertIn("/accounts/login/supervisor/", anon["Location"])
        self.assert_private(anon)
        self.assertIn("student_simulation_list", {n["key"] for n in build_navbar(self.general, "home")})

    def test_list_filters_and_no_privileged_or_inactive_targets(self):
        User.objects.filter(pk=self.a[1].user_id).update(is_staff=True)
        response = self.client.get(self.url("student_simulation_list"), {"group": self.group_a.pk})
        self.assertContains(response, self.a[0].user.full_name)
        self.assertNotContains(response, self.a[1].user.full_name)
        self.assertNotContains(response, self.b[0].user.full_name)
        self.assertNotContains(response, self.inactive.user.full_name)
        response = self.client.get(self.url("student_simulation_list"), {"q": self.b[0].user.full_name})
        self.assertContains(response, self.b[0].user.full_name)
        self.assertNotContains(response, self.a[0].user.full_name)
        self.assertEqual(list(self.client.get(self.url("student_simulation_list"), {"group": "bad"}).context["students"]), [])
        for p in (self.a[1], self.inactive, self.wrong_role):
            self.assertEqual(self.client.get(self.sim(student=p)).status_code, 404)
        for pk in (0, 99999, 2**63):
            response = self.client.get(reverse("participants:student_simulation_start", kwargs={"student_pk": pk}))
            self.assertEqual(response.status_code, 404)
            self.assert_private(response)

    def test_reports_denied_does_not_remove_operational_simulation(self):
        SupervisorReportPermission.objects.create(supervisor=self.general, view_reports=False, prepare_reports=False)
        self.assertEqual(self.client.get(self.url("student_detail", self.a[0])).status_code, 403)
        self.assertEqual(self.client.get(self.url("student_simulation_list")).status_code, 200)
        self.assertEqual(self.client.get(self.sim()).status_code, 200)

    def test_dashboard_matches_student_context_and_links_remain_in_preview(self):
        normal = self.login(self.a[0].user).get(self.url("dashboard"))
        response = self.client.get(self.sim())
        self.assertContains(response, "محاكاة للعرض فقط")
        self.assertContains(response, self.a[0].user.full_name)
        self.assertNotContains(response, "خصم غير ظاهر")
        for key in ("participant", "elite_status", "elite_competition", "program_range"):
            self.assertEqual(response.context[key], normal.context[key])
        self.assertEqual(list(response.context["points_ledger"]), list(normal.context["points_ledger"]))
        for item in response.context["navbar_items"]:
            self.assertTrue(item["url"].startswith(self.sim() + "participants/"), item)
        self.assertContains(response, 'href="/participants/student-simulation/"')
        self.assertContains(response, '/static/css/student-simulation.css?v=20261204-simulation1')
        self.assertNotContains(response, 'action="/accounts/logout/"')
        self.assert_private(response)

    def test_tasks_history_orders_and_readonly_forms_keep_ownership(self):
        response = self.client.get(self.sim("task_submission"))
        self.assertContains(response, self.current.title)
        self.assertContains(response, self.past.title)
        self.assertContains(response, "عمل صاحب الحساب &lt;b&gt;تركيبي&lt;/b&gt;")
        self.assertNotContains(response, "عمل طالب آخر سري")
        self.assertContains(response, "<fieldset disabled", html=False)
        response = self.client.get(self.sim("store"))
        self.assertEqual(list(response.context["my_orders"]), [self.order])
        self.assertContains(response, "disabled")

    def test_start_and_every_read_do_not_change_accounts_sessions_or_business(self):
        owner = self.login(self.a[0].user)
        session_id = owner.session.session_key
        before = self.state()
        auth = dict(self.client.session)
        for student in (self.a[0], self.b[0]):
            for route in (None, "dashboard", "task_submission", "store", "student_trips", "trip_notifications"):
                for method in (self.client.get, self.client.head):
                    response = method(self.sim(route, student=student))
                    self.assertEqual(response.status_code, 200)
                    self.assert_private(response)
        self.assertEqual(self.state(), before)
        self.assertEqual(dict(self.client.session), auth)
        self.assertEqual(owner.session.session_key, session_id)
        self.assertEqual(owner.session["_auth_user_id"], str(self.a[0].user_id))
        self.assertEqual(self.client.get(self.url("general_supervisor_dashboard")).status_code, 200)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.general.pk))

    def test_all_non_read_methods_and_forbidden_gets_fail_before_callbacks(self):
        before = self.state()
        for name in ("task_submission", "store", "trip_notifications"):
            for method in ("post", "put", "patch", "delete", "options"):
                response = getattr(self.client, method)(self.sim(name), {"task_id": self.current.pk, "product_id": self.product.pk})
                self.assertEqual(response.status_code, 405)
                self.assert_private(response)
        for student_path in ("accounts/logout/", "accounts/set-password/", "accounts/change-password/",
                             "accounts/login/participant/", "admin/", "participants/tasks/review/",
                             "participants/general-supervisor/dashboard/", "participants/student-simulation/",
                             "participants/my-trips/notifications/1/read/"):
            url = reverse("participants:student_simulation", kwargs={"student_pk": self.a[0].pk, "student_path": student_path})
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url, {"confirm": "yes"}).status_code, 405)
        self.assertEqual(self.client.get(self.sim() + "unknown/").status_code, 404)
        self.assertEqual(self.state(), before)

    def test_revoked_actor_and_disabled_target_are_rechecked_each_request(self):
        self.assertEqual(self.client.get(self.sim()).status_code, 200)
        User.objects.filter(pk=self.a[0].user_id).update(is_active=False)
        self.assertEqual(self.client.get(self.sim()).status_code, 404)
        User.objects.filter(pk=self.general.pk).update(role=Role.GROUP_SUPERVISOR)
        self.assertEqual(self.client.get(self.sim(student=self.b[0])).status_code, 403)

    def test_first_password_flag_remains_true_for_preview_and_real_owner(self):
        User.objects.filter(pk=self.a[0].user_id).update(must_set_password=True)
        self.a[0].user.refresh_from_db()
        before = self.domain_state()
        response = self.client.get(self.sim())
        self.assertContains(response, "لم يعيّن الطالب كلمة مروره بعد")
        self.assertEqual(self.domain_state(), before)
        response = self.login(self.a[0].user).get(self.url("dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("accounts:set_password"))

    def test_csrf_and_malformed_paths_are_private(self):
        c = self.login(self.general, csrf=True)
        response = c.post(self.sim("store"), {"product_id": self.product.pk})
        self.assertEqual(response.status_code, 403)
        self.assert_private(response)
        for url in ("/participants/student-simulation/bad/", "/participants/student-simulation/", self.sim() + "missing/"):
            self.assert_private(c.get(url))

    def test_urlconf_reuse_restoration_and_manager_messages_survive(self):
        self.assertIs(_student_urlconf(self.a[0].pk), _student_urlconf(self.a[0].pk))
        request = RequestFactory().get(self.sim("store"))
        request.user = self.general
        request.session = self.client.session
        request._messages = FallbackStorage(request)
        messages.success(request, "رسالة المدير فقط")
        old = get_urlconf()
        set_urlconf("config.urls")
        try:
            response = StudentSimulationView.as_view()(request, student_pk=self.a[0].pk, student_path="participants/store/")
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "رسالة المدير فقط")
            self.assertFalse(request._messages.used)
            self.assertIs(request.user, self.general)
            self.assertEqual(get_urlconf(), "config.urls")
            with mock.patch("participants.views.StoreView.get", side_effect=RuntimeError("synthetic")):
                with self.assertRaises(RuntimeError):
                    StudentSimulationView.as_view()(request, student_pk=self.a[0].pk, student_path="participants/store/")
            self.assertEqual(get_urlconf(), "config.urls")
        finally:
            set_urlconf(old)

    def test_normal_student_purchase_and_submission_remain_available(self):
        c = self.login(self.a[0].user)
        self.assertEqual(c.post(self.url("store"), {"product_id": self.product.pk}).status_code, 302)
        self.assertEqual(StoreOrder.objects.filter(participant=self.a[0]).count(), 2)
        c.post(self.url("task_submission"), {"task_id": self.current.pk, "chosen_format": "text", "text_content": "عمل جديد مصطنع"})
        self.assertTrue(TaskSubmission.objects.filter(participant=self.a[0], task=self.current).exists())

    def test_trip_reads_and_notifications_preserve_ownership_and_unread(self):
        trip = self.approved_trip(selected_ids=[str(self.a[0].pk), str(self.b[0].pk)])
        nomination = self.nomination(trip)
        response = self.client.get(self.sim("trip_invitation", nomination))
        self.assertContains(response, "معاينة الاستمارة")
        self.assertNotContains(response, 'js/elite-trips.js')
        event = EliteTripNotification.objects.get(nomination=nomination)
        before = self.state()
        feed = self.client.get(self.sim("trip_notifications")).json()
        self.assertEqual(len(feed["notifications"]), 1)
        self.assertTrue(feed["notifications"][0]["url"].startswith(self.sim()))
        response = self.client.get(self.sim("student_trips"))
        self.assertContains(response, 'data-notifications-readonly="true"')
        self.assertNotContains(response, "data-notification-read ")
        for route, obj in (("trip_invitation", nomination), ("trip_notification_read", event)):
            self.assertEqual(self.client.post(self.sim(route, obj), {"action": "submit"}).status_code, 405)
        foreign = self.nomination(trip, self.b[0])
        self.assertEqual(self.client.get(self.sim("trip_invitation", foreign)).status_code, 404)
        self.assertEqual(self.state(), before)
        trips.change_trip_status(self.general, trip.pk, "cancelled", trip.version, "yes")
        self.assertNotContains(self.client.get(self.sim("student_trips")), trip.title)
        self.assertEqual(self.client.get(self.sim("trip_invitation", nomination)).status_code, 404)

    def test_own_consent_pdf_allowed_foreign_and_cancelled_blocked_before_renderer(self):
        trip = self.approved_trip(selected_ids=[str(self.a[0].pk), str(self.b[0].pk)])
        own, _ = self.final_reply(self.nomination(trip))
        other, _ = self.final_reply(self.nomination(trip, self.b[0]))
        before = self.state()
        with mock.patch("participants.elite_trip_pdf.render_consent_pdf", return_value=b"%PDF-synthetic") as renderer:
            self.assertEqual(self.client.get(self.sim("trip_consent_detail", own)).status_code, 200)
            response = self.client.get(self.sim("trip_consent_pdf", own))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"%PDF-synthetic")
            self.assertEqual(renderer.call_count, 1)
            for name in ("trip_consent_detail", "trip_consent_pdf"):
                self.assertEqual(self.client.get(self.sim(name, other)).status_code, 404)
            self.assertEqual(renderer.call_count, 1)
        self.assertEqual(self.state(), before)
        trips.change_trip_status(self.general, trip.pk, "cancelled", trip.version, "yes")
        with mock.patch("participants.elite_trip_pdf.render_consent_pdf") as renderer:
            self.assertEqual(self.client.get(self.sim("trip_consent_pdf", own)).status_code, 404)
            renderer.assert_not_called()

    def test_list_pagination_and_filtered_links(self):
        for index in range(31):
            self.make_student(f"pagination-{index}", self.group_a, 1)
        response = self.client.get(self.url("student_simulation_list"), {"group": self.group_a.pk})
        self.assertEqual(len(response.context["students"]), 30)
        self.assertContains(response, f"group={self.group_a.pk}&amp;page=2")
        response = self.client.get(self.url("student_simulation_list"), {"group": self.group_a.pk, "page": 2})
        self.assertEqual(len(response.context["students"]), 3)
        self.assertEqual(response.context["students"].paginator.count, 33)
        response = self.client.get(self.url("student_simulation_list"), {"q": self.a[0].user.username})
        self.assertEqual(list(response.context["students"]), [self.a[0]])

    def test_read_paths_issue_no_sql_writes_and_retain_public_assets(self):
        with CaptureQueriesContext(connection) as queries:
            for url in (self.url("student_simulation_list"), self.sim(), self.sim("task_submission"),
                        self.sim("store"), self.sim("student_trips"), self.sim("trip_notifications")):
                self.assertEqual(self.client.get(url).status_code, 200)
        writes = [q["sql"] for q in queries.captured_queries
                  if q["sql"].lstrip().split(" ", 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}]
        self.assertEqual(writes, [])
        response = self.client.get(self.sim())
        self.assertContains(response, 'href="/manifest.webmanifest"')
        self.assertNotContains(response, self.sim() + "static/")
        self.assertNotContains(response, self.sim() + "manifest.webmanifest")
        self.assertNotContains(response, "data-pwa-install-root")

    def test_template_failure_restores_urlconf_and_500_remains_private(self):
        previous = get_urlconf()
        with mock.patch("django.template.backends.django.Template.render", side_effect=RuntimeError("synthetic template")):
            with self.assertRaises(RuntimeError):
                self.client.get(self.sim())
        self.assertEqual(get_urlconf(), previous)
        c = self.login(self.general)
        c.raise_request_exception = False
        with mock.patch("participants.views.StoreView.get", side_effect=RuntimeError("synthetic view")):
            response = c.get(self.sim("store"))
        self.assertEqual(response.status_code, 500)
        self.assert_private(response)

    def test_actor_deactivation_and_superuser_target_do_not_gain_access(self):
        User.objects.filter(pk=self.a[0].user_id).update(is_superuser=True)
        self.assertEqual(self.client.get(self.sim()).status_code, 404)
        User.objects.filter(pk=self.general.pk).update(is_active=False)
        response = self.client.get(self.sim(student=self.b[0]))
        self.assertEqual(response.status_code, 302)
        self.assert_private(response)
