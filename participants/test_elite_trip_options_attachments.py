"""Synthetic options/attachment regressions; run only with config.test_settings.

Reuse the plain fixture mixin, never import another module's TestCase classes.
Ordinary tests exercise actual forms, ORM, signing, middleware and HTTP endpoints.
Only deliberate failure/revocation injection wraps real application operations.
"""
import base64
import hashlib
import io
import re
import tempfile
import time
from html import unescape
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw, PngImagePlugin
from django import forms
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import QueryDict
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from accounts.models import Role, User
from . import elite_trips as services
from . import trip_notifications as notifications
from .elite_trip_forms import GuardianTripConsentForm
from .models import EliteTrip, EliteTripNotification, GuardianTripConsent, Participant
from .test_elite_trip_consents import EliteTripFixtureMixin, signature_png, trip_models


MIB = 1024 * 1024


def image_file(fmt="PNG", *, name=None, mime=None, metadata=False, animated=False):
    image = Image.new("RGB", (420, 240), "white")
    ImageDraw.Draw(image).rectangle((20, 20, 250, 180), fill="navy")
    stream = io.BytesIO()
    options = {}
    if metadata and fmt == "PNG":
        info = PngImagePlugin.PngInfo()
        info.add_text("private-source", "synthetic metadata must disappear")
        options["pnginfo"] = info
    if animated:
        options.update(save_all=True, append_images=[Image.new("RGB", image.size, "red")], duration=100, loop=0)
    image.save(stream, format=fmt, **options)
    extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[fmt]
    return SimpleUploadedFile(name or "synthetic-private-proof." + extension,
        stream.getvalue(), content_type=mime or "image/" + ("jpeg" if fmt == "JPEG" else fmt.lower()))


def pdf_file(*, pages=1, encrypted=False, active=False):
    from pypdf import PdfWriter
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=300, height=400)
    if encrypted:
        writer.encrypt("synthetic-password")
    if active:
        writer.add_js("app.alert('synthetic active document');")
    stream = io.BytesIO()
    writer.write(stream)
    return SimpleUploadedFile("synthetic-proof.pdf", stream.getvalue(), content_type="application/pdf")


def reviewed_fields(response):
    """Send exactly the server-rendered hidden fields, not the original upload."""
    result = {}
    for tag in re.findall(r"<input\b[^>]*>", response.content.decode(), re.I):
        attrs = dict(re.findall(r'''([\w-]+)=["']([^"']*)["']''', tag))
        if attrs.get("type", "").lower() == "hidden" and attrs.get("name"):
            result[attrs["name"]] = unescape(attrs.get("value", ""))
    return result


def data_url_parts(value):
    prefix, encoded = value.split(",", 1)
    return base64.b64decode(encoded, validate=True), prefix[5:].split(";", 1)[0]


def response_body(response):
    return b"".join(response.streaming_content) if response.streaming else response.content


class TripOptionsFixtureMixin(EliteTripFixtureMixin):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=3)

    def setUp(self):
        self.client.force_login(self.general)

    def draft_data(self, trip, **changes):
        defaults = {"selected_ids": [str(self.a[0].pk), str(self.b[0].pk)],
                    "student_visibility": "all", "require_attachment": "", "attachment_label": ""}
        defaults.update(changes)
        return super().draft_data(trip, **defaults)

    def attachment_trip(self, **changes):
        options = {"require_attachment": "on", "attachment_label": "إثبات مصطنع"}
        options.update(changes)
        return self.approved_trip(**options)

    def attachment_review(self, trip, participant=None, upload=None, **changes):
        nomination = self.nomination(trip, participant)
        student = self.login(nomination.participant.user)
        before = self.domain_state()
        data = self.consent_data(**changes)
        data["attachment"] = upload if upload is not None else image_file(metadata=True)
        response = student.post(self.url("trip_invitation", nomination), data)
        self.assertEqual(response.status_code, 200, response.content[:500])
        fields = reviewed_fields(response)
        self.assertTrue(fields.get("review_token"), response.content[:700])
        self.assertTrue(fields.get("attachment_data"), response.content[:700])
        self.assertTrue(fields.get("signature"))
        self.assertEqual(self.domain_state(), before, "Review must not persist a consent, blob, event or audit")
        self.assert_private(response)
        fields.update(action="submit", confirm="yes")
        return student, nomination, fields, response

    def attachment_reply(self, trip, participant=None, **changes):
        student, nomination, fields, _ = self.attachment_review(trip, participant, **changes)
        response = student.post(self.url("trip_invitation", nomination), fields)
        self.assertIn(response.status_code, (200, 302), response.content[:500])
        consent = GuardianTripConsent.objects.get(nomination=nomination)
        return consent, student, fields

    def assert_no_blob_select(self, captured):
        for row in captured:
            sql = row["sql"]
            if not re.match(r"\s*SELECT\b", sql, re.I):
                continue
            projection = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.I)[0]
            self.assertNotRegex(projection, r'''["`]participants_guardiantripconsent["`]\.["`]attachment["`]''', sql)

    def assert_guarded_blob_select(self, captured):
        # A single scoped SELECT returning no rows loads no blob. It is valid to
        # project the binary when the same statement guards current role, owner
        # and visible statuses; do not mistake a projection for returned data.
        for row in captured:
            sql = row["sql"]
            if not re.match(r"\s*SELECT\b", sql, re.I):
                continue
            projection = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.I)[0]
            if '"participants_guardiantripconsent"."attachment"' not in projection:
                continue
            self.assertIn("EXISTS", sql.upper())
            self.assertIn('"is_active"', sql)
            self.assertIn('"role"', sql)
            self.assertIn('"user_id"', sql)
            self.assertIn('"frozen_member"', sql)
            # Saved replies remain privately accessible after de-selection.
            # Ownership, current account flags and published status still guard
            # the same binary SELECT; current nomination is not archive access.
            self.assertIn('"approved_at"', sql)
            self.assertIn('"is_staff"', sql)
            self.assertIn('"is_superuser"', sql)
            self.assertIn('"status"', sql)
            self.assertIn("WHERE", sql.upper())

    def assert_no_writes(self, captured):
        for row in captured:
            self.assertNotRegex(row["sql"], r"(?i)^\s*(INSERT|UPDATE|DELETE|REPLACE)\b")

    def simulation_url(self, student, route, obj=None):
        return reverse("participants:student_simulation", kwargs={
            "student_pk": student.pk, "student_path": self.url(route, obj).lstrip("/")})


