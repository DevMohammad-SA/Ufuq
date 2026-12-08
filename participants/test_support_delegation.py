"""Explicit support grants; synthetic databases only, no production accounts."""
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from importlib import import_module
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.db import close_old_connections, connection, migrations
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import Role, User
from . import capabilities as caps
from .models import Participant, SupportMessage, SupportTicket, SupervisorCapability
from .support import create_ticket, scoped_tickets, support_nav_state
from .test_elite_trip_consents import EliteTripFixtureMixin, hidden_value
from .test_support import png_upload


class SupportDelegationTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=1)

    def setUp(self):
        self.capability = SupervisorCapability.objects.create(supervisor=self.limited)
        self.limited.report_permissions.delete()
        self.limited_client = self.login(self.limited)
        self.general_client = self.login(self.general)
        self.grant_url = reverse("participants:supervisor_capabilities", kwargs={"pk": self.limited.pk})
        self.list_url = reverse("participants:support_list")
        self.ticket, _ = create_ticket(self.b[0].user, {
            "subject": "سؤال خاص مصطنع", "body": "نص خاص مصطنع", "request_nonce": str(uuid.uuid4()),
        }, {"image": png_upload()})
        self.detail_url = reverse("participants:support_detail", kwargs={"pk": self.ticket.pk})
        self.image_url = reverse("participants:support_image", kwargs={
            "ticket_pk": self.ticket.pk, "message_pk": self.ticket.messages.get().pk})

    def grant(self, enabled=True, **extras):
        data = {"confirm": "yes", "granular_permissions_present": "yes", "support_permissions_present": "yes"}
        if enabled:
            data["manage_support_tickets"] = "yes"
        data.update(extras)
        return self.general_client.post(self.grant_url, data)

    def reply(self, **extras):
        data = {"action": "reply", "body": "رد مصطنع", "version": str(self.ticket.version),
                "request_nonce": str(uuid.uuid4())}
        data.update(extras)
        return data

    def test_default_and_legacy_flags_never_inherit_support(self):
        SupervisorCapability.objects.filter(pk=self.capability.pk).update(
            manage_store=True, follow_tasks=True, manage_students=True)
        self.assertFalse(caps.can_manage_support_tickets(self.limited))
        for url in (self.list_url, self.detail_url, self.image_url):
            self.assertEqual(self.limited_client.get(url).status_code, 403)
        self.assertFalse(support_nav_state(self.limited)["enabled"])

    def test_support_only_grant_native_csrf_form_and_other_features_denied(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.general)
        page = client.get(self.grant_url)
        self.assertEqual(hidden_value(page, "support_permissions_present"), "yes")
        self.assertContains(page, 'name="manage_support_tickets"')
        data = {"confirm": "yes", "granular_permissions_present": "yes", "support_permissions_present": "yes",
                "manage_support_tickets": "yes", "csrfmiddlewaretoken": client.cookies["csrftoken"].value}
        self.assertEqual(client.post(self.grant_url, data).status_code, 302)
        self.capability.refresh_from_db()
        self.assertTrue(self.capability.manage_support_tickets)
        self.assertTrue(caps.can_manage_support_tickets(self.limited))
        for field in caps.STORE_FIELDS + caps.TASK_FIELDS + caps.STUDENT_FIELDS + caps.LEGACY_FIELDS:
            self.assertIs(getattr(self.capability, field), False)
        page = self.limited_client.get(reverse("participants:limited_supervisor_dashboard"))
        self.assertContains(page, "فتح الدعم الفني")
        self.assertNotContains(page, "لم تُمنح لك صلاحيات بعد")
        for name in ("store_management", "weekly_task_review", "student_management", "report_center"):
            self.assertEqual(self.limited_client.get(reverse("participants:" + name)).status_code, 403)
        self.assertEqual(self.limited_client.get(reverse("participants:support_new")).status_code, 403)

    def test_granted_limited_reads_images_replies_and_updates_status(self):
        self.assertEqual(self.grant().status_code, 302)
        page = self.limited_client.get(self.list_url, {"q": self.b[0].user.full_name, "group": self.group_b.pk})
        self.assertContains(page, self.ticket.subject)
        self.assertContains(self.limited_client.get(self.detail_url), "حفظ الحالة")
        image = self.limited_client.get(self.image_url)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertIn("no-store", image["Cache-Control"])
        balances = list(Participant.objects.values_list("pk", "points", "miles", "purchase_points"))
        self.assertEqual(self.limited_client.post(self.detail_url, self.reply()).status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.messages.last().author_id, self.limited.pk)
        status = {"action": "status", "status": "closed", "version": str(self.ticket.version),
                  "request_nonce": str(uuid.uuid4())}
        self.assertEqual(self.limited_client.post(self.detail_url, status).status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "closed")
        self.assertEqual(list(Participant.objects.values_list("pk", "points", "miles", "purchase_points")), balances)

    def test_old_form_preserves_support_new_unchecked_explicitly_revokes(self):
        self.assertEqual(self.grant().status_code, 302)
        self.assertEqual(self.general_client.post(self.grant_url, {
            "confirm": "yes", "granular_permissions_present": "yes", "view_store_orders": "yes",
        }).status_code, 302)
        self.capability.refresh_from_db()
        self.assertTrue(self.capability.manage_support_tickets)
        self.assertEqual(self.grant(False).status_code, 302)
        self.capability.refresh_from_db()
        self.assertFalse(self.capability.manage_support_tickets)
        for url in (self.list_url, self.detail_url, self.image_url):
            self.assertEqual(self.limited_client.get(url).status_code, 403)
        self.assertEqual(self.limited_client.post(self.detail_url, self.reply()).status_code, 403)
        self.assertEqual(self.ticket.messages.count(), 1)

    def test_support_requires_own_marker_strict_values_and_noop_audit(self):
        for extras in ({"manage_support_tickets": "yes"}, {"support_permissions_present": ["yes", "yes"]},
                       {"support_permissions_present": "no", "manage_support_tickets": "yes"}):
            self.assertEqual(self.general_client.post(self.grant_url, {
                "confirm": "yes", "granular_permissions_present": "yes", **extras,
            }).status_code, 400)
        self.assertEqual(self.grant().status_code, 302)
        snapshot = (list(SupervisorCapability.objects.values()), LogEntry.objects.count())
        self.assertEqual(self.grant().status_code, 302)
        self.assertEqual((list(SupervisorCapability.objects.values()), LogEntry.objects.count()), snapshot)

    def test_fresh_role_activity_and_scope_deny_cached_grants(self):
        self.grant()
        stale = User.objects.select_related("limited_capabilities").get(pk=self.limited.pk)
        query = scoped_tickets(stale)
        SupervisorCapability.objects.filter(pk=self.capability.pk).update(manage_support_tickets=False)
        self.assertFalse(query.exists())
        self.assertFalse(caps.can_manage_support_tickets(stale))
        self.grant()
        User.objects.filter(pk=self.limited.pk).update(is_active=False)
        self.assertFalse(support_nav_state(stale)["enabled"])
        response = self.limited_client.post(self.detail_url, self.reply())
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertEqual(self.ticket.messages.count(), 1)

    def test_final_image_and_body_sql_rechecks_revoked_grant(self):
        self.grant()
        original_count = __import__("django.core.paginator", fromlist=["Paginator"]).Paginator.count.func
        def revoke_after_count(paginator):
            result = original_count(paginator)
            if paginator.object_list.model is SupportMessage:
                SupervisorCapability.objects.filter(pk=self.capability.pk).update(manage_support_tickets=False)
            return result
        with patch("django.core.paginator.Paginator.count", new=property(revoke_after_count)):
            page = self.limited_client.get(self.detail_url)
        self.assertNotIn(b"\xd9\x86\xd8\xb5 \xd8\xae\xd8\xa7\xd8\xb5 \xd9\x85\xd8\xb5\xd8\xb7\xd9\x86\xd8\xb9", page.content)
        self.grant()
        from .support_views import SupportTicketImageView
        original = SupportTicketImageView.authorize_object
        def revoke_after_identity(view, **kwargs):
            original(view, **kwargs)
            SupervisorCapability.objects.filter(pk=self.capability.pk).update(manage_support_tickets=False)
        with patch.object(SupportTicketImageView, "authorize_object", new=revoke_after_identity):
            image = self.limited_client.get(self.image_url)
        self.assertEqual(image.status_code, 403)
        self.assertEqual(image["Content-Type"], "text/html; charset=utf-8")

    def test_group_scope_and_system_denial_unchanged_and_revoke_is_durable(self):
        self.assertEqual(self.login(self.group_supervisor).get(self.detail_url).status_code, 404)
        self.assertEqual(self.login(self.system).get(self.list_url).status_code, 403)
        self.grant()
        caps.revoke_capabilities(self.limited, self.general)
        self.capability.refresh_from_db()
        self.assertFalse(self.capability.manage_support_tickets)
        self.assertFalse(caps.granular_permissions(self.system)["can_manage_support_tickets"])
        self.assertTrue(caps.granular_permissions(self.general)["can_manage_support_tickets"])


class SupportDelegationMigrationTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        self.latest = executor.loader.graph.leaf_nodes()
        self.old = [("participants", "0031_granular_capabilities_support")]
        self.new = [("participants", "0032_supervisor_support_capability")]
        executor.migrate(self.old)
        self.apps = executor.loader.project_state(self.old).apps

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.latest)
        super().tearDown()

    def test_0032_preserves_old_grants_balances_and_private_conversation(self):
        UserModel = self.apps.get_model("accounts", "User")
        Cap = self.apps.get_model("participants", "SupervisorCapability")
        Owner = self.apps.get_model("participants", "Participant")
        Ticket = self.apps.get_model("participants", "SupportTicket")
        Message = self.apps.get_model("participants", "SupportMessage")
        actor = UserModel.objects.create(username="migration-support-limited", role="limited_supervisor")
        student = UserModel.objects.create(username="migration-support-student", role="participant")
        owner = Owner.objects.create(user=student, points=37, miles=370, purchase_points=8, academic_stage="grade_7")
        Cap.objects.create(supervisor=actor, manage_store=True, follow_tasks=True, manage_students=True,
                           view_store_orders=False, granted_by=actor)
        ticket = Ticket.objects.create(participant=owner, subject="سؤال هجرة", request_nonce=uuid.uuid4(), payload_sha256="0" * 64)
        image = png_upload().read()
        Message.objects.create(ticket=ticket, author=student, author_kind="student", author_name="طالب مصطنع",
            body="نص وصورة محفوظان", image=image, image_size=len(image), image_width=80, image_height=40,
            request_nonce=uuid.uuid4(), payload_sha256="1" * 64)
        models = (UserModel, Cap, Owner, Ticket, Message)
        before = {m._meta.label: list(m.objects.order_by("pk").values()) for m in models}
        executor = MigrationExecutor(connection)
        executor.migrate(self.new)
        apps = executor.loader.project_state(self.new).apps
        for model in models:
            current = apps.get_model(model._meta.app_label, model._meta.model_name)
            fields = [f.attname for f in model._meta.concrete_fields]
            self.assertEqual(list(current.objects.order_by("pk").values(*fields)), before[model._meta.label])
        self.assertFalse(apps.get_model("participants", "SupervisorCapability").objects.get(supervisor_id=actor.pk).manage_support_tickets)
        migration = import_module("participants.migrations.0032_supervisor_support_capability").Migration
        self.assertEqual(len(migration.operations), 1)
        self.assertIsInstance(migration.operations[0], migrations.AddField)


