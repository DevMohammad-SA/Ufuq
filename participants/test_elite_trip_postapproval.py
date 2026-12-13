"""Published-trip regressions using synthetic, disposable test databases only.

Reuse plain fixture helpers, never imported TestCase classes. Ordinary tests use
real services, ORM, signing and HTTP. The PDF test captures the actual endpoint's
HTML and renders it in a bounded fresh interpreter. PostgreSQL races require an
explicit local UFUQ_TEST_DB_NAME, distinct backends and bounded real row locks.
"""
import base64
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from types import ModuleType
from unittest import mock, skipUnless
from urllib.parse import urljoin

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from accounts.models import Role, User
from . import elite_trips as services
from . import elite_trip_followup as followup
from . import trip_notifications as notifications
from .models import EliteTrip, EliteTripAudit, EliteTripNotification, GuardianTripConsent, Group, Participant
from .test_elite_trip_consents import _NATIVE_SCRIPT
from .test_elite_trip_options_attachments import TripOptionsFixtureMixin, reviewed_fields


def update_services():
    # Resolve at execution time: backend and UI may be implemented in parallel.
    from . import elite_trip_updates
    return elite_trip_updates


class PublishedTripFixtureMixin(TripOptionsFixtureMixin):
    def update_data(self, trip, **changes):
        data = {"action": "update", "version": str(trip.version), "confirm": "yes",
                "student_visibility": trip.student_visibility,
                "selected_ids": [str(pk) for pk in trip.nominations.filter(is_selected=True)
                                 .values_list("participant_id", flat=True)]}
        data.update(changes)
        return data

    def update(self, trip, **changes):
        result = update_services().update_published_trip(self.general, trip.pk,
                                                       self.update_data(trip, **changes))
        trip.refresh_from_db()
        return result

    def post_update(self, trip, **changes):
        return self.client.post(self.url("elite_trip_manage", trip), self.update_data(trip, **changes))

    def selected_ids(self, trip):
        return set(trip.nominations.filter(is_selected=True).values_list("participant_id", flat=True))

    def event_recipients(self, trip, version=None):
        query = EliteTripNotification.objects.filter(nomination__trip=trip,
                                                    trip_version=version or trip.version)
        return set(query.values_list("nomination__participant_id", flat=True))

    def assert_rejected(self, trip, **changes):
        before = self.domain_state()
        with self.assertRaises(ValidationError):
            self.update(trip, **changes)
        self.assertEqual(self.domain_state(), before)

    def history(self, trip):
        return (deepcopy(trip.snapshot), trip.snapshot_sha256,
                list(GuardianTripConsent.objects.filter(nomination__trip=trip).order_by("pk").values()))

    def assert_history(self, trip, before):
        trip.refresh_from_db()
        self.assertEqual(self.history(trip), before)


