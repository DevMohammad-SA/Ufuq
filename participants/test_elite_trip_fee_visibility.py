"""Synthetic regression tests for the frozen elite-trip fee visibility option.

Only local synthetic test fixtures are used. Real HTTP routes exercise draft saves,
approval, invitation/review, saved consent, archival detail and simulation.
"""
import hashlib
import subprocess
import tempfile
from pathlib import Path

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import elite_trips as services
from .models import EliteTrip, GuardianTripConsent
from .test_elite_trip_consents import EliteTripFixtureMixin, trip_models


class EliteTripFeeVisibilityTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=3)

    def setUp(self):
        self.client.force_login(self.general)

    def draft_data(self, trip, **changes):
        defaults = {"selected_ids": [str(self.a[0].pk), str(self.b[0].pk)],
                    "student_visibility": "all", "require_attachment": "", "attachment_label": "",
                    "hide_fee": ""}
        defaults.update(changes)
        return super().draft_data(trip, **defaults)

    def simulation_url(self, participant, route, obj=None):
        return reverse("participants:student_simulation", kwargs={
            "student_pk": participant.pk,
            "student_path": self.url(route, obj).lstrip("/"),
        })

    @staticmethod
    def response_text(response):
        return response.content.decode("utf-8")

    def test_model_default_checkbox_and_draft_fee_round_trip_and_toggle(self):
        trip = self.create_trip()
        self.assertFalse(trip.hide_fee)
        self.assertEqual(EliteTrip._meta.get_field("hide_fee").default, False)
        self.save_trip(trip, fee="321.45")
        page = self.client.get(self.url("elite_trip_edit", trip))
        self.assertContains(page, 'name="hide_fee"')
        self.assertContains(page, "إخفاء الرسوم من الاستمارة")
        self.assertContains(page, 'value="321.45"')

        self.save_trip(trip, fee="321.45", hide_fee="on")
        self.assertTrue(trip.hide_fee)
        self.assertEqual(str(trip.fee), "321.45")
        page = self.client.get(self.url("elite_trip_edit", trip))
        self.assertContains(page, 'name="hide_fee"')
        self.assertContains(page, 'value="321.45"')
        self.save_trip(trip, fee="321.45", hide_fee="")
        self.assertFalse(trip.hide_fee)
        self.assertEqual(str(trip.fee), "321.45")

    def test_hidden_fee_may_be_blank_for_approval_but_visible_fee_may_not(self):
        hidden = self.create_trip()
        self.save_trip(hidden, fee="", hide_fee="on")
        self.assertIsNone(hidden.fee)
        self.approve_trip(hidden)
        self.assertTrue(hidden.snapshot["trip"]["hide_fee"])
        self.assertEqual(hidden.snapshot["trip"]["fee"], "")

        visible = self.create_trip()
        self.save_trip(visible, fee="", hide_fee="")
        before = self.domain_state()
        response = self.client.post(self.url("elite_trip_review", visible), {
            "action": "approve", "confirm": "yes", "version": str(visible.version),
        })
        self.assertIn(response.status_code, (200, 400))
        self.assertEqual(visible.status, "draft")
        self.assertEqual(self.domain_state(), before)

    def test_negative_decimal_duplicate_and_invalid_checkbox_are_atomic_even_hidden(self):
        trip = self.create_trip()
        self.save_trip(trip, fee="321.45", hide_fee="on")
        cases = ({"fee": "-0.01", "hide_fee": "on"},
                 {"fee": "321.45", "hide_fee": ["on", "on"]},
                 {"fee": "321.45", "hide_fee": ["on", "perhaps"]},
                 {"fee": "1.001", "hide_fee": "on"})
        for change in cases:
            with self.subTest(change=change):
                before = self.domain_state()
                response = self.client.post(self.url("elite_trip_edit", trip), self.draft_data(trip, **change))
                self.assertIn(response.status_code, (200, 400, 409))
                if response.status_code == 200:
                    self.assertTrue(response.context["form"].errors)
                self.assertEqual(self.domain_state(), before)

    def test_visible_zero_remains_free_and_visible_positive_amount_is_preserved(self):
        free = self.approved_trip(fee="0.00", hide_fee="")
        self.assertEqual(free.snapshot["trip"]["fee"], "0.00")
        student = self.login(self.a[0].user)
        page = student.get(self.url("trip_invitation", self.nomination(free)))
        self.assertContains(page, "مجانية")
        paid = self.approved_trip(fee="321.45", hide_fee="")
        self.assertEqual(paid.snapshot["trip"]["fee"], "321.45")

    def test_approval_freezes_hidden_setting_and_direct_model_mutation_cannot_unhide_consent(self):
        trip = self.approved_trip(fee="321.45", hide_fee="on")
        snapshot, fingerprint = trip.snapshot, trip.snapshot_sha256
        self.assertTrue(snapshot["trip"]["hide_fee"])
        self.assertEqual(snapshot["trip"]["fee"], "321.45")
        EliteTrip.objects.filter(pk=trip.pk).update(hide_fee=False, fee="999.99")
        trip.refresh_from_db()
        self.assertEqual(services.trip_data(trip), snapshot["trip"])
        self.assertEqual(trip.snapshot_sha256, fingerprint)
        self.assertNotContains(self.client.get(self.url("elite_trip_review", trip)), "999.99")
        before = self.domain_state()
        self.client.get(self.url("elite_trip_review", trip))
        self.assertEqual(self.domain_state(), before)

    def test_hidden_fee_is_absent_from_invitation_review_saved_detail_and_archival_pdf(self):
        trip = self.approved_trip(fee="321.45", hide_fee="on")
        nomination = self.nomination(trip)
        student = self.login(self.a[0].user)
        invitation = student.get(self.url("trip_invitation", nomination))
        self.assertEqual(invitation.status_code, 200)
        self.assertNotContains(invitation, "رسوم المشاركة")
        self.assertNotContains(invitation, "321.45")
        self.assertNotContains(invitation, "مجانية")

        _, payload, review = self.review_reply(nomination, client=student)
        self.assertNotContains(review, "رسوم المشاركة")
        self.assertNotContains(review, "321.45")
        self.assertNotContains(review, "مجانية")
        consent, final = self.final_reply(nomination, **{
            key: value for key, value in payload.items()
            if key in ("decision", "guardian_name", "guardian_relation", "notes", "declaration_accepted", "signature")
        })
        self.assertIn(final.status_code, (200, 302))
        detail_url = self.url("trip_consent_detail", consent)
        detail = student.get(detail_url)
        self.assertEqual(detail.status_code, 200)
        for response in (detail,):
            self.assertNotContains(response, "رسوم المشاركة")
            self.assertNotContains(response, "321.45")
            self.assertNotContains(response, "مجانية")

        # Exercise the actual local renderer and extract its text; no URL fetch or
        # application endpoint is involved in this engine-level render.
        from .elite_trip_pdf import render_consent_pdf
        context = services.consent_document_context(consent)
        pdf = render_consent_pdf(context)
        self.assertTrue(pdf.startswith(b"%PDF-"))
        with tempfile.TemporaryDirectory(prefix="synthetic-fee-pdf-") as directory:
            source = Path(directory) / "consent.pdf"
            source.write_bytes(pdf)
            extracted = subprocess.run(["pdftotext", str(source), "-"], check=True,
                                       capture_output=True, timeout=30).stdout.decode("utf-8")
        self.assertNotIn("321.45", extracted)
        self.assertNotIn("مجانية", extracted)
        self.assertNotIn("رسوم المشاركة", extracted)

        shown_trip = self.approved_trip(fee="321.45", hide_fee="")
        shown_consent, _ = self.final_reply(self.nomination(shown_trip))
        shown_pdf = render_consent_pdf(services.consent_document_context(shown_consent))
        with tempfile.TemporaryDirectory(prefix="synthetic-visible-fee-pdf-") as directory:
            source = Path(directory) / "consent.pdf"
            source.write_bytes(shown_pdf)
            shown_text = subprocess.run(["pdftotext", str(source), "-"], check=True,
                                        capture_output=True, timeout=30).stdout.decode("utf-8")
        self.assertIn("321.45", shown_text)

        response = self.client.post(self.url("elite_trip_responses", trip), {
            "action": "close", "confirm": "yes", "version": str(trip.version),
        })
        self.assertIn(response.status_code, (200, 302))
        archived = student.get(detail_url)
        self.assertEqual(archived.status_code, 200)
        self.assertNotContains(archived, "321.45")
        self.assertNotContains(archived, "مجانية")

    def test_general_review_shows_hidden_status_but_not_amount_and_student_copy_has_no_meta(self):
        trip = self.approved_trip(fee="321.45", hide_fee="on")
        admin_review = self.client.get(self.url("elite_trip_review", trip))
        self.assertContains(admin_review, "ظهور الرسوم في الاستمارة")
        self.assertContains(admin_review, "مخفية")
        self.assertNotContains(admin_review, "321.45")
        student_copy = self.login(self.a[0].user).get(self.url("trip_invitation", self.nomination(trip)))
        self.assertNotContains(student_copy, "ظهور الرسوم في الاستمارة")
        self.assertNotContains(student_copy, "321.45")

    def test_real_reads_for_invitation_and_student_simulation_make_no_writes_and_match_policy(self):
        hidden = self.approved_trip(fee="321.45", hide_fee="on")
        shown = self.approved_trip(fee="321.45", hide_fee="")
        student = self.login(self.a[0].user)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            hidden_invitation = student.get(self.url("trip_invitation", self.nomination(hidden)))
            hidden_simulation = self.client.get(self.simulation_url(self.a[0], "trip_invitation", self.nomination(hidden)))
            shown_invitation = student.get(self.url("trip_invitation", self.nomination(shown)))
            shown_simulation = self.client.get(self.simulation_url(self.a[0], "trip_invitation", self.nomination(shown)))
        for response in (hidden_invitation, hidden_simulation):
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "321.45")
            self.assertNotContains(response, "رسوم المشاركة")
        for response in (shown_invitation, shown_simulation):
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "321.45")
        for query in captured:
            self.assertNotRegex(query["sql"], r"(?i)^\s*(INSERT|UPDATE|DELETE|REPLACE)\b")
        self.assertEqual(self.domain_state(), before)

    def test_legacy_snapshot_without_hide_fee_keeps_fee_visible_without_hash_or_consent_rewrite(self):
        trip = self.approved_trip(fee="321.45", hide_fee="")
        _, _, _, _ = trip_models()
        trip.snapshot["trip"].pop("hide_fee", None)
        trip.snapshot_sha256 = services.digest(trip.snapshot)
        EliteTrip.objects.filter(pk=trip.pk).update(snapshot=trip.snapshot, snapshot_sha256=trip.snapshot_sha256)
        before_hash = trip.snapshot_sha256
        nomination = self.nomination(trip)
        student = self.login(self.a[0].user)
        before = self.domain_state()
        invitation = student.get(self.url("trip_invitation", nomination))
        self.assertContains(invitation, "رسوم المشاركة")
        self.assertContains(invitation, "321.45")
        self.assertEqual(self.domain_state(), before)
        consent, _ = self.final_reply(nomination)
        saved_hash = consent.trip_sha256
        saved_content_hash = consent.content_sha256
        signature_hash = consent.signature_sha256
        signature = bytes(consent.signature)
        self.assertEqual(saved_hash, before_hash)
        self.assertNotIn("hide_fee", trip.snapshot["trip"])
        before = self.domain_state()
        detail = student.get(self.url("trip_consent_detail", consent))
        self.assertContains(detail, "رسوم المشاركة")
        self.assertContains(detail, "321.45")
        trip.refresh_from_db(); consent.refresh_from_db()
        self.assertEqual(trip.snapshot_sha256, before_hash)
        self.assertNotIn("hide_fee", trip.snapshot["trip"])
        self.assertEqual(consent.trip_sha256, saved_hash)
        self.assertEqual(consent.content_sha256, saved_content_hash)
        self.assertEqual(consent.signature_sha256, signature_hash)
        self.assertEqual(bytes(consent.signature), signature)
        self.assertEqual(self.domain_state(), before)

    def test_review_and_final_flow_preserve_nonfee_fields_when_hidden(self):
        trip = self.approved_trip(fee="321.45", hide_fee="on")
        nomination = self.nomination(trip)
        student = self.login(self.a[0].user)
        before = self.domain_state()
        _, payload, review = self.review_reply(nomination, client=student,
            guardian_name="ولي مصطنع", guardian_relation="father", notes="ملاحظة مصطنعة")
        self.assertContains(review, "ولي مصطنع")
        self.assertContains(review, "ملاحظة مصطنعة")
        self.assertNotContains(review, "321.45")
        self.assertEqual(self.domain_state(), before)
        payload.update(action="submit", confirm="yes")
        final = student.post(self.url("trip_invitation", nomination), payload)
        self.assertIn(final.status_code, (200, 302))
        saved = GuardianTripConsent.objects.get(nomination=nomination)
        self.assertEqual(saved.guardian_name, "ولي مصطنع")
        self.assertEqual(saved.notes, "ملاحظة مصطنعة")
        self.assertEqual(saved.trip_sha256, trip.snapshot_sha256)
        self.assertNotContains(student.get(self.url("trip_consent_detail", saved)), "321.45")
