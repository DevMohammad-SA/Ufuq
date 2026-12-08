"""Granular permissions are independently enforced, including legacy overrides."""
from datetime import date, timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import Role, User
from . import capabilities as caps
from .management_forms import SupervisorCapabilitiesForm
from .models import StoreOrder, StoreProduct, SupervisorCapability, SupervisorTaskGradePermission, TaskSubmission, WeeklyTask
from .test_elite_trip_consents import EliteTripFixtureMixin


class GranularCapabilityTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=1)

    def setUp(self):
        self.capability = SupervisorCapability.objects.create(supervisor=self.limited)
        self.client.force_login(self.general)
        self.limited_client = self.login(self.limited)

    def set_flags(self, **flags):
        SupervisorCapability.objects.filter(pk=self.capability.pk).update(**flags)

    def permission_url(self):
        return reverse("participants:supervisor_capabilities", kwargs={"pk": self.limited.pk})

    def task(self):
        task = WeeklyTask.objects.create(title="مهمة مصطنعة", due_date=date.today() + timedelta(days=20), allowed_formats="text", created_by=self.general)
        return TaskSubmission.objects.create(task=task, participant=self.a[0], text_content="عمل مصطنع", points_awarded=False)

    def order(self):
        product = StoreProduct.objects.create(name="منتج مصطنع", price=3, stock=10)
        return StoreOrder.objects.create(participant=self.a[0], product=product, price_at_order=3)

    def test_legacy_none_preserves_all_grants_and_false_denies_each(self):
        self.set_flags(manage_store=True, follow_tasks=True, manage_students=True)
        legacy_details = caps.STORE_FIELDS + caps.TASK_FIELDS + caps.STUDENT_FIELDS
        for field in legacy_details:
            self.assertTrue(caps.can_capability(self.limited, field), field)
        for field in legacy_details:
            self.set_flags(**{field: False})
            self.assertFalse(caps.can_capability(self.limited, field), field)
            self.set_flags(**{field: None})
        self.capability.refresh_from_db()
        self.assertTrue(all(getattr(self.capability, f) is None for f in legacy_details))
        self.assertFalse(self.capability.manage_support_tickets)

    def test_action_prerequisites_enforced_for_raw_inconsistent_rows(self):
        self.set_flags(complete_store_orders=True, refund_store_orders=True, accept_task_submissions=True, reject_task_submissions=True)
        for field in ("complete_store_orders", "refund_store_orders", "accept_task_submissions", "reject_task_submissions"):
            self.assertFalse(caps.can_capability(self.limited, field))
        self.set_flags(view_store_orders=True, view_task_submissions=True)
        for field in ("complete_store_orders", "refund_store_orders", "accept_task_submissions", "reject_task_submissions"):
            self.assertTrue(caps.can_capability(self.limited, field))

    def test_form_requires_marker_strict_values_and_prerequisites(self):
        self.assertEqual(set(SupervisorCapabilitiesForm().fields), {*caps.GRANULAR_FIELDS, "confirm", "granular_permissions_present", "support_permissions_present"})
        self.assertFalse(SupervisorCapabilitiesForm({"confirm": "yes", "manage_store": "yes"}).is_valid())
        for field in caps.GRANULAR_FIELDS:
            for value in ("on", "true", ["yes", "yes"]):
                form = SupervisorCapabilitiesForm({"confirm": "yes", "granular_permissions_present": "yes", field: value})
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)
        self.assertFalse(SupervisorCapabilitiesForm({"confirm": "yes", "granular_permissions_present": "yes", "accept_task_submissions": "yes"}).is_valid())

    def test_new_save_persists_explicit_details_without_raising_legacy_flags(self):
        response = self.client.post(self.permission_url(), {"confirm": "yes", "granular_permissions_present": "yes", "view_task_submissions": "yes"})
        self.assertEqual(response.status_code, 302)
        self.capability.refresh_from_db()
        self.assertTrue(self.capability.view_task_submissions)
        self.assertFalse(self.capability.accept_task_submissions)
        self.assertFalse(self.capability.reject_task_submissions)
        self.assertFalse(self.capability.follow_tasks)
        self.assertTrue(caps.can_follow_tasks(self.limited))

    def test_missing_marker_post_no_change(self):
        before = list(SupervisorCapability.objects.values())
        self.assertEqual(self.client.post(self.permission_url(), {"confirm": "yes", "manage_store": "yes"}).status_code, 400)
        self.assertEqual(list(SupervisorCapability.objects.values()), before)

    def test_one_query_display_context_matches_action_guards(self):
        self.set_flags(manage_store=True, view_store_orders=False, follow_tasks=True, reject_task_submissions=False)
        with CaptureQueriesContext(connection) as queries:
            permissions = caps.granular_permissions(self.limited)
        self.assertEqual(len(queries), 1)
        for field in caps.GRANULAR_FIELDS:
            self.assertEqual(permissions["can_" + field], caps.can_capability(self.limited, field))

    def test_products_only_does_not_query_or_render_student_orders(self):
        self.order()
        self.set_flags(manage_store_products=True)
        with CaptureQueriesContext(connection) as queries:
            response = self.limited_client.get(reverse("participants:store_management"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.a[0].user.full_name)
        self.assertNotIn("pending_orders", response.context)
        self.assertFalse(any('"participants_storeorder"' in q["sql"] for q in queries))
        self.assertContains(response, "إضافة منتج جديد")
        self.assertEqual(self.limited_client.post(reverse("participants:store_management"), {"action": "complete", "order_id": 1}).status_code, 403)

    def test_complete_and_refund_independent(self):
        url = reverse("participants:store_management")
        order = self.order()
        self.set_flags(view_store_orders=True, complete_store_orders=True)
        self.assertEqual(self.limited_client.post(url, {"action": "refund", "order_id": order.pk}).status_code, 403)
        self.assertEqual(self.limited_client.post(url, {"action": "complete", "order_id": order.pk}).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, "completed")
        self.set_flags(complete_store_orders=False, refund_store_orders=True)
        self.assertEqual(self.limited_client.post(url, {"action": "complete", "order_id": order.pk}).status_code, 403)
        self.assertEqual(self.limited_client.post(url, {"action": "refund", "order_id": order.pk}).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, "refunded")

    def test_task_view_only_cannot_write_and_hides_review_forms(self):
        submission = self.task()
        self.set_flags(view_task_submissions=True)
        url = reverse("participants:weekly_task_review")
        response = self.limited_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'class="accept-form"')
        self.assertNotContains(response, 'class="reject-form"')
        for action in ("accept", "reject", "return_for_revision", "revise_grade", "set_featured"):
            self.assertEqual(self.limited_client.post(url, {"action": action, "submission_id": submission.pk}).status_code, 403)
        submission.refresh_from_db()
        self.assertEqual(submission.status, "pending")

    def test_accept_only_and_reject_only(self):
        url = reverse("participants:weekly_task_review")
        for allowed, forbidden in (("accept", "reject"), ("reject", "accept")):
            submission = self.task()
            self.set_flags(view_task_submissions=True, accept_task_submissions=allowed == "accept", reject_task_submissions=allowed == "reject")
            response = self.limited_client.get(url)
            self.assertContains(response, f'class="{allowed}-form"')
            self.assertNotContains(response, f'class="{forbidden}-form"')
            self.assertEqual(self.limited_client.post(url, {"action": forbidden, "submission_id": submission.pk}).status_code, 403)
            self.assertEqual(self.limited_client.post(url, {"action": allowed, "submission_id": submission.pk}).status_code, 302)
            submission.refresh_from_db()
            self.assertEqual(submission.status, "accepted" if allowed == "accept" else "rejected")

    def test_student_actions_separate_in_basic_list_and_endpoints(self):
        for field, route in (("add_students", "add_participant"), ("edit_students", "participant_edit"), ("deactivate_students", "participant_delete")):
            self.set_flags(**{name: name == field for name in caps.STUDENT_FIELDS})
            response = self.limited_client.get(reverse("participants:student_management"))
            self.assertEqual(response.status_code, 200)
            for other, other_route in (("add_students", "add_participant"), ("edit_students", "participant_edit"), ("deactivate_students", "participant_delete")):
                url = reverse("participants:" + other_route, kwargs={"pk": self.a[0].pk} if other_route != "add_participant" else None)
                self.assertEqual(self.limited_client.get(url).status_code, 200 if other == field else 403)
                if other != field:
                    self.assertEqual(self.limited_client.post(url, {"confirm": "yes"}).status_code, 403)

    def test_revocation_disable_and_role_change_do_not_keep_cached_grants(self):
        self.set_flags(manage_store=True, follow_tasks=True, manage_students=True)
        stale = User.objects.select_related("limited_capabilities").get(pk=self.limited.pk)
        caps.revoke_capabilities(stale, self.general)
        for field in caps.GRANULAR_FIELDS:
            self.assertFalse(caps.can_capability(stale, field))
        self.capability.refresh_from_db()
        self.assertTrue(all(getattr(self.capability, field) is False for field in caps.GRANULAR_FIELDS))
        self.set_flags(view_task_submissions=True)
        User.objects.filter(pk=self.limited.pk).update(is_active=False)
        self.assertFalse(caps.can_follow_tasks(stale))
        User.objects.filter(pk=self.limited.pk).update(is_active=True, role=Role.PARTICIPANT)
        self.assertFalse(caps.can_follow_tasks(stale))

    def test_grade_policy_independent_and_view_only_not_sufficient(self):
        self.set_flags(view_task_submissions=True)
        SupervisorTaskGradePermission.objects.create(supervisor=self.limited, enabled=True, granted_by=self.general)
        self.assertFalse(caps.can_edit_task_grades(self.limited))
        self.set_flags(accept_task_submissions=True)
        self.assertTrue(caps.can_edit_task_grades(self.limited))
        SupervisorTaskGradePermission.objects.filter(supervisor=self.limited).update(enabled=False)
        self.assertFalse(caps.can_edit_task_grades(self.limited))

    def test_general_system_group_defaults_unchanged(self):
        for actor in (self.general, self.system):
            self.assertTrue(all(caps.can_capability(actor, field) for field in caps.STORE_FIELDS + caps.TASK_FIELDS + caps.STUDENT_FIELDS))
        self.assertTrue(caps.can_manage_support_tickets(self.general))
        self.assertFalse(caps.can_manage_support_tickets(self.system))
        self.assertTrue(caps.can_view_store_orders(self.group_supervisor))
        self.assertTrue(caps.can_view_task_submissions(self.group_supervisor))
        self.assertFalse(caps.can_complete_store_orders(self.group_supervisor))
        self.assertFalse(caps.can_add_students(self.group_supervisor))