class EliteTripVisibilityOptionsTests(TripOptionsFixtureMixin, TestCase):
    def test_model_defaults_and_new_draft_do_not_change_previous_behavior(self):
        trip = self.create_trip()
        self.assertEqual(trip.student_visibility, "all")
        self.assertFalse(trip.require_attachment)
        self.assertEqual(trip.attachment_label, "")
        self.assertEqual(EliteTrip._meta.get_field("attachment_label").max_length, 150)
        self.assertTrue(EliteTrip._meta.get_field("attachment_label").blank)
        self.save_trip(trip)
        self.approve_trip(trip)
        for p in (self.a[0], self.a[1]):
            self.assertContains(self.login(p.user).get(self.url("student_trips")), trip.title)
        self.assertTrue(EliteTripNotification.objects.filter(nomination__trip=trip,
            nomination__participant=self.a[1], kind="not_nominated").exists())

    def test_selected_hides_unselected_in_dashboard_cards_json_and_badges(self):
        trip = self.approved_trip(student_visibility="selected")
        student = self.login(self.a[1].user)
        before = self.domain_state()
        for route in ("dashboard", "student_trips"):
            response = student.get(self.url(route))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, trip.title)
        self.assertEqual(services.student_trip_cards(self.a[1].user), [])
        self.assertFalse(services.own_nominations(self.a[1].user).exists())
        result = student.get(self.url("trip_notifications"))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["notifications"], [])
        self.assertEqual(result.json()["unread_count"], 0)
        self.assertEqual(result.json()["attention_count"], 0)
        self.assertEqual(notifications.trip_attention_count(self.a[1].user), 0)
        self.assertEqual(self.domain_state(), before)
        self.assertContains(self.login(self.a[0].user).get(self.url("student_trips")), trip.title)
        self.assertEqual(self.login(self.a[0].user).get(self.url("trip_invitation", self.nomination(trip))).status_code, 200)

    def test_selected_direct_invitation_and_injected_notification_read_are_404(self):
        trip = self.approved_trip(student_visibility="selected")
        n = self.nomination(trip, self.a[1])
        event = EliteTripNotification.objects.create(nomination=n, trip_version=trip.version + 99,
            kind="not_nominated", message="synthetic hidden event")
        student = self.login(self.a[1].user)
        before = self.domain_state()
        for method in (student.get, student.post):
            response = method(self.url("trip_invitation", n), self.consent_data())
            self.assertEqual(response.status_code, 404)
            self.assert_private(response)
        response = student.post(self.url("trip_notification_read", event), {"action": "read"})
        self.assertEqual(response.status_code, 404)
        self.assert_private(response)
        self.assertEqual(student.get(self.url("trip_notifications")).json()["notifications"], [])
        self.assertEqual(self.domain_state(), before)

    def test_selected_emits_only_selected_for_approve_close_and_cancel_without_erasing_frozen_members(self):
        for action in ("close", "cancel"):
            with self.subTest(action=action):
                trip = self.approved_trip(student_visibility="selected")
                frozen = list(trip.nominations.order_by("pk").values("pk", "frozen_member", "is_selected"))
                self.assertTrue(self.nomination(trip, self.a[1]).frozen_member)
                self.assertFalse(EliteTripNotification.objects.filter(nomination__trip=trip,
                    nomination__is_selected=False).exists())
                result = self.client.post(self.url("elite_trip_responses", trip),
                    {"action": action, "confirm": "yes", "version": trip.version})
                self.assertIn(result.status_code, (200, 302))
                self.assertFalse(EliteTripNotification.objects.filter(nomination__trip=trip,
                    nomination__is_selected=False).exists())
                self.assertEqual(list(trip.nominations.order_by("pk").values("pk", "frozen_member", "is_selected")), frozen)
                self.assertTrue(EliteTripNotification.objects.filter(nomination__trip=trip,
                    nomination__participant=self.a[0], kind={"close": "closed", "cancel": "cancelled"}[action]).exists())

    def test_selected_single_group_scope_is_independent_and_keeps_other_draft_choices(self):
        trip = self.approved_trip(student_visibility="selected", scope_group=str(self.group_a.pk))
        self.assertTrue(self.nomination(trip, self.b[0]).is_selected)
        for participant in (self.a[1], self.b[0], self.ungrouped):
            student = self.login(participant.user)
            self.assertNotContains(student.get(self.url("student_trips")), trip.title)
            self.assertEqual(student.get(self.url("trip_notifications")).json()["notifications"], [])
        self.assertEqual(self.login(self.b[0].user).get(self.url("trip_invitation", self.nomination(trip, self.b[0]))).status_code, 404)
        self.assertContains(self.login(self.a[0].user).get(self.url("student_trips")), trip.title)

    def test_selected_draft_closed_cancelled_and_post_approval_transfer(self):
        trip = self.create_trip()
        self.save_trip(trip, student_visibility="selected")
        student = self.login(self.a[0].user)
        self.assertNotContains(student.get(self.url("student_trips")), trip.title)
        self.approve_trip(trip)
        fingerprint = trip.snapshot_sha256
        rows = list(trip.nominations.order_by("pk").values())
        Participant.objects.filter(pk=self.a[0].pk).update(group=self.group_b, points=0)
        Participant.objects.filter(pk=self.a[1].pk).update(points=100000)
        self.assertContains(student.get(self.url("student_trips")), trip.title)
        self.assertNotContains(self.login(self.a[1].user).get(self.url("student_trips")), trip.title)
        for action, visible in (("close", True), ("cancel", False)):
            response = self.client.post(self.url("elite_trip_responses", trip),
                {"action": action, "confirm": "yes", "version": trip.version})
            self.assertIn(response.status_code, (200, 302))
            trip.refresh_from_db()
            page = student.get(self.url("student_trips"))
            (self.assertContains if visible else self.assertNotContains)(page, trip.title)
            self.assertEqual(trip.snapshot_sha256, fingerprint)
            self.assertEqual(list(trip.nominations.order_by("pk").values()), rows)

    def test_simulation_respects_selected_audience_and_has_no_writes(self):
        trip = self.approved_trip(student_visibility="selected")
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            for participant, visible in ((self.a[0], True), (self.a[1], False)):
                for route in ("dashboard", "student_trips"):
                    page = self.client.get(self.simulation_url(participant, route))
                    self.assertEqual(page.status_code, 200)
                    (self.assertContains if visible else self.assertNotContains)(page, trip.title)
                response = self.client.get(self.simulation_url(participant, "trip_notifications"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(bool(response.json()["notifications"]), visible)
            self.assertEqual(self.client.get(self.simulation_url(self.a[1], "trip_invitation", self.nomination(trip, self.a[1]))).status_code, 404)
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_draft_option_limits_duplicates_and_invalid_choice_are_atomic(self):
        trip = self.create_trip()
        for change in ({"student_visibility": "everyone"}, {"student_visibility": ["all", "selected"]},
                       {"attachment_label": "x" * 151}, {"attachment_label": ["أ", "ب"]},
                       {"require_attachment": ["on", "on"]}):
            with self.subTest(change=change):
                before = self.domain_state()
                response = self.client.post(self.url("elite_trip_edit", trip), self.draft_data(trip, **change))
                self.assertIn(response.status_code, (200, 400, 409))
                if response.status_code == 200:
                    self.assertTrue(response.context["form"].errors)
                self.assertEqual(self.domain_state(), before)

    def test_options_are_frozen_and_legacy_missing_options_never_rewrite_hashes(self):
        trip = self.attachment_trip(student_visibility="selected")
        snapshot, fingerprint = trip.snapshot, trip.snapshot_sha256
        self.assertEqual(snapshot["trip"]["student_visibility"], "selected")
        self.assertIn(snapshot["trip"]["require_attachment"], (True, "True"))
        before = self.domain_state()
        response = self.client.post(self.url("elite_trip_edit", trip),
            self.draft_data(trip, student_visibility="all", require_attachment="", attachment_label="changed"))
        self.assertIn(response.status_code, (400, 403, 409))
        self.assertEqual(self.domain_state(), before)
        trip.refresh_from_db()
        self.assertEqual((trip.snapshot, trip.snapshot_sha256), (snapshot, fingerprint))
        legacy = self.approved_trip()
        for field in ("student_visibility", "require_attachment", "attachment_label"):
            legacy.snapshot["trip"].pop(field, None)
        legacy.snapshot_sha256 = services.digest(legacy.snapshot)
        EliteTrip.objects.filter(pk=legacy.pk).update(snapshot=legacy.snapshot, snapshot_sha256=legacy.snapshot_sha256)
        old_hash = legacy.snapshot_sha256
        consent, _ = self.final_reply(self.nomination(legacy))
        self.assertIsNone(consent.attachment)
        self.assertEqual(consent.attachment_mime, "")
        self.assertEqual(consent.attachment_sha256, "")
        before = self.domain_state()
        for route, obj in (("elite_trip_responses", legacy), ("trip_consent_detail", consent), ("student_trips", None)):
            self.assertEqual(self.client.get(self.url(route, obj)).status_code, 200 if route != "student_trips" else 403)
        self.assertEqual(self.domain_state(), before)
        legacy.refresh_from_db()
        self.assertEqual(legacy.snapshot_sha256, old_hash)
        self.assertEqual(consent.trip_sha256, old_hash)


class EliteTripAttachmentFlowTests(TripOptionsFixtureMixin, TestCase):
    def test_real_upload_once_review_final_exact_normalized_bytes_and_no_media(self):
        trip = self.attachment_trip()
        with tempfile.TemporaryDirectory(prefix="trip-options-test-") as directory:
            with override_settings(MEDIA_ROOT=directory):
                student, n, payload, review = self.attachment_review(trip)
                reviewed_body, mime = data_url_parts(payload["attachment_data"])
                self.assertLessEqual(len(reviewed_body), MIB)
                self.assertEqual(mime, "image/jpeg")
                self.assertContains(review, "إثبات مصطنع")
                response = student.post(self.url("trip_invitation", n), payload)
                self.assertIn(response.status_code, (200, 302))
                consent = GuardianTripConsent.objects.get(nomination=n)
                self.assertEqual(bytes(consent.attachment), reviewed_body)
                self.assertEqual(consent.attachment_mime, mime)
                self.assertEqual(consent.attachment_sha256, hashlib.sha256(reviewed_body).hexdigest())
                self.assertEqual(consent.signature_sha256, hashlib.sha256(bytes(consent.signature)).hexdigest())
                image = Image.open(io.BytesIO(reviewed_body)); image.load()
                self.assertEqual(image.format, "JPEG")
                self.assertNotIn("private-source", image.info)
                self.assertEqual(list(Path(directory).rglob("*")), [])
                self.assert_private(response)

    def test_required_attachment_is_enforced_only_for_yes_before_review(self):
        trip = self.attachment_trip()
        for decision in ("yes", "no"):
            with self.subTest(decision=decision):
                n = self.nomination(trip)
                student = self.login(self.a[0].user)
                before = self.domain_state()
                response = student.post(self.url("trip_invitation", n), self.consent_data(decision=decision))
                self.assertEqual(response.status_code, 200)
                if decision == "yes":
                    self.assertIn("attachment", response.context["form"].errors)
                    self.assertFalse(reviewed_fields(response).get("review_token"))
                else:
                    self.assertFalse(response.context["form"].errors)
                    self.assertTrue(response.context["review_page"])
                    self.assertTrue(reviewed_fields(response).get("review_token"))
                    self.assertIsNone(response.context["form"].attachment_bytes)
                self.assertEqual(self.domain_state(), before)
        consent, _, _ = self.attachment_reply(trip, decision="no")
        self.assertEqual(consent.decision, "no")
        self.assertTrue(consent.attachment)

    def test_duplicate_final_is_noop_and_different_review_cannot_replace_attachment(self):
        trip = self.attachment_trip()
        student, n, first, _ = self.attachment_review(trip)
        _, _, second, _ = self.attachment_review(trip, upload=image_file("JPEG"), notes="different synthetic note")
        self.assertIn(student.post(self.url("trip_invitation", n), first).status_code, (200, 302))
        before = self.domain_state()
        self.assertIn(student.post(self.url("trip_invitation", n), first).status_code, (200, 302))
        self.assertEqual(self.domain_state(), before)
        self.assertIn(student.post(self.url("trip_invitation", n), second).status_code, (400, 409))
        self.assertEqual(self.domain_state(), before)
        self.assertEqual(GuardianTripConsent.objects.filter(nomination=n).count(), 1)

    def test_tampered_replaced_deleted_attachment_and_signature_are_not_saved(self):
        trip = self.attachment_trip()
        student, n, payload, _ = self.attachment_review(trip)
        other = image_file("JPEG").read()
        changed_url = "data:image/jpeg;base64," + base64.b64encode(other).decode()
        cases = [{"attachment_data": ""}, {"attachment_data": changed_url},
                 {"attachment_data": payload["attachment_data"].replace("image/jpeg", "application/pdf")},
                 {"signature": signature_png(size=(500, 160))}, {"review_token": "invalid"}]
        deleted = dict(payload); deleted.pop("attachment_data")
        for data in [deleted] + [{**payload, **change} for change in cases]:
            with self.subTest(fields=list(data)):
                before = self.domain_state()
                response = student.post(self.url("trip_invitation", n), data)
                self.assertIn(response.status_code, (200, 400, 409))
                self.assertEqual(self.domain_state(), before)
        self.assertFalse(GuardianTripConsent.objects.exists())

    def test_attachment_token_cannot_move_to_other_owner_or_trip(self):
        trip = self.attachment_trip(selected_ids=[self.a[0].pk, self.a[1].pk])
        student, n, payload, _ = self.attachment_review(trip)
        other_owner = self.login(self.a[1].user)
        before = self.domain_state()
        response = other_owner.post(self.url("trip_invitation", self.nomination(trip, self.a[1])), payload)
        self.assertIn(response.status_code, (200, 400, 403, 404, 409))
        self.assertEqual(self.domain_state(), before)
        other = self.attachment_trip()
        before = self.domain_state()
        response = student.post(self.url("trip_invitation", self.nomination(other)), payload)
        self.assertIn(response.status_code, (200, 400, 403, 404, 409))
        self.assertEqual(self.domain_state(), before)

    def test_expired_review_and_closed_or_cancelled_trip_never_save_blob(self):
        trip = self.attachment_trip()
        student, n, payload, _ = self.attachment_review(trip)
        before = self.domain_state()
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 901):
            response = student.post(self.url("trip_invitation", n), payload)
        self.assertIn(response.status_code, (400, 409))
        self.assertEqual(self.domain_state(), before)
        for action in ("close", "cancel"):
            result = self.client.post(self.url("elite_trip_responses", trip),
                {"action": action, "confirm": "yes", "version": trip.version})
            self.assertIn(result.status_code, (200, 302))
            trip.refresh_from_db()
            before = self.domain_state()
            self.assertIn(student.post(self.url("trip_invitation", n), payload).status_code, (400, 403, 404, 409))
            self.assertEqual(self.domain_state(), before)

    def test_no_requested_attachment_rejects_extra_file_or_hidden_bytes(self):
        trip = self.approved_trip()
        student = self.login(self.a[0].user); n = self.nomination(trip)
        url = "data:image/jpeg;base64," + base64.b64encode(image_file("JPEG").read()).decode()
        for extra in ({"attachment": image_file()}, {"attachment_data": url}):
            before = self.domain_state()
            response = student.post(self.url("trip_invitation", n), self.consent_data(**extra))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].errors)
            self.assertEqual(self.domain_state(), before)
        consent, _ = self.final_reply(n)
        self.assertIsNone(consent.attachment)

    def test_duplicate_files_duplicate_hidden_data_and_file_plus_hidden_are_rejected(self):
        trip = self.attachment_trip(); n = self.nomination(trip)
        student = self.login(self.a[0].user)
        encoded = "data:image/jpeg;base64," + base64.b64encode(image_file("JPEG").read()).decode()
        for extra in ({"attachment": [image_file(), image_file()]},
                      {"attachment": image_file(), "attachment_data": encoded},
                      {"attachment_data": [encoded, encoded]}):
            before = self.domain_state()
            response = student.post(self.url("trip_invitation", n), self.consent_data(**extra))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].errors)
            self.assertEqual(self.domain_state(), before)

    def test_initial_review_cannot_inject_reviewed_hidden_attachment_without_upload(self):
        trip = self.attachment_trip(); n = self.nomination(trip)
        encoded = "data:image/jpeg;base64," + base64.b64encode(image_file("JPEG").read()).decode()
        student = self.login(self.a[0].user)
        before = self.domain_state()
        response = student.post(self.url("trip_invitation", n), self.consent_data(attachment_data=encoded))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(self.domain_state(), before)

    def test_final_with_new_upload_does_not_replace_reviewed_file(self):
        trip = self.attachment_trip()
        student, n, payload, _ = self.attachment_review(trip)
        before = self.domain_state()
        response = student.post(self.url("trip_invitation", n), {**payload, "attachment": image_file("JPEG")})
        self.assertIn(response.status_code, (200, 400, 409))
        self.assertEqual(self.domain_state(), before)

    def test_failure_after_insert_rolls_back_blob_and_does_not_log_private_exception(self):
        trip = self.attachment_trip()
        student, n, payload, _ = self.attachment_review(trip, guardian_name="اسم خاص مصطنع", notes="ملاحظة خاصة مصطنعة")
        before = self.domain_state()
        _, _, _, Audit = trip_models()
        with mock.patch.object(Audit.objects, "create", side_effect=RuntimeError("synthetic-private-secret")):
            with self.assertLogs("participants.elite_trip_views", level="ERROR") as logs:
                response = student.post(self.url("trip_invitation", n), payload)
        self.assertEqual(response.status_code, 500)
        self.assert_private(response)
        self.assertEqual(self.domain_state(), before)
        messages = "\n".join(logs.output)
        for private in ("synthetic-private-secret", "اسم خاص مصطنع", "ملاحظة خاصة مصطنعة", payload["attachment_data"], payload["signature"]):
            self.assertNotIn(private, messages)
        self.assertNotIn("synthetic-private-secret", response.content.decode())

    def test_attachment_label_is_html_escaped_in_invitation_and_review(self):
        label = '<img src=x onerror="window.synthetic=1">'
        trip = self.attachment_trip(attachment_label=label)
        student = self.login(self.a[0].user)
        page = student.get(self.url("trip_invitation", self.nomination(trip)))
        self.assertContains(page, escape(label))
        self.assertNotContains(page, label)
        _, _, _, review = self.attachment_review(trip)
        self.assertContains(review, escape(label))
        self.assertNotContains(review, label)

    def test_service_old_three_argument_call_still_accepts_no_attachment(self):
        trip = self.approved_trip(); n = self.nomination(trip)
        student, payload, review = self.review_reply(n)
        payload.update(reviewed_fields(review), action="submit", confirm="yes")
        consent, created = services.submit_consent(self.a[0].user, n.pk, payload)
        self.assertTrue(created)
        self.assertIsNone(consent.attachment)
        self.assertEqual(GuardianTripConsent.objects.get(pk=consent.pk).content_sha256, consent.content_sha256)

    def test_review_service_rechecks_required_snapshot_even_with_unconfigured_form(self):
        trip = self.attachment_trip(); n = self.nomination(trip)
        form = GuardianTripConsentForm(self.consent_data())
        self.assertTrue(form.is_valid(), form.errors)
        before = self.domain_state()
        with self.assertRaises(ValidationError):
            services.make_review_token(self.a[0].user, n, form)
        self.assertEqual(self.domain_state(), before)

    def test_required_snapshot_not_mutable_model_flag_controls_review(self):
        trip = self.attachment_trip(); n = self.nomination(trip)
        frozen, fingerprint = trip.snapshot, trip.snapshot_sha256
        EliteTrip.objects.filter(pk=trip.pk).update(require_attachment=False)
        student = self.login(self.a[0].user)
        before = self.domain_state()
        response = student.post(self.url("trip_invitation", n), self.consent_data())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(self.domain_state(), before)
        trip.refresh_from_db()
        self.assertEqual((trip.snapshot, trip.snapshot_sha256), (frozen, fingerprint))