@skipUnless(connection.vendor == "postgresql", "Requires real PostgreSQL row locks")
class SupportDelegationConcurrencyTests(EliteTripFixtureMixin, TransactionTestCase):
    def setUp(self):
        self.seed(roster_size=1)
        SupervisorCapability.objects.create(supervisor=self.limited, manage_support_tickets=True)
        self.staff_client, self.grant_client = self.login(self.limited), self.login(self.general)
        self.ticket, _ = create_ticket(self.a[0].user, {"subject": "سؤال قفل", "body": "نص محفوظ", "request_nonce": str(uuid.uuid4())})

    def worker(self, operation):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '4s'")
                cursor.execute("SET statement_timeout = '12s'")
            return operation()
        finally:
            connection.close()

    def test_real_revoke_commits_while_support_waits_on_user_then_reply_denied(self):
        from . import management_views
        held, release, waiting = Event(), Event(), Event()
        original = management_views.record_management
        def hold(*args, **kwargs):
            result = original(*args, **kwargs)
            held.set()
            if not release.wait(timeout=8):
                raise AssertionError("Timed out releasing actual revocation")
            return result
        def mark(execute, sql, params, many, context):
            if '"accounts_user"' in sql and "FOR NO KEY UPDATE" in sql:
                waiting.set()
            return execute(sql, params, many, context)
        def reply():
            self.assertTrue(held.wait(timeout=8))
            with connection.execute_wrapper(mark):
                return self.staff_client.post(reverse("participants:support_detail", kwargs={"pk": self.ticket.pk}), {
                    "action": "reply", "body": "رد ممنوع", "version": "1", "request_nonce": str(uuid.uuid4()),
                }).status_code
        with patch.object(management_views, "record_management", side_effect=hold):
            with ThreadPoolExecutor(max_workers=2) as pool:
                revoke = pool.submit(self.worker, lambda: self.grant_client.post(reverse(
                    "participants:supervisor_capabilities", kwargs={"pk": self.limited.pk}), {
                    "confirm": "yes", "granular_permissions_present": "yes", "support_permissions_present": "yes",
                }).status_code)
                writing = pool.submit(self.worker, reply)
                try:
                    self.assertTrue(waiting.wait(timeout=8))
                    with self.assertRaises(TimeoutError):
                        writing.result(timeout=0.2)
                finally:
                    release.set()
                self.assertEqual(revoke.result(timeout=20), 302)
                self.assertEqual(writing.result(timeout=20), 403)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.version, 1)
        self.assertEqual(self.ticket.messages.count(), 1)
