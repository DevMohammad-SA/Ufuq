"""Direct return corrections: optional feedback, confirmed delta and unchanged guards."""
import datetime
import re
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role, User
from .models import (
    Group, Participant, PointsLedgerEntry, SupervisorCapability,
    SupervisorTaskGradePermission, TaskGradeRevision, TaskReviewPermission,
    TaskSubmission, WeeklyTask,
)
from .task_grading import GradeRevisionForm, revise_submission_grade
from .test_task_review_lists_preview import PreviewMarkup
from .views import apply_points_delta


class TaskGradeReturnedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.general = User.objects.create_user(username="returned-grade-general", role=Role.GENERAL_SUPERVISOR)
        cls.reviewer = User.objects.create_user(username="returned-grade-group", role=Role.GROUP_SUPERVISOR)
        cls.limited = User.objects.create_user(username="returned-grade-limited", role=Role.LIMITED_SUPERVISOR)
        cls.student = User.objects.create_user(username="returned-grade-student", role=Role.PARTICIPANT)
        cls.group = Group.objects.create(name="بيئة اختبار الإعادة النهائية")
        cls.group.supervisor.add(cls.reviewer)
        cls.participant = Participant.objects.create(
            user=cls.student, group=cls.group, points=100, miles=1000, purchase_points=100,
        )
        cls.task = WeeklyTask.objects.create(
            title="مهمة الإعادة النهائية", description="وصف محفوظ", allowed_formats="pdf,text",
            require_all_formats=True, is_active=True, due_date=datetime.date.today(),
        )
        cls.submission = TaskSubmission.objects.create(
            task=cls.task, participant=cls.participant, status="accepted", award_value=10,
            points_awarded=True, file="task_submissions/return-synthetic.pdf", text_content="عمل محفوظ",
            reviewed_by=cls.general, reviewed_at=timezone.now(),
            rejection_reason="سبب سابق", revision_note="ملاحظة سابقة", reopened_for_resubmission=True,
        )
        TaskSubmission.objects.filter(pk=cls.submission.pk).update(
            submitted_at=timezone.now() - datetime.timedelta(days=5),
        )
        cls.submission.refresh_from_db()
        cls.url = reverse("participants:weekly_task_review")

    def data(self, **extra):
        self.submission.refresh_from_db()
        return {
            "action": "revise_grade", "submission_id": str(self.submission.pk),
            "review_version": self.submission.grade_revision_token, "grade": "returned", **extra,
        }

    def call(self, actor=None, data=None, **extra):
        request = RequestFactory().post(self.url, self.data(**extra) if data is None else data)
        request.user = actor or self.general
        return revise_submission_grade(request)

    def snapshot(self):
        return {
            model._meta.label: list(model.objects.order_by("pk").values())
            for model in (Participant, TaskSubmission, WeeklyTask, TaskGradeRevision, PointsLedgerEntry)
        }

    def set_grade(self, grade):
        award = {"accepted": 10, "featured": 12, "rejected": 0}[grade]
        TaskSubmission.objects.filter(pk=self.submission.pk).update(
            status="accepted" if grade == "featured" else grade,
            is_featured=grade == "featured", award_value=award, points_awarded=award > 0,
            revision_note="ملاحظة سابقة", rejection_reason="سبب سابق", reviewed_at=timezone.now(),
        )
        self.submission.refresh_from_db()
        return award

    def test_accepted_featured_rejected_return_with_and_without_feedback_once(self):
        # Roll back each tiny case so counts and balances stay independently testable.
        from django.db import transaction
        for grade in ("accepted", "featured", "rejected"):
            for reason in (None, "", " \t\n ", "  أضف مثالًا <script> ثم أعد الإرسال.  "):
                with self.subTest(grade=grade, reason=reason), transaction.atomic():
                    old_award = self.set_grade(grade)
                    original = TaskSubmission.objects.values().get(pk=self.submission.pk)
                    payload = self.data(**({} if reason is None else {"reason": reason}))
                    with patch("participants.views.apply_points_delta", wraps=apply_points_delta) as apply:
                        self.assertTrue(self.call(data=payload)[0])
                        self.assertEqual(apply.call_count, int(old_award > 0))
                    self.submission.refresh_from_db()
                    note = (reason or "").strip()
                    self.assertEqual(self.submission.status, "returned")
                    self.assertEqual(self.submission.revision_note, note)
                    self.assertEqual(self.submission.rejection_reason, "")
                    self.assertEqual(self.submission.award_value, 0)
                    self.assertFalse(self.submission.is_featured)
                    self.assertFalse(self.submission.points_awarded)
                    self.assertEqual(self.submission.reviewed_by_id, self.general.pk)
                    self.assertNotEqual(self.submission.reviewed_at, original["reviewed_at"])
                    for field in ("task_id", "participant_id", "file", "text_content", "submitted_at", "reopened_for_resubmission"):
                        self.assertEqual(getattr(self.submission, field) if field != "file" else self.submission.file.name, original[field])
                    self.participant.refresh_from_db()
                    self.assertEqual(
                        (self.participant.points, self.participant.miles, self.participant.purchase_points),
                        (100 - old_award, 1000 - old_award * 10, 100 - old_award),
                    )
                    audit = TaskGradeRevision.objects.get()
                    self.assertEqual((audit.old_award, audit.new_award, audit.new_status), (old_award, 0, "returned"))
                    self.assertIn("سبب سابق", audit.reason)
                    self.assertIn("ملاحظة سابقة", audit.reason)
                    if note:
                        self.assertIn(note, audit.reason)
                    ledger = list(PointsLedgerEntry.objects.all())
                    self.assertEqual(len(ledger), int(old_award > 0))
                    if ledger:
                        self.assertEqual(ledger[0].points_delta, -old_award)
                        self.assertEqual(ledger[0].event_date, timezone.localdate(original["submitted_at"]))
                        self.assertEqual(ledger[0].source, PointsLedgerEntry.Source.WEEKLY_TASK)
                    after = self.snapshot()
                    self.assertFalse(self.call(data=payload)[0])  # old version
                    self.assertEqual(self.snapshot(), after)
                    self.assertTrue(self.call(**({} if reason is None else {"reason": reason}))[0])  # same new decision
                    self.assertEqual(self.snapshot(), after)
                    transaction.set_rollback(True)

    def test_other_grades_still_require_non_whitespace_reason_and_feedback_is_bounded(self):
        for grade in ("accepted", "featured", "rejected"):
            for reason in (None, "", " \t\n "):
                fields = {"grade": grade, **({} if reason is None else {"reason": reason})}
                form = GradeRevisionForm(fields)
                self.assertFalse(form.is_valid(), fields)
                self.assertIn("reason", form.errors)
        self.assertTrue(GradeRevisionForm({"grade": "returned", "reason": "ط" * 2000}).is_valid())
        for fields in ({"reason": "ط" * 2001}, {"reason": ["", "ملاحظة"]}, {"grade": ["returned", "accepted"]}):
            before = self.snapshot()
            self.assertFalse(self.call(**fields)[0])
            self.assertEqual(self.snapshot(), before)

    def test_unknown_previous_award_requires_confirmation_even_for_return(self):
        TaskSubmission.objects.filter(pk=self.submission.pk).update(award_value=None, points_awarded=None)
        before = self.snapshot()
        self.assertFalse(self.call()[0])
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.call(previous_award="12")[0])
        self.assertEqual(TaskGradeRevision.objects.get().old_award, 12)
        self.assertEqual(PointsLedgerEntry.objects.get().points_delta, -12)

    def test_return_after_deadline_or_inactive_is_rejected_even_if_admin_reopened(self):
        for active, due in ((True, datetime.date.today() - datetime.timedelta(days=1)), (False, datetime.date.today())):
            with self.subTest(active=active):
                WeeklyTask.objects.filter(pk=self.task.pk).update(is_active=active, due_date=due)
                before = self.snapshot()
                saved, message = self.call()
                self.assertFalse(saved)
                self.assertIn("لا يمكن إعادة", message)
                self.assertEqual(self.snapshot(), before)

    def test_accept_and_reject_corrections_remain_allowed_after_deadline(self):
        WeeklyTask.objects.filter(pk=self.task.pk).update(is_active=False, due_date=datetime.date.today() - datetime.timedelta(days=1))
        self.assertTrue(self.call(grade="rejected", reason="قرار رفض موثق")[0])
        self.assertTrue(self.call(grade="accepted", reason="قرار قبول موثق")[0])
        self.submission.refresh_from_db()
        self.assertEqual((self.submission.status, self.submission.award_value), ("accepted", 10))
        self.assertTrue(self.submission.reopened_for_resubmission)

    def test_stale_version_and_pending_never_write_return_correction(self):
        before = self.snapshot()
        self.assertFalse(self.call(review_version="")[0])
        self.assertEqual(self.snapshot(), before)
        TaskSubmission.objects.filter(pk=self.submission.pk).update(status="pending")
        before = self.snapshot()
        self.assertFalse(self.call()[0])
        self.assertEqual(self.snapshot(), before)

    def test_permission_and_scope_are_required_for_return_without_reason(self):
        TaskReviewPermission.objects.create(supervisor=self.reviewer, enabled=True)
        before = self.snapshot()
        with self.assertRaises(PermissionDenied):
            self.call(actor=self.reviewer)
        self.assertEqual(self.snapshot(), before)
        permission = SupervisorTaskGradePermission.objects.create(supervisor=self.reviewer, enabled=True)
        self.client.force_login(self.reviewer)
        self.assertContains(self.client.get(self.url), 'value="returned"')
        permission.enabled = False
        permission.save(update_fields=["enabled"])
        self.assertEqual(self.client.post(self.url, self.data()).status_code, 403)
        self.assertEqual(self.snapshot(), before)
        permission.enabled = True
        permission.save(update_fields=["enabled"])
        self.group.supervisor.remove(self.reviewer)
        with self.assertRaises(Http404):
            self.call(actor=self.reviewer)
        self.assertEqual(self.snapshot(), before)

    def test_scope_is_rechecked_after_participant_lock(self):
        TaskReviewPermission.objects.create(supervisor=self.reviewer, enabled=True)
        SupervisorTaskGradePermission.objects.create(supervisor=self.reviewer, enabled=True)
        outside = Group.objects.create(name="خارج نطاق الإعادة")
        from django.db.models.query import QuerySet
        original = QuerySet.select_for_update

        def move_after_submission_lock(query, *args, **kwargs):
            if query.model is Participant:
                Participant.objects.filter(pk=self.participant.pk).update(group=outside)
            return original(query, *args, **kwargs)

        before = self.snapshot()
        with patch.object(QuerySet, "select_for_update", new=move_after_submission_lock):
            with self.assertRaises(Http404):
                self.call(actor=self.reviewer)
        self.assertEqual(self.snapshot(), before)

    def test_limited_needs_edit_permission_and_still_cannot_return_pending_initially(self):
        SupervisorCapability.objects.create(supervisor=self.limited, follow_tasks=True)
        self.client.force_login(self.limited)
        before = self.snapshot()
        self.assertEqual(self.client.post(self.url, self.data()).status_code, 403)
        self.assertEqual(self.snapshot(), before)
        SupervisorTaskGradePermission.objects.create(supervisor=self.limited, enabled=True)
        page = self.client.get(self.url)
        self.assertContains(page, 'value="returned"')
        self.assertNotContains(page, 'value="return_for_revision"')
        self.assertEqual(self.client.post(self.url, self.data()).status_code, 302)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, "returned")
        TaskSubmission.objects.filter(pk=self.submission.pk).update(status="pending")
        before = self.snapshot()
        self.assertEqual(self.client.post(self.url, {"action": "return_for_revision", "submission_id": self.submission.pk}).status_code, 403)
        self.assertEqual(self.snapshot(), before)

    def test_list_and_preview_source_have_optional_return_and_closed_task_guard(self):
        self.client.force_login(self.general)
        for active, due, disabled in (
            (True, datetime.date.today(), False),
            (True, datetime.date.today() - datetime.timedelta(days=1), True),
            (False, datetime.date.today(), True),
        ):
            WeeklyTask.objects.filter(pk=self.task.pk).update(is_active=active, due_date=due)
            page = self.client.get(self.url, {"task": self.task.pk})
            row = re.search(r'<tr[^>]+data-submission="' + str(self.submission.pk) + r'"[^>]*>(.*?)</tr>', page.content.decode(), re.S).group(1)
            markup = PreviewMarkup(row)
            option = next(attrs for tag, attrs in markup.elements if tag == "option" and attrs.get("value") == "returned")
            self.assertEqual("disabled" in option, disabled)
            reason = next(attrs for tag, attrs in markup.elements if tag == "textarea" and attrs.get("name") == "reason")
            self.assertNotIn("required", reason)  # JS conditionally requires it only for non-return grades.
            self.assertEqual(reason["maxlength"], "2000")
            for name in ("csrfmiddlewaretoken", "submission_id", "review_version"):
                self.assertTrue(any(attrs.get("name") == name for _, attrs in markup.elements))
        TaskSubmission.objects.filter(pk=self.submission.pk).update(status="pending")
        WeeklyTask.objects.filter(pk=self.task.pk).update(is_active=True)
        page = self.client.get(self.url, {"task": self.task.pk})
        markup = PreviewMarkup(page.content.decode())
        note = next(attrs for tag, attrs in markup.elements if tag == "textarea" and attrs.get("name") == "revision_note")
        self.assertNotIn("required", note)
        self.assertEqual(note["maxlength"], "2000")

    def test_native_csrf_post_and_student_visible_note_do_not_change_work_or_deadline(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.general)
        before = self.snapshot()
        payload = self.data(reason="  أضف مثالًا <script>  ")
        self.assertEqual(client.post(self.url, payload).status_code, 403)
        self.assertEqual(self.snapshot(), before)
        page = client.get(self.url)
        token = next(attrs["value"] for tag, attrs in PreviewMarkup(page.content.decode()).elements if attrs.get("name") == "csrfmiddlewaretoken")
        response = client.post(self.url + f"?status=accepted&task={self.task.pk}", {**payload, "csrfmiddlewaretoken": token})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.url + f"?status=accepted&task={self.task.pk}")
        self.client.force_login(self.student)
        page = self.client.get(reverse("participants:task_submission"))
        self.assertContains(page, "أضف مثالًا &lt;script&gt;")
        self.assertNotContains(page, "أضف مثالًا <script>")
        self.task.refresh_from_db()
        self.assertEqual(self.task.due_date, datetime.date.today())
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.text_content, "عمل محفوظ")

    def test_return_does_not_create_student_extension_if_deadline_passes(self):
        TaskSubmission.objects.filter(pk=self.submission.pk).update(reopened_for_resubmission=False)
        self.assertTrue(self.call()[0])
        WeeklyTask.objects.filter(pk=self.task.pk).update(due_date=datetime.date.today() - datetime.timedelta(days=1))
        self.client.force_login(self.student)
        before = self.snapshot()
        response = self.client.post(reverse("participants:task_submission"), {
            "task_id": self.task.pk, "chosen_format": "text", "text_content": "رفع متأخر",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.snapshot(), before)