class EliteTripDeclineAttachmentTests(TripOptionsFixtureMixin, TestCase):
    """Declining waives only a missing attachment, not review or validation."""

    def review_without_attachment(self, trip, participant=None, *, decision="no"):
        nomination = self.nomination(trip, participant)
        student = self.login(nomination.participant.user)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            response = student.post(self.url("trip_invitation", nomination),
                self.consent_data(decision=decision))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "participants/elite_trips/consent_review.html")
        self.assertTrue(response.context["review_page"])
        self.assertFalse(response.context["form"].errors)
        self.assertIsNone(response.context["form"].attachment_bytes)
        self.assertEqual(response.context["form"].attachment_mime, "")
        self.assertFalse(response.context["has_attachment"])
        self.assertRegex(response.content.decode(), r"<button\b[^>]*\bdata-final-button\b")
        self.assertNotContains(response, "لم يتوفر المرفق المطلوب")
        self.assertNotContains(response, "أرفق الملف المطلوب عند الموافقة")
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        self.assert_private(response)
        fields = reviewed_fields(response)
        self.assertEqual(fields["attachment_data"], "")
        self.assertTrue(fields["signature"])
        self.assertTrue(fields["review_token"])
        fields.update(action="submit", confirm="yes")
        return student, nomination, fields, response

    def assert_rejected_without_writes(self, student, nomination, data, *, status=200, field=None):
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            response = student.post(self.url("trip_invitation", nomination), data)
        self.assertEqual(response.status_code, status, response.content[:700])
        if field:
            self.assertIn(field, response.context["form"].errors)
        self.assertFalse(reviewed_fields(response).get("review_token"))
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        self.assert_private(response)
        return response

    def test_decline_without_file_reviews_saves_and_repeats_idempotently(self):
        trip = self.attachment_trip()
        student, nomination, fields, _ = self.review_without_attachment(trip)
        form = services.consent_form(trip, fields, allow_reviewed_attachment=True)
        self.assertTrue(form.is_valid(), form.errors)
        payload = services.consent_payload(form)
        self.assertNotIn("attachment_sha256", payload)
        self.assertNotIn("attachment_mime", payload)
        binding = signing.loads(fields["review_token"], salt=services.REVIEW_SALT, max_age=900)
        self.assertEqual(binding, {"user": nomination.participant.user_id,
            "nomination": nomination.pk, "trip": trip.snapshot_sha256,
            "payload": services.digest(payload)})

        response = student.post(self.url("trip_invitation", nomination), fields)
        self.assertEqual(response.status_code, 302)
        consent = GuardianTripConsent.objects.get(nomination=nomination)
        self.assertEqual(response.url, self.url("trip_consent_detail", consent))
        self.assertEqual(consent.decision, "no")
        self.assertIsNone(consent.attachment)
        self.assertEqual(consent.attachment_mime, "")
        self.assertEqual(consent.attachment_sha256, "")
        self.assertEqual(consent.content_sha256, services.digest({"binding": binding, "payload": payload}))
        self.assertEqual(consent.trip_sha256, trip.snapshot_sha256)
        self.assertEqual(consent.signature_sha256, hashlib.sha256(bytes(consent.signature)).hexdigest())
        self.assertTrue(consent.declaration_accepted)
        self.assertEqual(consent.submitted_by_id, nomination.participant.user_id)
        self.assert_private(response)

        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            repeated = student.post(self.url("trip_invitation", nomination), fields)
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(repeated.url, response.url)
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        self.assertEqual(GuardianTripConsent.objects.filter(nomination=nomination).count(), 1)

    def test_changing_decline_to_yes_requires_file_and_fresh_review(self):
        trip = self.attachment_trip()
        student, nomination, fields, _ = self.review_without_attachment(trip)
        self.assert_rejected_without_writes(student, nomination,
            {**fields, "decision": "yes"}, field="attachment")
        self.assert_rejected_without_writes(student, nomination,
            self.consent_data(decision="yes"), field="attachment")
        changed = self.assert_rejected_without_writes(student, nomination,
            {**fields, "decision": "yes", "attachment": image_file()}, status=400)
        self.assertContains(changed, "تغيّرت بيانات القرار بعد المراجعة", status_code=400)
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=nomination).exists())

        student, nomination, fresh, _ = self.attachment_review(trip, decision="yes")
        self.assertNotEqual(fresh["review_token"], fields["review_token"])
        response = student.post(self.url("trip_invitation", nomination), fresh)
        self.assertEqual(response.status_code, 302)
        consent = GuardianTripConsent.objects.get(nomination=nomination)
        self.assertEqual(consent.decision, "yes")
        self.assertEqual(bytes(consent.attachment), data_url_parts(fresh["attachment_data"])[0])

    def test_optional_decline_file_is_preserved_and_decision_changes_stay_bound(self):
        for decision, changed_decision in (("no", "yes"), ("yes", "no")):
            with self.subTest(decision=decision):
                trip = self.attachment_trip()
                student, nomination, fields, review = self.attachment_review(trip, decision=decision)
                body, mime = data_url_parts(fields["attachment_data"])
                fingerprint = hashlib.sha256(body).hexdigest()
                self.assertTrue(review.context["has_attachment"])
                self.assertContains(review, "إثبات مصطنع")
                form = services.consent_form(trip, fields, allow_reviewed_attachment=True)
                self.assertTrue(form.is_valid(), form.errors)
                payload = services.consent_payload(form)
                self.assertEqual(payload["decision"], decision)
                self.assertEqual(payload["attachment_sha256"], fingerprint)
                self.assertEqual(payload["attachment_mime"], mime)
                binding = signing.loads(fields["review_token"], salt=services.REVIEW_SALT, max_age=900)
                self.assertEqual(binding["payload"], services.digest(payload))
                changed = self.assert_rejected_without_writes(student, nomination,
                    {**fields, "decision": changed_decision}, status=400)
                self.assertContains(changed, "تغيّرت بيانات القرار بعد المراجعة", status_code=400)
                self.assertFalse(changed.context["attachment_resume_token"])

                response = student.post(self.url("trip_invitation", nomination), fields)
                self.assertEqual(response.status_code, 302)
                consent = GuardianTripConsent.objects.get(nomination=nomination)
                self.assertEqual(consent.decision, decision)
                self.assertEqual(bytes(consent.attachment), body)
                self.assertEqual(consent.attachment_mime, mime)
                self.assertEqual(consent.attachment_sha256, fingerprint)
                self.assertEqual(consent.content_sha256, services.digest({"binding": binding, "payload": payload}))

    def test_frozen_attachment_policy_survives_live_flag_changes_in_both_directions(self):
        for required in (True, False):
            with self.subTest(frozen_requires_attachment=required):
                trip = self.attachment_trip() if required else self.approved_trip()
                frozen, fingerprint = trip.snapshot, trip.snapshot_sha256
                student, nomination, fields, _ = self.review_without_attachment(trip)
                # Change only the live model after review, not the approved snapshot.
                EliteTrip.objects.filter(pk=trip.pk).update(require_attachment=not required)
                trip.refresh_from_db()
                self.assertIs(services.consent_form(trip).require_attachment, required)
                self.review_without_attachment(trip)
                if required:
                    self.assert_rejected_without_writes(student, nomination,
                        self.consent_data(decision="yes"), field="attachment")
                    self.assert_rejected_without_writes(student, nomination,
                        {**fields, "decision": "yes"}, field="attachment")
                    # A declined optional file is still accepted with a now-false live flag.
                    self.attachment_review(trip, decision="no")
                    yes_student, yes_nomination, yes_fields, _ = self.attachment_review(trip, self.b[0])
                else:
                    # A now-true live flag cannot authorize unrequested files, even for no.
                    for decision in ("no", "yes"):
                        self.assert_rejected_without_writes(student, nomination,
                            self.consent_data(decision=decision, attachment=image_file()), field="attachment")
                    yes_student, yes_nomination, yes_fields, _ = self.review_without_attachment(
                        trip, self.b[0], decision="yes")

                self.assertEqual(student.post(self.url("trip_invitation", nomination), fields).status_code, 302)
                declined = GuardianTripConsent.objects.get(nomination=nomination)
                self.assertEqual(declined.decision, "no")
                self.assertIsNone(declined.attachment)
                self.assertEqual((declined.attachment_mime, declined.attachment_sha256), ("", ""))
                self.assertEqual(yes_student.post(self.url("trip_invitation", yes_nomination), yes_fields).status_code, 302)
                accepted = GuardianTripConsent.objects.get(nomination=yes_nomination)
                self.assertEqual(accepted.decision, "yes")
                self.assertEqual(bool(accepted.attachment), required)
                trip.refresh_from_db()
                self.assertEqual((trip.snapshot, trip.snapshot_sha256), (frozen, fingerprint))
                self.assertEqual((declined.trip_sha256, accepted.trip_sha256), (fingerprint, fingerprint))

    def test_service_policy_accepts_unconfigured_decline_but_still_rejects_yes_or_unrequested_file(self):
        trip = self.attachment_trip()
        nomination = self.nomination(trip)
        EliteTrip.objects.filter(pk=trip.pk).update(require_attachment=False)
        declined_data = self.consent_data(decision="no")
        declined_form = GuardianTripConsentForm(declined_data)
        yes_form = GuardianTripConsentForm(self.consent_data())
        self.assertTrue(declined_form.is_valid(), declined_form.errors)
        self.assertTrue(yes_form.is_valid(), yes_form.errors)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            token = services.make_review_token(self.a[0].user, nomination, declined_form)
            with self.assertRaises(ValidationError):
                services.make_review_token(self.a[0].user, nomination, yes_form)
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        consent, created = services.submit_consent(self.a[0].user, nomination.pk,
            {**declined_data, "action": "submit", "confirm": "yes", "review_token": token})
        self.assertTrue(created)
        self.assertEqual(consent.decision, "no")
        self.assertIsNone(consent.attachment)

        unrequested_trip = self.approved_trip()
        unrequested_nomination = self.nomination(unrequested_trip)
        EliteTrip.objects.filter(pk=unrequested_trip.pk).update(require_attachment=True)
        file_form = GuardianTripConsentForm(self.consent_data(decision="no"),
            {"attachment": image_file()}, require_attachment=True)
        self.assertTrue(file_form.is_valid(), file_form.errors)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            with self.assertRaises(ValidationError):
                services.make_review_token(self.a[0].user, unrequested_nomination, file_form)
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_decline_cannot_bypass_malformed_files_duplicate_decisions_signature_or_declaration(self):
        trip = self.attachment_trip()
        student, nomination, fields, _ = self.review_without_attachment(trip)
        for action, base in (("review", self.consent_data(decision="no")), ("submit", fields)):
            cases = [
                ("duplicate ending no", {"decision": ["yes", "no"]}, "decision"),
                ("duplicate ending yes", {"decision": ["no", "yes"]}, "decision"),
                ("missing signature", {"signature": ""}, "signature"),
                ("blank signature", {"signature": signature_png(blank=True)}, "signature"),
                ("missing declaration", {"declaration_accepted": ""}, "declaration_accepted"),
            ]
            if action == "review":
                cases.append(("malformed optional upload", {"attachment": SimpleUploadedFile(
                    "synthetic-broken.png", b"not an image", content_type="image/png")}, "attachment"))
            else:
                cases.append(("malformed optional hidden bytes",
                    {"attachment_data": "data:image/jpeg;base64,%%%"}, "attachment_data"))
            for label, changes, field in cases:
                with self.subTest(action=action, case=label):
                    self.assert_rejected_without_writes(student, nomination,
                        {**base, **changes}, field=field)
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=nomination).exists())