class EliteTripPostApprovalTests(PublishedTripFixtureMixin, TestCase):
    def test_published_rows_are_read_only_live_candidates_not_automatic_nominations(self):
        trip = self.approved_trip(student_visibility="selected")
        newcomer = self.make_student("pub-candidate", self.group_a, 333)
        User.objects.filter(pk=self.a[0].user_id).update(is_active=False)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            rows = update_services().published_trip_rows(trip)
        self.assertTrue(all(isinstance(row, dict) for row in rows))
        by_id = {row["participant_id"]: row for row in rows}
        self.assertIn(newcomer.pk, by_id)
        self.assertFalse(by_id[newcomer.pk]["is_selected"])
        self.assertTrue(by_id[self.a[0].pk]["is_selected"])
        self.assertFalse(by_id[self.a[0].pk]["eligible"])
        self.assertFalse(trip.nominations.filter(participant=newcomer).exists())
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_promote_existing_frozen_unselected_preserves_primary_key_and_other_choices(self):
        trip = self.approved_trip(student_visibility="selected")
        nomination = self.nomination(trip, self.a[1])
        before = self.history(trip)
        version = trip.version
        self.update(trip, selected_ids=[str(p.pk) for p in (self.a[0], self.a[1], self.b[0])])
        nomination.refresh_from_db()
        self.assertTrue(nomination.is_selected)
        self.assertTrue(nomination.frozen_member)
        self.assertEqual(trip.nominations.get(participant=self.a[1]).pk, nomination.pk)
        self.assertIsNotNone(nomination.notified_at)
        self.assertEqual(self.selected_ids(trip), {self.a[0].pk, self.a[1].pk, self.b[0].pk})
        self.assertEqual(trip.version, version + 1)
        self.assertEqual(self.event_recipients(trip), {self.a[1].pk})
        audit = EliteTripAudit.objects.get(trip=trip, event="published_updated")
        self.assertEqual(audit.actor_id, self.general.pk)
        self.assertEqual(audit.data["version"], trip.version)
        self.assert_history(trip, before)

    def test_new_student_add_creates_only_selected_new_row_and_freezes_current_metadata(self):
        trip = self.approved_trip()
        added = self.make_student("published-add", self.group_a, 401)
        untouched = self.make_student("pub-uncreated", self.group_a, 999)
        before = self.history(trip)
        count = trip.nominations.count()
        self.update(trip, selected_ids=[str(p.pk) for p in (self.a[0], self.b[0], added)])
        nomination = self.nomination(trip, added)
        self.assertTrue(nomination.is_selected and nomination.frozen_member)
        self.assertEqual(nomination.student_name, added.user.full_name)
        self.assertEqual(nomination.group_name, self.group_a.name)
        self.assertEqual(nomination.group_snapshot_id, self.group_a.pk)
        self.assertEqual(nomination.points_snapshot, 401)
        self.assertIsNotNone(nomination.rank_snapshot)
        self.assertEqual(trip.nominations.count(), count + 1)
        self.assertFalse(trip.nominations.filter(participant=untouched).exists())
        self.assertEqual(self.event_recipients(trip), {added.pk})
        self.assert_history(trip, before)

    def test_nonfrozen_staged_row_can_be_added_after_current_transfer_into_original_scope(self):
        trip = self.approved_trip(scope_group=str(self.group_a.pk), selected_ids=[str(self.a[0].pk)])
        staged = self.nomination(trip, self.b[1])
        self.assertFalse(staged.frozen_member)
        Participant.objects.filter(pk=self.b[1].pk).update(group=self.group_a, points=444)
        before = self.history(trip)
        self.update(trip, selected_ids=[str(self.a[0].pk), str(self.b[1].pk)])
        staged.refresh_from_db()
        self.assertEqual(staged.pk, self.nomination(trip, self.b[1]).pk)
        self.assertTrue(staged.is_selected and staged.frozen_member)
        self.assertEqual(staged.group_snapshot_id, self.group_a.pk)
        self.assertEqual(staged.points_snapshot, 444)
        self.assert_history(trip, before)

    def test_all_scope_accepts_new_environment_without_changing_original_snapshot(self):
        trip = self.approved_trip()
        group = Group.objects.create(name="بيئة جديدة مصطنعة بعد الاعتماد")
        newcomer = self.make_student("pub-new-group", group, 200)
        before = self.history(trip)
        self.update(trip, selected_ids=[str(p.pk) for p in (self.a[0], self.b[0], newcomer)])
        self.assertTrue(self.nomination(trip, newcomer).frozen_member)
        self.assertEqual(self.nomination(trip, newcomer).group_snapshot_id, group.pk)
        self.assert_history(trip, before)
        response = self.client.get(self.url("elite_trip_responses", trip), {"group": str(group.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual({g["id"] for g in response.context["groups"]},
                         {self.group_a.pk, self.group_b.pk, group.pk})
        self.assertEqual({row["participant_id"] for row in response.context["rows"]}, {newcomer.pk})

    def test_selected_to_all_notifies_unselected_frozen_and_changed_selected_only(self):
        trip = self.approved_trip(student_visibility="selected")
        self.update(trip, student_visibility="all", selected_ids=[str(self.a[1].pk), str(self.b[0].pk)])
        self.assertEqual(self.event_recipients(trip),
                         {p.pk for p in (self.a[0], self.a[1], self.a[2], self.b[1], self.b[2])})
        self.assertFalse(EliteTripNotification.objects.filter(nomination__trip=trip,
            nomination__participant=self.b[0], trip_version=trip.version).exists())
        for p in self.a + self.b:
            self.assertContains(self.login(p.user).get(self.url("student_trips")), trip.title)
        self.assertEqual(EliteTripAudit.objects.filter(trip=trip, event="published_updated").count(), 1)

    def test_all_to_selected_never_emits_hidden_audience_events(self):
        trip = self.approved_trip(student_visibility="all")
        self.update(trip, student_visibility="selected", selected_ids=[str(self.a[1].pk), str(self.b[0].pk)])
        self.assertEqual(self.event_recipients(trip), {self.a[1].pk})
        self.assertEqual(self.login(self.a[0].user).get(self.url("trip_notifications")).json()["notifications"], [])
        self.assertNotContains(self.login(self.a[0].user).get(self.url("student_trips")), trip.title)
        self.assertContains(self.login(self.a[1].user).get(self.url("student_trips")), trip.title)

    def test_remove_every_selection_is_allowed_and_hidden_students_receive_no_event(self):
        trip = self.approved_trip(student_visibility="selected")
        version = trip.version
        self.update(trip, selected_ids=[])
        self.assertEqual(self.selected_ids(trip), set())
        self.assertEqual(trip.version, version + 1)
        self.assertEqual(trip.status, "approved")
        self.assertEqual(self.event_recipients(trip), set())
        self.assertEqual(EliteTripAudit.objects.filter(trip=trip, event="published_updated").count(), 1)
        self.assertEqual(services.pending_trip_invitation_count(self.a[0].user), 0)

    def test_frozen_identity_points_rank_reason_never_refresh_on_selection_change(self):
        trip = self.approved_trip()
        nomination = self.nomination(trip, self.a[1])
        fields = ("student_name", "group_name", "group_snapshot_id", "points_snapshot", "rank_snapshot", "reason")
        frozen = {field: getattr(nomination, field) for field in fields}
        Participant.objects.filter(pk=self.a[1].pk).update(group=self.group_b, points=7777)
        User.objects.filter(pk=self.a[1].user_id).update(full_name="اسم حالي لا يستبدل التاريخ")
        Group.objects.filter(pk=self.group_a.pk).update(name="اسم بيئة متغير مصطنع")
        before = self.history(trip)
        self.update(trip, selected_ids=[str(p.pk) for p in (self.a[0], self.a[1], self.b[0])])
        nomination.refresh_from_db()
        self.assertEqual({field: getattr(nomination, field) for field in fields}, frozen)
        self.assert_history(trip, before)

    def test_already_selected_ineligible_can_be_kept_and_explicitly_removed(self):
        trip = self.approved_trip(student_visibility="selected")
        User.objects.filter(pk=self.a[0].user_id).update(is_active=False, is_staff=True)
        before = self.domain_state()
        self.update(trip)
        self.assertEqual(self.domain_state(), before, "Historical selected members do not make a no-op invalid")
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        self.assertFalse(self.nomination(trip).is_selected)
        self.assertTrue(self.nomination(trip).frozen_member)
        self.assert_rejected(trip, selected_ids=[str(self.a[0].pk), str(self.b[0].pk)])

    def test_original_scope_controls_readd_not_mutable_trip_scope_or_historical_membership(self):
        trip = self.approved_trip(scope_group=str(self.group_a.pk), selected_ids=[str(self.a[0].pk)])
        Participant.objects.filter(pk=self.a[0].pk).update(group=self.group_b)
        self.update(trip)
        self.update(trip, selected_ids=[])
        EliteTrip.objects.filter(pk=trip.pk).update(scope_group=self.group_b)
        trip.refresh_from_db()
        self.assert_rejected(trip, selected_ids=[str(self.a[0].pk)])
        self.assert_rejected(trip, selected_ids=[str(self.b[1].pk)])

    def test_add_rejects_outside_scope_disabled_staff_superuser_wrong_role_and_ungrouped(self):
        trip = self.approved_trip(scope_group=str(self.group_a.pk), selected_ids=[str(self.a[0].pk)])
        staff = self.make_student("published-staff", self.group_a, 100)
        root = self.make_student("published-root", self.group_a, 100)
        User.objects.filter(pk=staff.user_id).update(is_staff=True)
        User.objects.filter(pk=root.user_id).update(is_superuser=True)
        for participant in (self.b[1], self.inactive, staff, root, self.wrong_role, self.ungrouped):
            with self.subTest(participant=participant.pk):
                self.assert_rejected(trip, selected_ids=[str(self.a[0].pk), str(participant.pk)])

    def test_duplicate_bad_unknown_and_scalar_selection_ids_are_atomic(self):
        trip = self.approved_trip()
        cases = [[str(self.a[0].pk)] * 2, ["999999999"], ["0"], ["-1"], ["١"],
                 ["1 OR 1=1"], ["9223372036854775808"], [""], "1", None]
        for selected in cases:
            with self.subTest(selected=selected):
                self.assert_rejected(trip, selected_ids=selected)

    def test_http_duplicate_scalar_fields_reject_without_writes(self):
        trip = self.approved_trip()
        for name, values in (("version", [str(trip.version)] * 2), ("confirm", ["yes", "yes"]),
                             ("student_visibility", ["all", "selected"]), ("action", ["update", "update"])):
            with self.subTest(field=name):
                before = self.domain_state()
                response = self.post_update(trip, **{name: values})
                self.assertEqual(response.status_code, 400)
                self.assert_private(response)
                self.assertEqual(self.domain_state(), before)

    def test_confirm_visibility_and_version_validation_are_atomic(self):
        trip = self.approved_trip()
        for change in ({"confirm": ""}, {"confirm": "no"}, {"confirm": None},
                       {"student_visibility": "everyone"}, {"student_visibility": ""},
                       {"version": "0"}, {"version": "invalid"}, {"version": str(trip.version + 1)}):
            with self.subTest(change=change):
                self.assert_rejected(trip, **change)
        for change in ({"title": "عنوان محقون"}, {"scope_group": str(self.group_b.pk)},
                       {"date": "2029-01-01"}, {"require_attachment": "on"},
                       {"attachment_label": "بديل غير مسموح"}, {"snapshot_sha256": "0" * 64},
                       {f"reason_{self.a[0].pk}": "سبب تاريخي محقون"}):
            with self.subTest(frozen_field=change):
                self.assert_rejected(trip, **change)
        for missing in ("version", "confirm", "student_visibility"):
            data = self.update_data(trip)
            data.pop(missing)
            before = self.domain_state()
            with self.assertRaises(ValidationError):
                update_services().update_published_trip(self.general, trip.pk, data)
            self.assertEqual(self.domain_state(), before)

    def test_reordered_full_set_noop_keeps_version_audit_events_and_timestamp(self):
        trip = self.approved_trip()
        before = self.domain_state()
        self.update(trip, selected_ids=[str(self.b[0].pk), str(self.a[0].pk)])
        self.assertEqual(self.domain_state(), before)
        response = self.post_update(trip)
        self.assertIn(response.status_code, (200, 302))
        self.assert_private(response)
        self.assertEqual(self.domain_state(), before)

    def test_stale_update_even_noop_cannot_overwrite_current_set(self):
        trip = self.approved_trip()
        old_version = trip.version
        self.update(trip, selected_ids=[str(self.a[1].pk), str(self.b[0].pk)])
        self.assert_rejected(trip, version=str(old_version))
        response = self.post_update(trip, version=str(old_version), selected_ids=[str(self.a[0].pk)])
        self.assertIn(response.status_code, (400, 409))
        self.assertEqual(self.selected_ids(trip), {self.a[1].pk, self.b[0].pk})

    def test_notification_failure_rolls_back_selection_new_row_version_and_audit(self):
        trip = self.approved_trip()
        newcomer = self.make_student("published-rollback", self.group_a, 500)
        before = self.domain_state()
        with mock.patch.object(EliteTripNotification, "save",
                               side_effect=RuntimeError("synthetic notification persistence failure")) as fail:
            with self.assertRaises(RuntimeError):
                self.update(trip, selected_ids=[str(self.a[0].pk), str(self.b[0].pk), str(newcomer.pk)])
        self.assertTrue(fail.called, "Failure injection must reach actual event persistence")
        self.assertEqual(self.domain_state(), before)

    def test_legacy_review_binding_and_content_hash_unchanged_without_published_updates(self):
        trip = self.approved_trip()
        nomination = self.nomination(trip)
        student, payload, review = self.review_reply(nomination)
        payload.update(reviewed_fields(review), action="submit", confirm="yes")
        form = services.consent_form(trip, payload, allow_reviewed_attachment=True)
        self.assertTrue(form.is_valid(), form.errors)
        content = services.consent_payload(form)
        binding = signing.loads(payload["review_token"], salt=services.REVIEW_SALT)
        self.assertEqual(binding, {"user": self.a[0].user_id, "nomination": nomination.pk,
                                  "trip": trip.snapshot_sha256, "payload": services.digest(content)})
        self.assertEqual(student.post(self.url("trip_invitation", nomination), payload).status_code, 302)
        consent = GuardianTripConsent.objects.get(nomination=nomination)
        self.assertEqual(consent.content_sha256, services.digest({"binding": binding, "payload": content}))

    def test_first_update_versions_new_review_and_rejects_preupdate_review(self):
        trip = self.approved_trip()
        nomination = self.nomination(trip)
        student, old, _ = self.review_reply(nomination)
        self.update(trip, student_visibility="selected")
        before = self.domain_state()
        response = student.post(self.url("trip_invitation", nomination), old)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.domain_state(), before)
        nomination.refresh_from_db()
        _, fresh, review = self.review_reply(nomination, client=student)
        fresh.update(reviewed_fields(review), action="submit", confirm="yes")
        binding = signing.loads(fresh["review_token"], salt=services.REVIEW_SALT)
        self.assertEqual(binding["trip_version"], trip.version)
        self.assertEqual(binding["trip"], trip.snapshot_sha256)
        self.assertEqual(student.post(self.url("trip_invitation", nomination), fresh).status_code, 302)
        form = services.consent_form(trip, fresh, allow_reviewed_attachment=True)
        self.assertTrue(form.is_valid())
        self.assertEqual(GuardianTripConsent.objects.get(nomination=nomination).content_sha256,
                         services.digest({"binding": binding, "payload": services.consent_payload(form)}))

    def test_remove_readd_same_nomination_invalidates_old_review_without_response_replacement(self):
        trip = self.approved_trip(student_visibility="selected")
        nomination = self.nomination(trip)
        student, old, _ = self.review_reply(nomination)
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        self.assertEqual(student.post(self.url("trip_invitation", nomination), old).status_code, 404)
        self.update(trip, selected_ids=[str(self.a[0].pk), str(self.b[0].pk)])
        self.assertEqual(self.nomination(trip).pk, nomination.pk)
        before = self.domain_state()
        self.assertEqual(student.post(self.url("trip_invitation", nomination), old).status_code, 400)
        self.assertEqual(self.domain_state(), before)
        nomination.refresh_from_db()
        _, fresh, _ = self.review_reply(nomination, client=student)
        self.assertEqual(student.post(self.url("trip_invitation", nomination), fresh).status_code, 302)
        self.assertEqual(GuardianTripConsent.objects.filter(nomination=nomination).count(), 1)

    def test_removed_consented_selected_card_is_one_archive_only_card_with_own_safe_row(self):
        trip = self.approved_trip(student_visibility="selected")
        consent, _ = self.final_reply(self.nomination(trip))
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        cards = services.student_trip_cards(self.a[0].user)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["consent_id"], consent.pk)
        self.assertTrue(card["has_response"])
        self.assertFalse(card["is_selected"] or card["can_reply"])
        self.assertEqual(card["invitation_url"], "")
        self.assertEqual(card["consent_url"], self.url("trip_consent_detail", consent))
        self.assertEqual({row["participant_id"] for row in card["trip"].snapshot["rows"]}, {self.a[0].pk})
        student = self.login(self.a[0].user)
        page = student.get(self.url("student_trips"))
        self.assertContains(page, self.url("trip_consent_detail", consent))
        self.assertNotContains(page, self.url("trip_invitation", self.nomination(trip)))
        self.assertNotContains(page, self.b[0].user.full_name)
        self.assertEqual(services.pending_trip_invitation_count(self.a[0].user), 0)

    def test_removed_all_visibility_card_keeps_response_link_and_hides_historic_nominated_event(self):
        trip = self.approved_trip()
        consent, _ = self.final_reply(self.nomination(trip))
        old_event = EliteTripNotification.objects.get(nomination=self.nomination(trip), kind="nominated")
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        cards = services.student_trip_cards(self.a[0].user)
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0]["has_response"])
        self.assertEqual(cards[0]["consent_url"], self.url("trip_consent_detail", consent))
        self.assertEqual(cards[0]["invitation_url"], "")
        student = self.login(self.a[0].user)
        result = student.get(self.url("trip_notifications")).json()
        self.assertNotIn(old_event.pk, {event["id"] for event in result["notifications"]})
        self.assertEqual({event["kind"] for event in result["notifications"]}, {"not_nominated"})
        before = self.domain_state()
        self.assertEqual(student.post(self.url("trip_notification_read", old_event), {"action": "read"}).status_code, 404)
        self.assertEqual(self.domain_state(), before)

    def test_existing_signed_attachment_survives_remove_readd_and_cannot_be_replaced(self):
        trip = self.attachment_trip(student_visibility="selected")
        consent, student, old = self.attachment_reply(trip)
        nomination = self.nomination(trip)
        before = self.history(trip)
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        self.assertEqual(student.get(self.url("trip_consent_detail", consent)).status_code, 200)
        attachment = student.get(self.url("trip_consent_attachment", consent))
        self.assertEqual(attachment.status_code, 200)
        self.assertEqual(attachment.content, bytes(consent.attachment))
        self.assert_private(attachment)
        self.update(trip, selected_ids=[str(self.a[0].pk), str(self.b[0].pk)])
        self.assertEqual(self.nomination(trip).pk, nomination.pk)
        self.assert_history(trip, before)
        state = self.domain_state()
        response = student.post(self.url("trip_invitation", nomination), {**old, "notes": "استبدال ممنوع مصطنع"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.domain_state(), state)
        self.assertEqual(GuardianTripConsent.objects.filter(nomination=nomination).count(), 1)

    def test_archive_direct_detail_attachment_and_actual_pdf_survive_hidden_and_closed(self):
        trip = self.attachment_trip(student_visibility="selected")
        consent, owner, _ = self.attachment_reply(trip)
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        before = self.history(trip)
        engine = mock.MagicMock()
        engine.HTML.return_value.write_pdf.return_value = b"%PDF-1.7 synthetic\n%%EOF"
        urls = ModuleType("weasyprint.urls")
        class Resource:
            def __init__(self, url, body=None, headers=None):
                self.url, self.body, self.headers = url, body, headers or {}
        urls.URLFetcherResponse = Resource
        fonts = ModuleType("weasyprint.text.fonts")
        fonts.FontConfiguration = lambda: None
        with mock.patch.dict(sys.modules, {"weasyprint": engine, "weasyprint.urls": urls,
                "weasyprint.text": ModuleType("weasyprint.text"), "weasyprint.text.fonts": fonts}):
            state = self.domain_state()
            with CaptureQueriesContext(connection) as captured:
                for client in (self.client, owner):
                    for route in ("trip_consent_detail", "trip_consent_attachment", "trip_consent_pdf"):
                        response = client.get(self.url(route, consent))
                        self.assertEqual(response.status_code, 200)
                        self.assert_private(response)
                for route in ("student_trips", "dashboard", "trip_notifications"):
                    response = owner.get(self.url(route))
                    self.assertEqual(response.status_code, 200)
                    self.assert_private(response)
                response = owner.get(self.url("trip_invitation", self.nomination(trip)))
                self.assertEqual(response.status_code, 404)
                self.assert_private(response)
            self.assert_no_writes(captured)
            self.assertEqual(self.domain_state(), state)
            kwargs = engine.HTML.call_args.kwargs
            html, fetcher = kwargs["string"], kwargs["url_fetcher"]
            base_url = kwargs.get("base_url", "")
            resources = {}
            emitted = set(re.findall(r'(?:src|href)=["\']([^"\']+)', html))
            emitted.update(re.findall(r'url\(["\']?([^\)"\']+)', html))
            for raw in emitted:
                url = urljoin(base_url, raw)
                result = fetcher(url)
                if isinstance(result, dict):
                    body = result.get("string")
                    if body is None:
                        file_obj = result["file_obj"]
                        try:
                            body = file_obj.read()
                        finally:
                            file_obj.close()
                    mime = result.get("mime_type", "application/octet-stream")
                else:
                    body = result.body
                    mime = result.headers.get("Content-Type", "application/octet-stream")
                resources[url] = {"body": base64.b64encode(body).decode(), "mime": mime}
            native = subprocess.run([sys.executable, "-c", _NATIVE_SCRIPT], text=True,
                input=json.dumps({"html": html, "base_url": base_url, "resources": resources}),
                capture_output=True, timeout=45)
            self.assertEqual(native.returncode, 0, native.stderr[-3000:])
            pdf = base64.b64decode(json.loads(native.stdout)["pdf"])
            self.assertTrue(pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF"))
            response = self.client.post(self.url("elite_trip_responses", trip),
                {"action": "close", "version": str(trip.version), "confirm": "yes"})
            self.assertEqual(response.status_code, 302)
            for route in ("trip_consent_detail", "trip_consent_attachment", "trip_consent_pdf"):
                self.assertEqual(owner.get(self.url(route, consent)).status_code, 200)
        self.assert_history(trip, before)
        trip.refresh_from_db()
        self.assertEqual(self.client.post(self.url("elite_trip_responses", trip),
            {"action": "cancel", "version": str(trip.version), "confirm": "yes"}).status_code, 302)
        for route in ("trip_consent_detail", "trip_consent_attachment", "trip_consent_pdf"):
            self.assertEqual(owner.get(self.url(route, consent)).status_code, 404)
        self.assertEqual(self.client.get(self.url("trip_consent_detail", consent)).status_code, 200)

    def test_archive_current_role_flags_owner_idor_and_lazy_revocation_are_enforced(self):
        trip = self.attachment_trip(student_visibility="selected")
        consent, owner, _ = self.attachment_reply(trip)
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        for user in (self.a[1].user, self.group_supervisor, self.limited, self.system):
            client = self.login(user)
            for route in ("trip_consent_detail", "trip_consent_pdf", "trip_consent_attachment"):
                with self.subTest(role=user.role, route=route):
                    response = client.get(self.url(route, consent))
                    self.assertIn(response.status_code, (403, 404))
                    self.assert_private(response)
        for change in ({"is_staff": True}, {"is_superuser": True}, {"is_active": False},
                       {"role": Role.LIMITED_SUPERVISOR}):
            with self.subTest(change=change):
                User.objects.filter(pk=self.a[0].user_id).update(role=Role.PARTICIPANT,
                    is_active=True, is_staff=False, is_superuser=False)
                query = services.scoped_consents(self.a[0].user)
                User.objects.filter(pk=self.a[0].user_id).update(**change)
                self.assertFalse(query.filter(pk=consent.pk).exists())
                self.assertFalse(services.scoped_consents(self.a[0].user).filter(pk=consent.pk).exists())
                for route in ("trip_consent_detail", "trip_consent_attachment", "trip_consent_pdf"):
                    self.assertIn(owner.get(self.url(route, consent)).status_code, (302, 403, 404))

    def test_new_nomination_safe_context_falls_back_to_own_row_without_roster_leak(self):
        trip = self.approved_trip(student_visibility="selected")
        newcomer = self.make_student("published-safe-new", self.group_a, 42)
        self.update(trip, selected_ids=[str(p.pk) for p in (self.a[0], self.b[0], newcomer)])
        cards = services.student_trip_cards(newcomer.user)
        self.assertEqual(len(cards), 1)
        safe = cards[0]["trip"]
        self.assertEqual({row["participant_id"] for row in safe.snapshot["rows"]}, {newcomer.pk})
        self.assertEqual(safe.snapshot["rows"][0]["student_name"], newcomer.user.full_name)
        page = self.login(newcomer.user).get(self.url("trip_invitation", self.nomination(trip, newcomer)))
        self.assertEqual(page.status_code, 200)
        self.assertEqual({row["participant_id"] for row in page.context["trip"].snapshot["rows"]}, {newcomer.pk})
        self.assertNotContains(page, self.a[0].user.full_name)

    def test_filtered_notifications_drive_attention_and_reject_historic_wrong_kind_read(self):
        trip = self.approved_trip()
        nomination = self.nomination(trip, self.a[1])
        historic = EliteTripNotification.objects.get(nomination=nomination, kind="not_nominated")
        self.update(trip, selected_ids=[str(self.a[0].pk), str(self.a[1].pk), str(self.b[0].pk)])
        self.final_reply(self.nomination(trip, self.a[1]))
        student = self.login(self.a[1].user)
        current = EliteTripNotification.objects.get(nomination=nomination, trip_version=trip.version)
        self.assertEqual(student.post(self.url("trip_notification_read", current), {"action": "read"}).status_code, 302)
        result = student.get(self.url("trip_notifications")).json()
        self.assertNotIn(historic.pk, {event["id"] for event in result["notifications"]})
        self.assertEqual(result["unread_count"], 0)
        self.assertEqual(result["attention_count"], 0)
        self.assertEqual(notifications.trip_attention_count(self.a[1].user), 0)
        before = self.domain_state()
        self.assertEqual(student.post(self.url("trip_notification_read", historic), {"action": "read"}).status_code, 404)
        self.assertEqual(self.domain_state(), before)

    def test_hidden_unselected_without_response_has_no_card_invitation_notification_or_attention(self):
        trip = self.approved_trip()
        self.update(trip, student_visibility="selected", selected_ids=[str(self.b[0].pk)])
        student = self.login(self.a[0].user)
        before = self.domain_state()
        self.assertEqual(services.student_trip_cards(self.a[0].user), [])
        self.assertEqual(student.get(self.url("trip_invitation", self.nomination(trip))).status_code, 404)
        self.assertEqual(student.get(self.url("trip_notifications")).json(),
                         {"ok": True, "notifications": [], "unread_count": 0, "attention_count": 0})
        for route in ("dashboard", "student_trips"):
            self.assertNotContains(student.get(self.url(route)), trip.title)
        self.assertEqual(self.domain_state(), before)

    def test_responses_kpis_count_active_only_and_label_removed_archive_rows(self):
        trip = self.approved_trip(student_visibility="selected")
        consent, _ = self.final_reply(self.nomination(trip), notes="ملاحظة أرشيف مصطنعة")
        self.final_reply(self.nomination(trip, self.b[0]), decision="no")
        self.update(trip, selected_ids=[str(self.a[1].pk), str(self.b[0].pk)])
        response = self.client.get(self.url("elite_trip_responses", trip))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["kpis"], {"selected": 2, "answered": 1, "yes": 0, "no": 1, "pending": 1})
        self.assertEqual({row["participant_id"] for row in response.context["active_rows"]},
                         {self.a[1].pk, self.b[0].pk})
        archived = response.context["archived_rows"]
        self.assertEqual({row["participant_id"] for row in archived}, {self.a[0].pk})
        self.assertEqual(archived[0]["consent_id"], consent.pk)
        self.assertContains(response, "أُزيل ترشيحهم")
        self.assertContains(response, self.url("trip_consent_detail", consent))

    def test_environment_followup_remains_current_selected_narrow_and_never_archive_or_guardian(self):
        trip = self.approved_trip(student_visibility="selected",
                                  selected_ids=[str(p.pk) for p in self.a + self.b])
        consent, _ = self.final_reply(self.nomination(trip), guardian_name="ولي أرشيف خاص مصطنع",
                                     notes="سر أرشيف مصطنع")
        self.update(trip, selected_ids=[str(p.pk) for p in self.a[1:] + self.b])
        Participant.objects.filter(pk=self.a[1].pk).update(group=self.group_b)
        reader = self.login(self.group_supervisor)
        response = reader.get(self.url("elite_trip_responses", trip))
        self.assertEqual(response.status_code, 200)
        self.assertEqual({row["student_code"] for row in response.context["rows"]}, {f"P{self.a[2].pk}"})
        self.assertNotContains(response, consent.guardian_name)
        self.assertNotContains(response, consent.notes)
        self.assertNotContains(response, self.url("trip_consent_detail", consent))
        with self.assertRaises(KeyError):
            response.context["archived_rows"]
        for row in response.context["rows"]:
            for key in ("guardian_name", "guardian_relation", "notes", "signature", "points", "rank"):
                self.assertNotIn(key, row)
        query = followup.scoped_nominations(self.group_supervisor)
        self.group_a.supervisor.remove(self.group_supervisor)
        self.assertFalse(query.exists())
        self.assertEqual(reader.get(self.url("elite_trip_responses", trip)).status_code, 404)

    def test_manage_get_is_private_read_only_and_only_approved_open_trips_accept_update(self):
        trip = self.approved_trip()
        path = self.url("elite_trip_manage", trip)
        self.assertEqual(path, self.url("elite_trip_list") + f"{trip.pk}/manage/")
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path, self.update_data(trip, selected_ids=[]))
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        for status in ("draft", "closed", "cancelled"):
            with self.subTest(status=status):
                EliteTrip.objects.filter(pk=trip.pk).update(status=status)
                trip.refresh_from_db()
                self.assert_rejected(trip, selected_ids=[])
                before = self.domain_state()
                response = self.post_update(trip, selected_ids=[])
                self.assertIn(response.status_code, (400, 404, 409))
                self.assert_private(response)
                self.assertEqual(self.domain_state(), before)

    def test_manage_permissions_csrf_and_stale_actor_revocation_before_mutation(self):
        trip = self.approved_trip()
        for user in (self.system, self.group_supervisor, self.limited, self.a[0].user):
            client = self.login(user)
            before = self.domain_state()
            for method in (client.get, client.post):
                response = method(self.url("elite_trip_manage", trip), self.update_data(trip, selected_ids=[]))
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)
            with self.assertRaises(PermissionDenied):
                update_services().update_published_trip(user, trip.pk, self.update_data(trip, selected_ids=[]))
            self.assertEqual(self.domain_state(), before)
        response = self.login(self.general, csrf=True).post(self.url("elite_trip_manage", trip),
                                                          self.update_data(trip, selected_ids=[]))
        self.assertEqual(response.status_code, 403)
        self.assert_private(response)
        self.assertEqual(Client().get(self.url("elite_trip_manage", trip)).status_code, 302)
        User.objects.filter(pk=self.general.pk).update(role=Role.LIMITED_SUPERVISOR)
        before = self.domain_state()
        with self.assertRaises(PermissionDenied):
            self.update(trip, selected_ids=[])
        self.assertEqual(self.post_update(trip, selected_ids=[]).status_code, 403)
        self.assertEqual(self.domain_state(), before)


@skipUnless(connection.vendor == "postgresql" and connection.features.has_select_for_update
            and os.environ.get("UFUQ_TEST_DB_NAME")
            and connection.settings_dict.get("HOST") == "/var/run/postgresql",
            "Requires dedicated explicitly named local PostgreSQL test database and real row locks")
class EliteTripPostApprovalConcurrencyTests(PublishedTripFixtureMixin, TransactionTestCase):
    def setUp(self):
        self.seed(roster_size=3)
        self.client.force_login(self.general)
        self.trip = self.approved_trip(student_visibility="selected")

    def race(self, clients, paths, payloads):
        barrier = Barrier(2)
        locks = [[], []]
        def worker(index):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SET statement_timeout = '15s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                reached = False
                def observe(execute, sql, params, many, context):
                    nonlocal reached
                    if "FOR " in sql and "UPDATE" in sql:
                        locks[index].append(sql)
                        if not reached:
                            reached = True
                            barrier.wait(timeout=8)
                    return execute(sql, params, many, context)
                with connection.execute_wrapper(observe):
                    response = clients[index].post(paths[index], payloads[index])
                return pid, response.status_code
            finally:
                connection.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(worker, index) for index in range(2)]
            results = [job.result(timeout=25) for job in jobs]
        self.assertEqual(len({pid for pid, _ in results}), 2)
        self.assertTrue(all(locks), "Both workers must attempt actual row locks")
        return [status for _, status in results]

    def test_two_old_update_forms_have_one_winner_one_version_and_one_audit(self):
        clients = [self.login(self.general), self.login(self.general2)]
        version = self.trip.version
        payloads = [self.update_data(self.trip, selected_ids=[str(self.a[i + 1].pk)]) for i in range(2)]
        path = self.url("elite_trip_manage", self.trip)
        statuses = self.race(clients, [path, path], payloads)
        self.assertEqual(sum(status in (200, 302) for status in statuses), 1)
        self.assertTrue(all(status in (200, 302, 400, 409) for status in statuses))
        winner = next(index for index, status in enumerate(statuses) if status in (200, 302))
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.version, version + 1)
        self.assertEqual(self.selected_ids(self.trip), {self.a[winner + 1].pk})
        self.assertEqual(EliteTripAudit.objects.filter(trip=self.trip, event="published_updated").count(), 1)
        self.assertEqual(self.event_recipients(self.trip), {self.a[winner + 1].pk})

    def test_remove_racing_final_never_creates_reply_after_removal_and_keeps_existing_archive(self):
        nomination = self.nomination(self.trip)
        student, payload, _ = self.review_reply(nomination)
        before = self.history(self.trip)[:2]
        statuses = self.race([self.login(self.general), student],
            [self.url("elite_trip_manage", self.trip), self.url("trip_invitation", nomination)],
            [self.update_data(self.trip, selected_ids=[str(self.b[0].pk)]), payload])
        self.assertIn(statuses[0], (200, 302))
        self.assertIn(statuses[1], (200, 302, 400, 403, 404, 409))
        self.trip.refresh_from_db()
        self.assertFalse(self.nomination(self.trip).is_selected)
        self.assertEqual(self.history(self.trip)[:2], before)
        responses = GuardianTripConsent.objects.filter(nomination=nomination)
        self.assertEqual(responses.count(), int(statuses[1] in (200, 302)))
        state = self.domain_state()
        self.assertEqual(student.post(self.url("trip_invitation", nomination), payload).status_code, 404)
        self.assertEqual(self.domain_state(), state)
        if responses.exists():
            self.assertEqual(student.get(self.url("trip_consent_detail", responses.get())).status_code, 200)