class EliteTripAttachmentValidationTests(TripOptionsFixtureMixin, TestCase):
    def attachment_form(self, upload=None, *, data=None, **options):
        values = self.consent_data(); values.update(data or {})
        return GuardianTripConsentForm(values, {"attachment": upload} if upload is not None else None,
            require_attachment=True, attachment_label="إثبات مصطنع", **options)

    def test_form_declares_one_file_and_bounded_hidden_data(self):
        form = GuardianTripConsentForm()
        self.assertIsInstance(form.fields["attachment"], forms.FileField)
        self.assertIsInstance(form.fields["attachment_data"].widget, forms.HiddenInput)
        self.assertIsNotNone(form.fields["attachment_data"].max_length)
        self.assertLessEqual(form.fields["attachment_data"].max_length, 4 * ((MIB + 2) // 3) + 100)

    def test_jpeg_png_webp_uploads_normalize_to_jpeg(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                trip = self.attachment_trip(title="رحلة صورة " + fmt)
                consent, _, _ = self.attachment_reply(trip, upload=image_file(fmt, metadata=True))
                image = Image.open(io.BytesIO(bytes(consent.attachment))); image.load()
                self.assertEqual(image.format, "JPEG")
                self.assertEqual(image.mode, "RGB")
                self.assertEqual(consent.attachment_mime, "image/jpeg")
                self.assertLessEqual(len(consent.attachment), MIB)

    def test_empty_corrupt_extension_mime_and_raw_image_limit_rejected(self):
        uploads = [SimpleUploadedFile("empty.png", b"", content_type="image/png"),
            SimpleUploadedFile("bad.png", b"not an image", content_type="image/png"),
            SimpleUploadedFile("proof.png", b"x" * (5 * MIB + 1), content_type="image/png"),
            SimpleUploadedFile("proof.svg", b"<svg><script/></svg>", content_type="image/svg+xml")]
        for upload in uploads:
            with self.subTest(name=upload.name, mime=upload.content_type):
                form = self.attachment_form(upload)
                self.assertFalse(form.is_valid())
                self.assertIn("attachment", form.errors)

    def test_actual_contents_not_untrusted_name_or_browser_mime_choose_format(self):
        for upload in (image_file(name="proof.svg"), image_file(mime="image/svg+xml"),
                       SimpleUploadedFile("proof.pdf", image_file().read(), content_type="application/pdf")):
            form = self.attachment_form(upload)
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.attachment_mime, "image/jpeg")
            self.assertEqual(Image.open(io.BytesIO(form.attachment_bytes)).format, "JPEG")

    def test_animated_image_rejected(self):
        form = self.attachment_form(image_file(animated=True))
        self.assertFalse(form.is_valid())
        self.assertIn("attachment", form.errors)

    def test_pdf_one_and_ten_pages_preserve_exact_bytes(self):
        for pages in (1, 10):
            with self.subTest(pages=pages):
                upload = pdf_file(pages=pages); raw = bytes(upload.read()); upload.seek(0)
                trip = self.attachment_trip(title="رحلة PDF " + str(pages))
                consent, _, payload = self.attachment_reply(trip, upload=upload)
                self.assertEqual(bytes(consent.attachment), raw)
                self.assertEqual(consent.attachment_mime, "application/pdf")
                self.assertEqual(data_url_parts(payload["attachment_data"]), (raw, "application/pdf"))

    def test_pdf_encrypted_active_too_many_pages_corrupt_and_size_rejected(self):
        uploads = [pdf_file(pages=11), pdf_file(encrypted=True), pdf_file(active=True),
            SimpleUploadedFile("corrupt.pdf", b"%PDF-1.7\nbroken", content_type="application/pdf"),
            SimpleUploadedFile("large.pdf", b"%PDF-1.7\n" + b"x" * MIB, content_type="application/pdf")]
        for upload in uploads:
            with self.subTest(name=upload.name, size=upload.size):
                form = self.attachment_form(upload)
                self.assertFalse(form.is_valid())
                self.assertIn("attachment", form.errors)

    def test_bad_base64_urls_and_hidden_max_bound_are_validation_errors(self):
        values = ["https://invalid.example/proof.jpg", "file:///etc/passwd", "data:image/svg+xml;base64,PHN2Zy8+",
            "data:image/jpeg;base64,%%%", "data:image/jpeg;base64,AAAA", "data:image/jpeg;base64,",
            "data:image/jpeg;base64," + "A" * (4 * ((MIB + 2) // 3) + 1)]
        for value in values:
            with self.subTest(value=value[:70]):
                form = self.attachment_form(data={"attachment_data": value}, allow_reviewed_attachment=True)
                self.assertFalse(form.is_valid())
                self.assertIn("attachment_data", form.errors)

    def test_attachment_data_helpers_round_trip_and_reject_malformed_input(self):
        from .elite_trip_attachments import attachment_data_url, decode_attachment_data
        body = image_file("JPEG").read()
        encoded = attachment_data_url(body, "image/jpeg")
        self.assertEqual(data_url_parts(encoded), (body, "image/jpeg"))
        decoded = decode_attachment_data(encoded)
        self.assertEqual((decoded.body, decoded.mime), (body, "image/jpeg"))
        for value in ("", "data:image/jpeg;base64,%%%", "https://invalid.example/a"):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    decode_attachment_data(value)

    def test_image_raw_exact_five_mib_is_allowed_one_byte_over_is_rejected(self):
        from .elite_trip_attachments import normalize_attachment
        raw = image_file().read()
        padded = raw + b"\x00" * (5 * MIB - len(raw))
        normalized = normalize_attachment(SimpleUploadedFile("boundary.png", padded, content_type="image/png"))
        self.assertEqual(normalized.mime, "image/jpeg")
        self.assertLessEqual(len(normalized.body), MIB)
        with self.assertRaises(ValidationError):
            normalize_attachment(SimpleUploadedFile("over.png", padded + b"x", content_type="image/png"))

    def test_alpha_exif_and_image_metadata_are_not_retained(self):
        from .elite_trip_attachments import normalize_attachment
        image = Image.new("RGBA", (320, 180), (255, 255, 255, 0))
        ImageDraw.Draw(image).rectangle((50, 30, 240, 150), fill=(0, 0, 120, 255))
        exif = Image.Exif(); exif[270] = "synthetic-private-exif"
        stream = io.BytesIO(); image.save(stream, "PNG", exif=exif)
        result = normalize_attachment(SimpleUploadedFile("alpha.png", stream.getvalue(), content_type="image/png"))
        clean = Image.open(io.BytesIO(result.body)); clean.load()
        self.assertEqual(clean.mode, "RGB")
        self.assertGreater(min(clean.getpixel((0, 0))), 245)
        self.assertFalse(clean.getexif())
        self.assertNotIn(b"synthetic-private-exif", result.body)


class EliteTripAttachmentDownloadTests(TripOptionsFixtureMixin, TestCase):
    def saved(self):
        trip = self.attachment_trip()
        consent, student, _ = self.attachment_reply(trip)
        return trip, consent, student

    def test_download_owner_and_general_only_private_headers_and_generic_uuid_name(self):
        trip, consent, student = self.saved()
        clients = (student, self.client, self.login(self.general2))
        before = self.domain_state()
        for client in clients:
            with CaptureQueriesContext(connection) as captured:
                response = client.get(self.url("trip_consent_attachment", consent))
                body = response_body(response)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(body, bytes(consent.attachment))
            self.assertEqual(response["Content-Type"].split(";", 1)[0], consent.attachment_mime)
            self.assert_private(response)
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            self.assertIn("sandbox", response.get("Content-Security-Policy", ""))
            disposition = response.get("Content-Disposition", "")
            self.assertTrue(disposition.startswith("attachment;"))
            self.assertIn(str(consent.reference), disposition)
            for private in (self.a[0].user.full_name, "synthetic-private-proof", "إثبات مصطنع"):
                self.assertNotIn(private, disposition)
            self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_other_roles_staff_report_grants_and_other_student_denied_before_blob_projection(self):
        trip, consent, student = self.saved()
        User.objects.filter(pk=self.group_supervisor.pk).update(is_staff=True, is_superuser=True)
        for user in (self.group_supervisor, self.system, self.limited, self.a[1].user, self.b[0].user):
            with self.subTest(role=user.role):
                client = self.login(user)
                before = self.domain_state()
                with CaptureQueriesContext(connection) as captured:
                    response = client.get(self.url("trip_consent_attachment", consent))
                self.assertIn(response.status_code, (403, 404))
                self.assert_private(response)
                if user.role == Role.PARTICIPANT:
                    self.assert_guarded_blob_select(captured)
                else:
                    self.assert_no_blob_select(captured)
                self.assertNotIn(base64.b64encode(bytes(consent.attachment)).decode(), response.content.decode())
                self.assert_no_writes(captured)
                self.assertEqual(self.domain_state(), before)

    def test_missing_file_missing_consent_and_anonymous_are_private_without_blob(self):
        trip = self.approved_trip()
        consent, _ = self.final_reply(self.nomination(trip))
        for client, obj, expected in ((self.client, consent, (404,)),
            (self.client, type("Missing", (), {"pk": 99999999})(), (404,)),
            (Client(), consent, (302, 403))):
            before = self.domain_state()
            with CaptureQueriesContext(connection) as captured:
                response = client.get(self.url("trip_consent_attachment", obj))
            self.assertIn(response.status_code, expected)
            self.assert_private(response)
            if 302 in expected:
                self.assert_no_blob_select(captured)
            self.assertEqual(self.domain_state(), before)

    def test_closed_keeps_owner_download_cancelled_hides_owner_but_general_can_download(self):
        trip, consent, student = self.saved()
        for action in ("close", "cancel"):
            response = self.client.post(self.url("elite_trip_responses", trip),
                {"action": action, "confirm": "yes", "version": trip.version})
            self.assertIn(response.status_code, (200, 302)); trip.refresh_from_db()
            with CaptureQueriesContext(connection) as captured:
                response = student.get(self.url("trip_consent_attachment", consent))
                if response.status_code == 200:
                    self.assertEqual(response_body(response), bytes(consent.attachment))
            self.assertEqual(response.status_code, 200 if action == "close" else 404)
            if action == "cancel":
                self.assert_guarded_blob_select(captured)
            general = self.client.get(self.url("trip_consent_attachment", consent))
            self.assertEqual(general.status_code, 200)
            self.assertEqual(response_body(general), bytes(consent.attachment))

    def test_current_database_revocation_after_dispatch_blocks_binary_before_fetch(self):
        from .elite_trip_views import TripConsentAttachmentView
        trip, consent, student = self.saved()
        original_get = TripConsentAttachmentView.get
        for change in ({"role": Role.GROUP_SUPERVISOR}, {"role": Role.LIMITED_SUPERVISOR}, {"is_active": False}):
            with self.subTest(change=change):
                User.objects.filter(pk=self.general.pk).update(role=Role.GENERAL_SUPERVISOR, is_active=True)
                def revoke_then_get(instance, request, *args, **kwargs):
                    User.objects.filter(pk=request.user.pk).update(**change)
                    return original_get(instance, request, *args, **kwargs)
                with mock.patch.object(TripConsentAttachmentView, "get", revoke_then_get):
                    with CaptureQueriesContext(connection) as captured:
                        response = self.client.get(self.url("trip_consent_attachment", consent))
                self.assertIn(response.status_code, (403, 404))
                self.assert_private(response)
                self.assert_no_blob_select(captured)

    def test_student_promoted_between_dispatch_and_download_is_not_manager_fallback(self):
        from .elite_trip_views import TripConsentAttachmentView
        trip, consent, student = self.saved()
        original_get = TripConsentAttachmentView.get
        def promote_then_get(instance, request, *args, **kwargs):
            User.objects.filter(pk=request.user.pk).update(role=Role.GENERAL_SUPERVISOR)
            return original_get(instance, request, *args, **kwargs)
        with mock.patch.object(TripConsentAttachmentView, "get", promote_then_get):
            with CaptureQueriesContext(connection) as captured:
                response = student.get(self.url("trip_consent_attachment", consent))
        self.assertIn(response.status_code, (403, 404))
        self.assert_no_blob_select(captured)

    def test_lists_cards_responses_and_detail_do_not_select_attachment_binary(self):
        trip, consent, student = self.saved()
        cases = ((self.client, "elite_trip_list", None), (self.client, "elite_trip_responses", trip),
            (student, "dashboard", None), (student, "student_trips", None),
            (self.login(self.group_supervisor), "elite_trip_responses", trip),
            (student, "trip_consent_detail", consent))
        before = self.domain_state()
        for client, route, obj in cases:
            with self.subTest(route=route):
                with CaptureQueriesContext(connection) as captured:
                    response = client.get(self.url(route, obj))
                self.assertEqual(response.status_code, 200)
                self.assert_private(response)
                self.assert_no_blob_select(captured)
                self.assert_no_writes(captured)
                self.assertNotIn(base64.b64encode(bytes(consent.attachment)).decode(), response.content.decode())
        cards = services.student_trip_cards(self.a[0].user)
        self.assertIn("attachment", cards[0]["consent"].get_deferred_fields())
        self.assertEqual(self.domain_state(), before)

    def test_followup_never_exposes_attachment_link_label_mime_hash_or_bytes(self):
        trip, consent, student = self.saved()
        client = self.login(self.group_supervisor)
        for route, obj in (("elite_trip_list", None), ("elite_trip_responses", trip)):
            with CaptureQueriesContext(connection) as captured:
                response = client.get(self.url(route, obj))
            self.assertEqual(response.status_code, 200)
            for private in (self.url("trip_consent_attachment", consent), trip.attachment_label,
                            consent.attachment_sha256, consent.attachment_mime):
                self.assertNotContains(response, private)
            self.assert_no_blob_select(captured)
            rows = response.context.get("rows", [])
            for row in rows:
                self.assertFalse(any("attachment" in key for key in row))

    def test_download_post_put_patch_delete_never_write_and_simulation_is_read_only(self):
        trip, consent, student = self.saved()
        before = self.domain_state()
        for method in (student.post, student.put, student.patch, student.delete):
            response = method(self.url("trip_consent_attachment", consent), {"action": "submit"})
            self.assertIn(response.status_code, (400, 403, 405))
            self.assert_private(response)
        simulated = self.client.get(self.simulation_url(self.a[0], "trip_consent_attachment", consent))
        # New downloads are opt-in in STUDENT_READ_VIEWS, never implicitly enabled.
        from .student_simulation import STUDENT_READ_VIEWS
        allowed = "participants:trip_consent_attachment" in STUDENT_READ_VIEWS
        self.assertEqual(simulated.status_code, 200 if allowed else 403)
        if allowed:
            self.assertEqual(response_body(simulated), bytes(consent.attachment))
        self.assert_private(simulated)
        self.assertEqual(self.domain_state(), before)

    def test_stored_hash_mismatch_never_returns_corrupt_file_or_writes(self):
        trip, consent, student = self.saved()
        GuardianTripConsent.objects.filter(pk=consent.pk).update(attachment_sha256="0" * 64)
        before = self.domain_state()
        for client in (student, self.client):
            with CaptureQueriesContext(connection) as captured:
                response = client.get(self.url("trip_consent_attachment", consent))
            self.assertIn(response.status_code, (400, 404))
            self.assert_private(response)
            self.assertFalse(response.get("Content-Disposition", ""))
            self.assertNotEqual(response_body(response), bytes(consent.attachment))
            self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_review_token_in_query_never_grants_download_to_another_student(self):
        trip = self.attachment_trip()
        owner, n, payload, _ = self.attachment_review(trip)
        self.assertIn(owner.post(self.url("trip_invitation", n), payload).status_code, (200, 302))
        consent = GuardianTripConsent.objects.get(nomination=n)
        other = self.login(self.a[1].user)
        before = self.domain_state()
        response = other.get(self.url("trip_consent_attachment", consent),
            {"review_token": payload["review_token"], "confirm": "yes", "user": self.a[0].user_id})
        self.assertEqual(response.status_code, 404)
        self.assert_private(response)
        self.assertEqual(self.domain_state(), before)


class EliteTripAttachmentResumeTests(TripOptionsFixtureMixin, TestCase):
    RESUME_SALT = "participants.elite-trip.attachment-resume.v1"

    def initial_recovery(self, trip):
        nomination = self.nomination(trip)
        student = self.login(nomination.participant.user)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            response = student.post(self.url("trip_invitation", nomination),
                self.consent_data(guardian_name="", notes="ملاحظة محفوظة مصطنعة",
                    attachment=image_file(metadata=True)))
        self.assertEqual(response.status_code, 200)
        self.assertIn("guardian_name", response.context["form"].errors)
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        self.assert_private(response)
        fields = reviewed_fields(response)
        ticket = response.context["attachment_resume_token"]
        canonical = response.context["attachment_data_url"]
        self.assertTrue(ticket)
        self.assertEqual(fields["attachment_resume_token"], ticket)
        self.assertEqual(fields["attachment_data"], canonical)
        self.assertEqual(response.context["form"].data["attachment_data"], canonical)
        self.assertFalse(fields.get("review_token"))
        body, mime = data_url_parts(canonical)
        self.assertEqual(signing.loads(ticket, salt=self.RESUME_SALT, max_age=3600), {
            "user": nomination.participant.user_id, "nomination": nomination.pk,
            "trip": trip.snapshot_sha256,
            "attachment_sha256": hashlib.sha256(body).hexdigest(),
            "attachment_mime": mime,
        })
        self.assertNotRegex(response.content.decode(), r'<input\b[^>]*type=["\']file["\']')
        return student, nomination, response, canonical, ticket

    def test_initial_invalid_guardian_keeps_canonical_file_then_corrected_review_and_final_exact_bytes(self):
        trip = self.attachment_trip()
        student, nomination, invitation, canonical, ticket = self.initial_recovery(trip)
        url = self.url("trip_invitation", nomination)
        # The alternative file choice is a clean GET, not a hidden-file bypass.
        self.assertRegex(invitation.content.decode(), r'href=["\']' + re.escape(url) + r'["\']')
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            reset = student.get(url)
            review = student.post(url, self.consent_data(
                guardian_name="ولي مصحح مصطنع", notes="ملاحظة مصححة مصطنعة",
                attachment_data=canonical, attachment_resume_token=ticket))
        self.assertEqual(reset.status_code, 200)
        self.assertFalse(reset.context["attachment_resume_token"])
        self.assertFalse(reset.context["attachment_data_url"])
        self.assertRegex(reset.content.decode(), r'<input\b[^>]*type=["\']file["\']')
        self.assertEqual(review.status_code, 200)
        self.assertTrue(review.context["review_page"])
        self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        fields = reviewed_fields(review)
        self.assertEqual(fields["attachment_data"], canonical)
        self.assertEqual(fields["guardian_name"], "ولي مصحح مصطنع")
        self.assertEqual(fields["notes"], "ملاحظة مصححة مصطنعة")
        self.assertTrue(signing.loads(fields["review_token"], salt=services.REVIEW_SALT, max_age=900))
        self.assertNotIn("attachment", review.context["form"].fields)
        self.assertNotRegex(review.content.decode(), r'<input\b[^>]*type=["\']file["\']')
        response = student.post(url, {**fields, "action": "submit", "confirm": "yes"})
        self.assertEqual(response.status_code, 302)
        consent = GuardianTripConsent.objects.get(nomination=nomination)
        body, mime = data_url_parts(canonical)
        self.assertEqual(bytes(consent.attachment), body)
        self.assertEqual(consent.attachment_mime, mime)
        self.assertEqual(consent.attachment_sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(consent.guardian_name, "ولي مصحح مصطنع")
        self.assertEqual(consent.notes, "ملاحظة مصححة مصطنعة")
        self.assertEqual(GuardianTripConsent.objects.filter(nomination=nomination).count(), 1)
        self.assert_private(response)

    def test_expired_final_recovers_only_for_new_review_and_final_same_bytes_at_fixed_clock(self):
        trip = self.attachment_trip()
        student, nomination, payload, _ = self.attachment_review(trip)
        before = self.domain_state()
        # Keep every recovery/review/final operation on the same +901s clock.
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 901):
            with CaptureQueriesContext(connection) as captured:
                expired = student.post(self.url("trip_invitation", nomination), payload)
                self.assertEqual(expired.status_code, 400)
                self.assert_private(expired)
                ticket = expired.context["attachment_resume_token"]
                self.assertTrue(ticket)
                hidden = reviewed_fields(expired)
                self.assertEqual(hidden["attachment_resume_token"], ticket)
                self.assertEqual(hidden["attachment_data"], payload["attachment_data"])
                self.assertEqual(expired.context["form"].data["attachment_data"], payload["attachment_data"])
                self.assertEqual(expired.context["form"]["guardian_name"].value(), payload["guardian_name"])
                with self.assertRaises(signing.SignatureExpired):
                    signing.loads(payload["review_token"], salt=services.REVIEW_SALT, max_age=900)
                review = student.post(self.url("trip_invitation", nomination), {
                    **payload, "action": "review", "attachment_resume_token": ticket})
            self.assert_no_writes(captured)
            self.assertEqual(self.domain_state(), before)
            self.assertEqual(review.status_code, 200)
            self.assertTrue(review.context["review_page"])
            fresh = reviewed_fields(review)
            self.assertNotEqual(fresh["review_token"], payload["review_token"])
            self.assertTrue(signing.loads(fresh["review_token"], salt=services.REVIEW_SALT, max_age=900))
            self.assertEqual(fresh["attachment_data"], payload["attachment_data"])
            response = student.post(self.url("trip_invitation", nomination),
                {**fresh, "action": "submit", "confirm": "yes"})
        self.assertEqual(response.status_code, 302)
        consent = GuardianTripConsent.objects.get(nomination=nomination)
        body, mime = data_url_parts(payload["attachment_data"])
        self.assertEqual(bytes(consent.attachment), body)
        self.assertEqual(consent.attachment_mime, mime)
        self.assertEqual(consent.attachment_sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(GuardianTripConsent.objects.filter(nomination=nomination).count(), 1)

    def test_untrusted_resume_even_with_invalid_guardian_never_mints_ticket_or_writes(self):
        trip = self.attachment_trip(selected_ids=[self.a[0].pk, self.a[1].pk])
        student, nomination, _, canonical, ticket = self.initial_recovery(trip)
        other_trip = self.attachment_trip()
        other_owner = self.login(self.a[1].user)
        changed = "data:image/jpeg;base64," + base64.b64encode(image_file("JPEG").read()).decode()
        signature = ticket.rsplit(":", 1)[1]
        forged = ticket.rsplit(":", 1)[0] + ":" + ("A" if signature[0] != "A" else "B") + signature[1:]
        base = self.consent_data(guardian_name="", attachment_data=canonical,
            attachment_resume_token=ticket)
        cases = [
            ("raw hidden without ticket", student, nomination, {"attachment_resume_token": ""}, 0, 200),
            ("forged ticket invalid guardian", student, nomination, {"attachment_resume_token": forged}, 0, 400),
            ("forged ticket valid guardian", student, nomination,
                {"attachment_resume_token": forged, "guardian_name": "ولي مصطنع"}, 0, 400),
            ("expired ticket invalid guardian", student, nomination, {}, 3601, 400),
            ("expired ticket valid guardian", student, nomination, {"guardian_name": "ولي مصطنع"}, 3601, 400),
            ("different validated file", student, nomination, {"attachment_data": changed}, 0, 400),
            ("tampered file MIME", student, nomination,
                {"attachment_data": canonical.replace("image/jpeg", "application/pdf")}, 0, 400),
            ("other nomination", student, self.nomination(other_trip), {}, 0, 400),
            ("other owner", other_owner, self.nomination(trip, self.a[1]), {}, 0, 400),
            ("upload alongside resumed hidden", student, nomination, {"attachment": image_file()}, 0, 400),
        ]
        for label, client, target, changes, age, expected_status in cases:
            with self.subTest(case=label):
                before = self.domain_state()
                with mock.patch("django.core.signing.time.time", return_value=time.time() + age):
                    with CaptureQueriesContext(connection) as captured:
                        response = client.post(self.url("trip_invitation", target), {**base, **changes})
                self.assertEqual(response.status_code, expected_status)
                self.assertFalse(response.context["attachment_resume_token"])
                self.assertFalse(reviewed_fields(response).get("attachment_resume_token"))
                self.assertFalse(reviewed_fields(response).get("review_token"))
                self.assertFalse(response.context["attachment_data_url"])
                self.assert_no_writes(captured)
                self.assertEqual(self.domain_state(), before)
                self.assert_private(response)
        self.assertFalse(GuardianTripConsent.objects.exists())

    def test_forged_or_mismatched_final_and_invalid_final_fields_never_receive_resume_ticket(self):
        trip = self.attachment_trip(selected_ids=[self.a[0].pk, self.a[1].pk])
        student, nomination, payload, _ = self.attachment_review(trip)
        other_trip = self.attachment_trip()
        other_owner = self.login(self.a[1].user)
        changed = "data:image/jpeg;base64," + base64.b64encode(image_file("JPEG").read()).decode()
        cases = [
            ("forged review signature", student, nomination, {"review_token": "forged-final-review"}, 400),
            ("signed but wrong review binding", student, nomination,
                {"review_token": signing.dumps({"user": self.a[0].user_id}, salt=services.REVIEW_SALT)}, 400),
            ("changed valid guardian", student, nomination, {"guardian_name": "ولي آخر مصطنع"}, 400),
            ("changed valid notes", student, nomination, {"notes": "نص آخر مصطنع"}, 400),
            ("changed valid signature", student, nomination, {"signature": signature_png(size=(500, 160))}, 400),
            ("changed valid attachment", student, nomination, {"attachment_data": changed}, 400),
            ("other nomination", student, self.nomination(other_trip), {}, 400),
            ("other owner", other_owner, self.nomination(trip, self.a[1]), {}, 400),
            ("invalid guardian retains normal fields only", student, nomination, {"guardian_name": ""}, 200),
        ]
        for label, client, target, changes, expected_status in cases:
            with self.subTest(case=label):
                before = self.domain_state()
                with CaptureQueriesContext(connection) as captured:
                    response = client.post(self.url("trip_invitation", target), {**payload, **changes})
                self.assertEqual(response.status_code, expected_status)
                self.assertFalse(response.context["attachment_resume_token"])
                self.assertFalse(response.context["attachment_data_url"])
                self.assertFalse(response.context["form"].data["attachment_data"])
                self.assertFalse(reviewed_fields(response).get("attachment_resume_token"))
                self.assertEqual(response.context["form"]["guardian_name"].value(),
                    changes.get("guardian_name", payload["guardian_name"]))
                self.assertEqual(response.context["form"]["notes"].value(), changes.get("notes", payload["notes"]))
                self.assertEqual(response.context["form"]["decision"].value(), payload["decision"])
                self.assert_no_writes(captured)
                self.assertEqual(self.domain_state(), before)
                self.assert_private(response)
        self.assertFalse(GuardianTripConsent.objects.exists())

    def test_resume_ticket_alone_cannot_authorize_final_even_with_valid_fields(self):
        trip = self.attachment_trip()
        student, nomination, _, canonical, ticket = self.initial_recovery(trip)
        base = self.consent_data(action="submit", confirm="yes", attachment_data=canonical,
            attachment_resume_token=ticket)
        for label, extra in (("missing full review token", {}),
                             ("resume ticket used as review token", {"review_token": ticket})):
            with self.subTest(case=label):
                before = self.domain_state()
                with CaptureQueriesContext(connection) as captured:
                    response = student.post(self.url("trip_invitation", nomination), {**base, **extra})
                self.assertEqual(response.status_code, 400)
                if response.context is not None:
                    self.assertFalse(response.context["attachment_resume_token"])
                self.assertFalse(reviewed_fields(response).get("attachment_resume_token"))
                self.assert_no_writes(captured)
                self.assertEqual(self.domain_state(), before)
                self.assert_private(response)
        self.assertFalse(GuardianTripConsent.objects.exists())
