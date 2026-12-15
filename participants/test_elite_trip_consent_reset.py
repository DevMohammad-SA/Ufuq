"""Consent-reset regressions on synthetic disposable databases, never production.

Plain fixture mixins only: importing another module's TestCase duplicates discovery.
Ordinary cases use real ORM, signing, forms, middleware and endpoints. Mocks inject
only a failure/revocation/reset at an explicit callback boundary. PostgreSQL cases
observe real SQL locks on distinct backends with bounded waits and local-only settings.
"""
import base64
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from copy import deepcopy
from threading import Barrier, Event
from unittest import mock, skipUnless

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, transaction
from django.http import Http404, QueryDict
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve

from accounts.models import Role, User
from . import elite_trips as services
from . import trip_notifications as notifications
from .models import EliteTrip, EliteTripAudit, EliteTripNomination, GuardianTripConsent
from .test_elite_trip_consents import hidden_value
from .test_elite_trip_options_attachments import image_file, reviewed_fields
from .test_elite_trip_postapproval import PublishedTripFixtureMixin


RESUME_SALT = "participants.elite-trip.attachment-resume.v1"


class ConsentResetFixtureMixin(PublishedTripFixtureMixin):
    def domain_state(self):
        # psycopg2 exposes BinaryField values as memoryviews. Canonical bytes
        # preserve the full content comparison and support deepcopy on both DBs.
        return {label: [{key: bytes(value) if isinstance(value, memoryview) else value
                         for key, value in row.items()} for row in rows]
                for label, rows in super().domain_state().items()}

    def reset_data(self, consent=None, **changes):
        consent = consent or self.consent
        data = {"action": "reset", "confirm": "yes", "version": str(self.trip.version),
                "reference": str(consent.reference)}
        data.update(changes)
        return data

    def reset(self, consent=None, **changes):
        consent = consent or self.consent
        return services.reset_consent(self.general, consent.pk, self.reset_data(consent, **changes))

    def post_reset(self, client=None, consent=None, **changes):
        consent = consent or self.consent
        return (client or self.client).post(self.url("trip_consent_reset", consent),
                                            self.reset_data(consent, **changes))

    def assert_reset_rejected(self, data, *, consent=None):
        before = self.domain_state()
        with self.assertRaises((ValidationError, Http404)):
            services.reset_consent(self.general, (consent or self.consent).pk, data)
        self.assertEqual(self.domain_state(), before)

    def assert_no_private_projection(self, captured):
        for row in captured:
            sql = row["sql"]
            if re.match(r"\s*SELECT\b", sql, re.I):
                projection = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.I)[0]
                self.assertNotRegex(projection,
                    r'["`]participants_guardiantripconsent["`]\.["`](signature|attachment|notes)["`]', sql)

    def initial_resume(self):
        student = self.login(self.a[0].user)
        nomination = self.nomination(self.trip)
        response = student.post(self.url("trip_invitation", nomination), self.consent_data(
            guardian_name="", attachment=image_file(metadata=True)))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["attachment_resume_token"])
        self.assertFalse(reviewed_fields(response).get("review_token"))
        return student, nomination, response.context["attachment_data_url"], response.context["attachment_resume_token"]

    def assert_no_recovery(self, response):
        self.assertFalse(reviewed_fields(response).get("review_token"))
        self.assertFalse(reviewed_fields(response).get("attachment_resume_token"))
        if response.context:
            self.assertFalse(response.context["attachment_resume_token"])
            self.assertFalse(response.context["attachment_data_url"])


class EliteTripConsentResetTests(ConsentResetFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.attachment_trip()
        self.nom = self.nomination(self.trip)
        self.consent, self.owner, self.old_payload = self.attachment_reply(
            self.trip, notes="ملاحظة خاصة تمسح نهائياً", guardian_name="ولي قديم مصطنع")

    def test_yes_reset_allows_new_no_with_new_reference_and_no_old_private_data(self):
        reference, digest = self.consent.reference, self.consent.content_sha256
        result = self.reset()
        self.assertEqual(result.pk, self.trip.pk)
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=self.nom).exists())
        page = self.owner.get(self.url("trip_invitation", self.nom))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context["can_submit"])
        self.assertFalse(page.context["attachment_data_url"])
        self.assertNotContains(page, self.consent.notes)
        fresh, response = self.final_reply(self.nom, decision="no", notes="", guardian_name="ولي جديد مصطنع")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(fresh.decision, "no")
        self.assertNotEqual(fresh.reference, reference)
        self.assertNotEqual(fresh.content_sha256, digest)
        self.assertEqual(fresh.notes, "")
        self.assertFalse(fresh.attachment)
        self.assertEqual(fresh.attachment_mime, "")
        self.assertEqual(fresh.attachment_sha256, "")

    def test_no_reset_allows_yes_only_after_fresh_required_attachment_and_review(self):
        self.reset()
        old, _ = self.final_reply(self.nom, decision="no", notes="ملاحظة عدم موافقة")
        self.reset(old)
        before = self.domain_state()
        missing = self.owner.post(self.url("trip_invitation", self.nom), self.consent_data(decision="yes"))
        self.assertEqual(missing.status_code, 200)
        self.assertIn("attachment", missing.context["form"].errors)
        self.assertEqual(self.domain_state(), before)
        fresh, _, _ = self.attachment_reply(self.trip, notes="ملاحظة جديدة فقط")
        self.assertEqual(fresh.decision, "yes")
        self.assertNotEqual(fresh.reference, old.reference)
        self.assertEqual(fresh.notes, "ملاحظة جديدة فقط")
        self.assertTrue(fresh.attachment and fresh.signature)
        self.assertEqual(services.consent_revision(self.nom), 2)

    def test_reset_changes_only_one_consent_deletion_and_identifier_only_audit(self):
        other, _ = self.final_reply(self.nomination(self.trip, self.b[0]), decision="no")
        before = self.domain_state()
        expected = deepcopy(before)
        expected[GuardianTripConsent._meta.label] = [row for row in expected[GuardianTripConsent._meta.label]
                                                   if row["id"] != self.consent.pk]
        with CaptureQueriesContext(connection) as captured:
            self.reset()
        after = self.domain_state()
        audit = EliteTripAudit.objects.get(trip=self.trip, event="consent_reset")
        self.assertEqual(audit.actor_id, self.general.pk)
        self.assertEqual(audit.data, {"nomination_id": self.nom.pk, "consent_id": self.consent.pk,
                                      "version": self.trip.version})
        expected[EliteTripAudit._meta.label].append(EliteTripAudit.objects.values().get(pk=audit.pk))
        self.assertEqual(after, expected, "No trip bump, nomination/user/group/points/attendance/notification writes")
        self.assertTrue(GuardianTripConsent.objects.filter(pk=other.pk).exists())
        self.assert_no_private_projection(captured)
        writes = [row["sql"] for row in captured if re.match(r"\s*(INSERT|UPDATE|DELETE)\b", row["sql"], re.I)]
        self.assertEqual(len(writes), 2, writes)

    def test_pending_counters_general_environment_and_student_recompute_without_notifications(self):
        events = list(self.trip.nominations.values_list("notifications__pk", "notifications__read_at"))
        self.assertEqual(services.pending_trip_invitation_count(self.a[0].user), 0)
        self.reset()
        environment_reader = self.login(self.group_supervisor)
        before = self.domain_state()
        for client, selected in ((self.client, 2), (environment_reader, 1)):
            response = client.get(self.url("elite_trip_responses", self.trip))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["kpis"], {"selected": selected, "answered": 0,
                "yes": 0, "no": 0, "pending": selected})
        self.assertEqual(services.pending_trip_invitation_count(self.a[0].user), 1)
        self.assertEqual(notifications.trip_attention_count(self.a[0].user), 1)
        self.assertEqual(self.owner.get(self.url("trip_notifications")).json()["attention_count"], 1)
        self.assertContains(self.owner.get(self.url("student_trips")), self.url("trip_invitation", self.nom))
        self.assertEqual(list(self.trip.nominations.values_list("notifications__pk", "notifications__read_at")), events)
        self.assertEqual(self.domain_state(), before)

    def test_old_detail_pdf_attachment_and_preview_urls_return_private_404(self):
        self.reset()
        before = self.domain_state()
        for client in (self.client, self.owner):
            for route in ("trip_consent_detail", "trip_consent_pdf", "trip_consent_attachment"):
                paths = [self.url(route, self.consent)]
                if route == "trip_consent_attachment":
                    paths.append(paths[0] + "?preview=1")
                for path in paths:
                    with self.subTest(path=path):
                        response = client.get(path)
                        self.assertEqual(response.status_code, 404)
                        self.assert_private(response)
                        self.assertNotIn(self.consent.notes.encode(), response.content)
        self.assertEqual(self.domain_state(), before)

    def test_old_review_submit_after_reset_is_denied_and_cannot_recover_attachment(self):
        self.reset()
        before = self.domain_state()
        response = self.owner.post(self.url("trip_invitation", self.nom), self.old_payload)
        self.assertEqual(response.status_code, 400)
        self.assert_private(response)
        self.assert_no_recovery(response)
        self.assertEqual(self.domain_state(), before)
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=self.nom).exists())

    def test_old_resume_after_reset_is_denied_even_with_an_invalid_other_field(self):
        # Initial invalid-field recovery is permitted while no consent is saved.
        self.reset()
        student, nom, canonical, ticket = self.initial_resume()
        self.attachment_reply(self.trip)
        self.reset(GuardianTripConsent.objects.get(nomination=nom))
        before = self.domain_state()
        for name in ("ولي مصحح", ""):
            with self.subTest(guardian_name=name):
                response = student.post(self.url("trip_invitation", nom), self.consent_data(
                    guardian_name=name, attachment_data=canonical, attachment_resume_token=ticket))
                self.assertEqual(response.status_code, 400)
                self.assert_no_recovery(response)
        self.assertEqual(self.domain_state(), before)

    def test_new_review_binding_contains_only_this_nominations_reset_revision(self):
        self.reset()
        _, payload, response = self.review_reply(self.nom, decision="no")
        binding = signing.loads(payload["review_token"], salt=services.REVIEW_SALT)
        self.assertEqual(binding["consent_revision"], 1)
        self.assertNotIn("trip_version", binding)
        self.assertEqual(binding["trip"], self.trip.snapshot_sha256)
        self.assertTrue(response.context["review_page"])

    def test_other_nomination_legacy_binding_digest_and_old_review_remain_unchanged(self):
        other = self.nomination(self.trip, self.b[0])
        student, payload, _ = self.review_reply(other, decision="no")
        form = services.consent_form(self.trip, payload, allow_reviewed_attachment=True)
        self.assertTrue(form.is_valid())
        before = services._review_binding(self.b[0].user, other, form)
        self.assertNotIn("consent_revision", before)
        self.assertEqual(before, {"user": self.b[0].user_id, "nomination": other.pk,
            "trip": self.trip.snapshot_sha256, "payload": services.digest(services.consent_payload(form))})
        self.reset()
        self.assertEqual(services._review_binding(self.b[0].user, other, form), before)
        result = student.post(self.url("trip_invitation", other), payload)
        self.assertEqual(result.status_code, 302)
        consent = GuardianTripConsent.objects.get(nomination=other)
        self.assertEqual(consent.content_sha256, services.digest({"binding": before,
            "payload": services.consent_payload(form)}))

    def test_revision_count_filters_event_trip_and_nomination_exactly(self):
        other_trip = self.approved_trip()
        for trip, event, data in ((self.trip, "consent_submitted", {"nomination_id": self.nom.pk}),
            (self.trip, "consent_reset", {"nomination_id": self.nomination(self.trip, self.b[0]).pk}),
            (other_trip, "consent_reset", {"nomination_id": self.nom.pk}),
            (self.trip, "consent_reset", {})):
            EliteTripAudit.objects.create(trip=trip, actor=self.general, event=event, data=data)
        self.assertEqual(services.consent_revision(self.nom), 0)
        self.reset()
        self.assertEqual(services.consent_revision(self.nom), 1)

    def test_unrelated_trip_legacy_review_and_snapshot_digest_survive_reset(self):
        other_trip = self.approved_trip()
        other = self.nomination(other_trip)
        student, payload, _ = self.review_reply(other)
        binding = signing.loads(payload["review_token"], salt=services.REVIEW_SALT)
        history = deepcopy(other_trip.snapshot), other_trip.snapshot_sha256
        self.reset()
        other_trip.refresh_from_db()
        self.assertEqual((other_trip.snapshot, other_trip.snapshot_sha256), history)
        self.assertNotIn("consent_revision", binding)
        self.assertEqual(student.post(self.url("trip_invitation", other), payload).status_code, 302)

    def test_repeated_old_reset_form_does_not_delete_fresh_replacement(self):
        old_data = self.reset_data()
        self.reset()
        fresh, _ = self.final_reply(self.nom, decision="no")
        before = self.domain_state()
        response = self.client.post(self.url("trip_consent_reset", self.consent), old_data)
        self.assertIn(response.status_code, (400, 404))
        self.assertEqual(self.domain_state(), before)
        self.assertTrue(GuardianTripConsent.objects.filter(pk=fresh.pk, reference=fresh.reference).exists())

    def test_wrong_uuid_protects_fresh_replacement_even_when_old_primary_key_reused(self):
        old_pk, old_data = self.consent.pk, self.reset_data()
        self.reset()
        fresh, _ = self.final_reply(self.nom, decision="no")
        if fresh.pk != old_pk:
            GuardianTripConsent.objects.filter(pk=fresh.pk).update(id=old_pk)
            fresh.pk = old_pk
        before = self.domain_state()
        response = self.client.post(self.url("trip_consent_reset", fresh), old_data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.domain_state(), before)
        self.assertEqual(GuardianTripConsent.objects.get(pk=old_pk).reference, fresh.reference)

    def test_audit_failure_rolls_back_consent_signature_attachment_and_notes(self):
        before = self.domain_state()
        with mock.patch.object(services, "_audit", side_effect=RuntimeError("synthetic audit failure")):
            response = self.post_reset()
        self.assertEqual(response.status_code, 500)
        self.assert_private(response)
        self.assertEqual(self.domain_state(), before)
        self.assertNotContains(response, "synthetic audit failure", status_code=500)

    def test_confirmation_get_head_options_are_metadata_only_private_and_read_only(self):
        before = self.domain_state()
        path = self.url("trip_consent_reset", self.consent)
        self.assertEqual(resolve(path).url_name, "trip_consent_reset")
        with CaptureQueriesContext(connection) as captured:
            page = self.client.get(path, self.reset_data())
            head = self.client.head(path)
            options = self.client.options(path)
        for response in (page, head, options):
            self.assertEqual(response.status_code, 200)
            self.assert_private(response)
        self.assertContains(page, self.nom.student_name)
        self.assertContains(page, self.trip.title)
        self.assertContains(page, self.consent.get_decision_display())
        self.assertEqual(hidden_value(page, "reference"), str(self.consent.reference))
        self.assertEqual(hidden_value(page, "version"), str(self.trip.version))
        self.assertNotContains(page, self.consent.notes)
        self.assertNotContains(page, self.consent.guardian_name)
        self.assertNotContains(page, base64.b64encode(bytes(self.consent.signature)).decode())
        self.assertNotContains(page, base64.b64encode(bytes(self.consent.attachment)).decode())
        self.assert_no_writes(captured)
        self.assert_no_private_projection(captured)
        self.assertEqual(self.domain_state(), before)

    def test_success_redirect_followup_and_arabic_message_are_private(self):
        response = self.post_reset()
        self.assertRedirects(response, self.url("elite_trip_responses", self.trip))
        self.assert_private(response)
        messages = list(response.wsgi_request._messages)
        self.assertTrue(messages)
        self.assertRegex(" ".join(str(message) for message in messages), r"[\u0600-\u06ff]")
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=self.nom).exists())

    def test_csrf_missing_is_real_private_403_without_any_domain_write(self):
        csrf_client = self.login(self.general, csrf=True)
        before = self.domain_state()
        response = self.post_reset(csrf_client)
        self.assertEqual(response.status_code, 403)
        self.assert_private(response)
        self.assertEqual(self.domain_state(), before)

    def test_real_csrf_cookie_form_token_and_same_origin_allow_confirmed_reset(self):
        client = self.login(self.general, csrf=True)
        page = client.get(self.url("trip_consent_reset", self.consent))
        token = hidden_value(page, "csrfmiddlewaretoken")
        self.assertTrue(client.cookies[settings.CSRF_COOKIE_NAME].value)
        response = client.post(self.url("trip_consent_reset", self.consent),
            self.reset_data(csrfmiddlewaretoken=token), HTTP_ORIGIN="http://testserver")
        self.assertEqual(response.status_code, 302)
        self.assert_private(response)
        self.assertFalse(GuardianTripConsent.objects.filter(pk=self.consent.pk).exists())

    def test_all_non_general_roles_and_other_student_idor_are_denied(self):
        for actor in (self.system, self.group_supervisor, self.limited, self.a[0].user, self.b[0].user):
            with self.subTest(role=actor.role, actor=actor.pk):
                client = self.login(actor)
                before = self.domain_state()
                for method in (client.get, client.post):
                    response = method(self.url("trip_consent_reset", self.consent), self.reset_data())
                    self.assertEqual(response.status_code, 403)
                    self.assert_private(response)
                with self.assertRaises(PermissionDenied):
                    services.reset_consent(actor, self.consent.pk, self.reset_data())
                self.assertEqual(self.domain_state(), before)

    def test_disabled_general_and_stale_actor_do_not_reset(self):
        User.objects.filter(pk=self.general.pk).update(is_active=False)
        before = self.domain_state()
        with self.assertRaises(PermissionDenied):
            self.reset()
        self.assertIn(self.post_reset().status_code, (302, 403))
        self.assertEqual(self.domain_state(), before)

    def test_revocation_after_dispatch_is_rechecked_by_service(self):
        original = services.reset_consent
        def revoke(actor, pk, data):
            User.objects.filter(pk=actor.pk).update(role=Role.LIMITED_SUPERVISOR)
            return original(actor, pk, data)
        before = self.domain_state()
        with mock.patch.object(services, "reset_consent", side_effect=revoke):
            response = self.post_reset()
        self.assertEqual(response.status_code, 403)
        expected = deepcopy(before)
        next(row for row in expected[User._meta.label] if row["id"] == self.general.pk)["role"] = Role.LIMITED_SUPERVISOR
        self.assertEqual(self.domain_state(), expected)

    def test_revocation_at_user_lock_boundary_is_rechecked_after_lock_acquisition(self):
        original = services._lock_users
        def revoke(actor, **kwargs):
            User.objects.filter(pk=actor.pk).update(is_active=False)
            return original(actor, **kwargs)
        before_consent = GuardianTripConsent.objects.values().get(pk=self.consent.pk)
        with mock.patch.object(services, "_lock_users", side_effect=revoke):
            response = self.post_reset()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(GuardianTripConsent.objects.values().get(pk=self.consent.pk), before_consent)
        self.assertFalse(EliteTripAudit.objects.filter(event="consent_reset").exists())
        self.general.refresh_from_db()
        self.assertTrue(self.general.is_active, "Injected write inside rejected atomic operation rolls back")

    def test_simulation_get_is_403_and_post_is_405_never_resets(self):
        path = self.simulation_url(self.a[0], "trip_consent_reset", self.consent)
        before = self.domain_state()
        get = self.client.get(path)
        post = self.client.post(path, self.reset_data())
        self.assertEqual(get.status_code, 403)
        self.assertEqual(post.status_code, 405)
        self.assert_private(get)
        self.assert_private(post)
        self.assertEqual(self.domain_state(), before)

    def test_only_approved_open_with_approved_at_can_reset(self):
        for status, approved_at in (("closed", self.trip.approved_at), ("cancelled", self.trip.approved_at),
                                   ("draft", None), ("approved", None)):
            with self.subTest(status=status, approved_at=approved_at):
                EliteTrip.objects.filter(pk=self.trip.pk).update(status=status, approved_at=approved_at)
                self.trip.refresh_from_db()
                before = self.domain_state()
                for method in (self.client.get, self.client.post):
                    response = method(self.url("trip_consent_reset", self.consent), self.reset_data())
                    self.assertIn(response.status_code, (400, 404))
                    self.assert_private(response)
                self.assert_reset_rejected(self.reset_data())
                self.assertEqual(self.domain_state(), before)

    def test_removed_or_nonfrozen_nomination_cannot_reset_or_open_confirmation(self):
        for changes in ({"is_selected": False}, {"frozen_member": False}):
            with self.subTest(changes=changes):
                EliteTripNomination.objects.filter(pk=self.nom.pk).update(is_selected=True, frozen_member=True)
                EliteTripNomination.objects.filter(pk=self.nom.pk).update(**changes)
                before = self.domain_state()
                for method in (self.client.get, self.client.post):
                    response = method(self.url("trip_consent_reset", self.consent), self.reset_data())
                    self.assertIn(response.status_code, (400, 404))
                self.assert_reset_rejected(self.reset_data())
                self.assertEqual(self.domain_state(), before)

    def test_reset_links_are_only_for_general_active_selected_approved_reply(self):
        path = self.url("trip_consent_reset", self.consent)
        self.assertContains(self.client.get(self.url("trip_consent_detail", self.consent)), path)
        self.assertContains(self.client.get(self.url("elite_trip_responses", self.trip)), path)
        self.assertNotContains(self.owner.get(self.url("trip_consent_detail", self.consent)), path)
        self.assertNotContains(self.login(self.group_supervisor).get(self.url("elite_trip_responses", self.trip)), path)

    def test_removed_archived_reply_keeps_documents_but_has_no_reset_link(self):
        self.update(self.trip, selected_ids=[str(self.b[0].pk)])
        path = self.url("trip_consent_reset", self.consent)
        self.assertNotContains(self.client.get(self.url("trip_consent_detail", self.consent)), path)
        followup = self.client.get(self.url("elite_trip_responses", self.trip))
        self.assertNotContains(followup, path)
        self.assertEqual(followup.context["archived_rows"][0]["consent_id"], self.consent.pk)
        self.assertEqual(self.owner.get(self.url("trip_consent_detail", self.consent)).status_code, 200)

    def test_closed_cancelled_and_missing_approval_have_no_reset_links(self):
        path = self.url("trip_consent_reset", self.consent)
        for status, approved_at in (("closed", self.trip.approved_at), ("cancelled", self.trip.approved_at), ("approved", None)):
            with self.subTest(status=status):
                EliteTrip.objects.filter(pk=self.trip.pk).update(status=status, approved_at=approved_at)
                self.assertNotContains(self.client.get(self.url("elite_trip_responses", self.trip)), path)
                detail = self.client.get(self.url("trip_consent_detail", self.consent))
                if detail.status_code == 200:
                    self.assertNotContains(detail, path)
                else:
                    self.assertEqual(detail.status_code, 404)

    def test_missing_each_action_confirmation_version_and_reference_is_strict(self):
        for field in ("action", "confirm", "version", "reference"):
            with self.subTest(field=field):
                data = self.reset_data()
                del data[field]
                self.assert_reset_rejected(data)
                before = self.domain_state()
                response = self.client.post(self.url("trip_consent_reset", self.consent), data)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.domain_state(), before)

    def test_duplicate_required_fields_are_rejected_even_when_values_match(self):
        for field in ("action", "confirm", "version", "reference"):
            with self.subTest(field=field):
                data = QueryDict(mutable=True)
                data.update(self.reset_data())
                data.appendlist(field, data[field])
                self.assert_reset_rejected(data)
                before = self.domain_state()
                response = self.client.post(self.url("trip_consent_reset", self.consent), dict(data.lists()))
                self.assertEqual(response.status_code, 400)
                self.assert_private(response)
                self.assertEqual(self.domain_state(), before)

    def test_invalid_action_confirmation_version_and_uuid_never_delete(self):
        for field, values in (("action", ("delete", "", "RESET")), ("confirm", ("no", "", "YES")),
            ("version", ("", "0", "-1", "1.0", "١", "9999999999999999999999")),
            ("reference", ("", "not-a-uuid", str(uuid.uuid4()), str(self.consent.reference).replace("-", "")))):
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assert_reset_rejected(self.reset_data(**{field: value}))
                    response = self.post_reset(**{field: value})
                    self.assertEqual(response.status_code, 400)

    def test_extra_scalar_fields_and_uploaded_files_cannot_be_smuggled_into_reset(self):
        for field, value in (("notes", ""), ("decision", "no"), ("nomination_id", str(self.nom.pk)),
            ("guardian_name", "ولي"), ("signature", ""), ("attachment_data", ""),
            ("selected_ids", [""]), ("unexpected", "value")):
            with self.subTest(field=field):
                self.assert_reset_rejected(self.reset_data(**{field: value}))
                self.assertEqual(self.post_reset(**{field: value}).status_code, 400)
        before = self.domain_state()
        response = self.post_reset(attachment=image_file())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.domain_state(), before)

    def test_stale_trip_version_and_unknown_pk_are_private_and_read_only(self):
        before = self.domain_state()
        self.assertEqual(self.post_reset(version=str(self.trip.version + 1)).status_code, 400)
        for method in (self.client.get, self.client.post):
            response = method(self.url("trip_consent_reset", self.consent).replace(
                f"/{self.consent.pk}/reset/", "/999999999/reset/"), self.reset_data())
            self.assertEqual(response.status_code, 404)
            self.assert_private(response)
        anonymous = Client().get(self.url("trip_consent_reset", self.consent))
        self.assertEqual(anonymous.status_code, 302)
        self.assert_private(anonymous)
        self.assertEqual(self.domain_state(), before)

    def test_verified_attachment_revision_cannot_be_upgraded_when_review_takes_locks(self):
        form = services.consent_form(self.trip, self.old_payload, allow_reviewed_attachment=True)
        self.assertTrue(form.is_valid())
        self.reset()
        before = self.domain_state()
        with self.assertRaises(ValidationError):
            services.make_review_token(self.a[0].user, self.nom, form, attachment_revision=0)
        self.assertEqual(self.domain_state(), before)
        token = services.make_review_token(self.a[0].user, self.nom, form, attachment_revision=1)
        self.assertEqual(signing.loads(token, salt=services.REVIEW_SALT)["consent_revision"], 1)

    def test_invalid_resume_recovery_race_retains_verified_old_revision_not_new_one(self):
        from .elite_trip_views import TripInvitationView
        self.reset()
        student, nom, canonical, ticket = self.initial_resume()
        self.attachment_reply(self.trip)
        replacement = GuardianTripConsent.objects.get(nomination=nom)
        original = TripInvitationView.invitation_context
        injected = False
        def reset_before_recovery(view, nomination, *args, **kwargs):
            nonlocal injected
            if kwargs.get("attachment_revision") is not None and not injected:
                injected = True
                self.reset(replacement)
            return original(view, nomination, *args, **kwargs)
        with mock.patch.object(TripInvitationView, "invitation_context", new=reset_before_recovery):
            response = student.post(self.url("trip_invitation", nom), self.consent_data(
                guardian_name="", attachment_data=canonical, attachment_resume_token=ticket))
        self.assertTrue(injected)
        self.assertEqual(response.status_code, 200)
        recovered = response.context["attachment_resume_token"]
        if recovered:
            binding = signing.loads(recovered, salt=RESUME_SALT)
            self.assertEqual(binding.get("consent_revision", 0), 1)
            self.assertNotEqual(binding.get("consent_revision", 0), services.consent_revision(nom))
            denied = student.post(self.url("trip_invitation", nom), self.consent_data(
                attachment_data=canonical, attachment_resume_token=recovered))
            self.assertEqual(denied.status_code, 400)
            self.assert_no_recovery(denied)
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=nom).exists())

    def test_expired_review_recovery_race_cannot_promote_pre_reset_attachment_ticket(self):
        from .elite_trip_views import TripInvitationView
        original = TripInvitationView.invitation_context
        injected = False
        def reset_before_recovery(view, nomination, *args, **kwargs):
            nonlocal injected
            if kwargs.get("recover_attachment") and not injected:
                injected = True
                self.reset()
            return original(view, nomination, *args, **kwargs)
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 901):
            with mock.patch.object(TripInvitationView, "invitation_context", new=reset_before_recovery):
                response = self.owner.post(self.url("trip_invitation", self.nom), self.old_payload)
        self.assertTrue(injected)
        self.assertEqual(response.status_code, 400)
        recovered = response.context["attachment_resume_token"]
        if recovered:
            self.assertEqual(signing.loads(recovered, salt=RESUME_SALT).get("consent_revision", 0), 0)
            denied = self.owner.post(self.url("trip_invitation", self.nom), self.consent_data(
                attachment_data=self.old_payload["attachment_data"], attachment_resume_token=recovered))
            self.assertEqual(denied.status_code, 400)
            self.assert_no_recovery(denied)
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=self.nom).exists())


@skipUnless(connection.vendor == "postgresql" and connection.features.has_select_for_update,
            "Requires PostgreSQL real row locks; SQLite cannot establish reset race safety")
class EliteTripConsentResetConcurrencyTests(ConsentResetFixtureMixin, TransactionTestCase):
    timeout = 8
    result_timeout = 20

    def setUp(self):
        self.assertTrue(os.environ.get("UFUQ_TEST_DB_NAME"), "Explicit disposable database required")
        self.assertEqual(connection.settings_dict["HOST"], "/var/run/postgresql")
        self.seed(roster_size=3)
        self.client.force_login(self.general)
        self.trip = self.attachment_trip()
        self.nom = self.nomination(self.trip)
        self.consent, self.owner, self.old_payload = self.attachment_reply(self.trip)

    def worker(self, operation):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '4s'")
                cursor.execute("SET statement_timeout = '12s'")
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            return pid, operation()
        finally:
            connection.close()

    def wait(self, event, description):
        self.assertTrue(event.wait(self.timeout), "Timed out: " + description)

    def test_reset_vs_double_reset_deletes_once_audits_once_and_uses_ordered_unjoined_locks(self):
        clients = [self.login(self.general), self.login(self.general2)]
        barrier = Barrier(2, timeout=self.timeout)
        sql_by_worker = [[], []]
        def request(index):
            reached = False
            def observe(execute, sql, params, many, context):
                nonlocal reached
                if "FOR " in sql and "UPDATE" in sql:
                    sql_by_worker[index].append(sql)
                    if not reached:
                        reached = True
                        barrier.wait()
                return execute(sql, params, many, context)
            with connection.execute_wrapper(observe):
                return clients[index].post(self.url("trip_consent_reset", self.consent), self.reset_data()).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.worker, lambda index=index: request(index)) for index in range(2)]
            results = [job.result(self.result_timeout) for job in jobs]
        self.assertEqual(len({pid for pid, _ in results}), 2)
        statuses = [status for _, status in results]
        self.assertEqual(statuses.count(302), 1, statuses)
        self.assertTrue(all(status in (302, 400, 404) for status in statuses), statuses)
        self.assertFalse(GuardianTripConsent.objects.filter(pk=self.consent.pk).exists())
        self.assertEqual(EliteTripAudit.objects.filter(trip=self.trip, event="consent_reset").count(), 1)
        winning = sql_by_worker[statuses.index(302)]
        tables = [re.search(r'FROM "([^"]+)"', sql).group(1) for sql in winning]
        self.assertEqual(tables, ["accounts_user", "participants_elitetrip",
                                 "participants_elitetripnomination", "participants_guardiantripconsent"])
        self.assertTrue(all(" JOIN " not in sql for sql in winning), winning)
        self.assert_no_private_projection([{"sql": sql} for sql in winning])

    def committed_reset_while_request_waits(self, request):
        previous_resets = EliteTripAudit.objects.filter(trip=self.trip, event="consent_reset").count()
        held, waiting, release = Event(), Event(), Event()
        def resetter():
            with transaction.atomic():
                User.objects.select_for_update(no_key=True).get(pk=self.general.pk)
                EliteTrip.objects.select_for_update().get(pk=self.trip.pk)
                held.set()
                self.wait(release, "release reset after stale request reaches real trip lock")
                services.reset_consent(self.general, self.consent.pk, self.reset_data())
            return "reset committed"
        def stale():
            self.wait(held, "resetter owns real trip lock")
            def observe(execute, sql, params, many, context):
                if 'FROM "participants_elitetrip"' in sql and "FOR " in sql and "UPDATE" in sql:
                    waiting.set()
                return execute(sql, params, many, context)
            with connection.execute_wrapper(observe):
                return request()
        with ThreadPoolExecutor(max_workers=2) as pool:
            reset_job = pool.submit(self.worker, resetter)
            stale_job = pool.submit(self.worker, stale)
            try:
                self.wait(waiting, "stale request reaches held trip lock")
                with self.assertRaises(TimeoutError):
                    stale_job.result(timeout=0.2)
            finally:
                release.set()
            reset_pid, result = reset_job.result(self.result_timeout)
            stale_pid, response = stale_job.result(self.result_timeout)
        self.assertNotEqual(reset_pid, stale_pid)
        self.assertEqual(result, "reset committed")
        self.assertFalse(GuardianTripConsent.objects.filter(nomination=self.nom).exists())
        self.assertEqual(EliteTripAudit.objects.filter(trip=self.trip, event="consent_reset").count(), previous_resets + 1)
        return response

    def test_old_submit_waiting_for_trip_lock_cannot_restore_consent_after_reset_commits(self):
        student = self.login(self.a[0].user)
        response = self.committed_reset_while_request_waits(lambda: student.post(
            self.url("trip_invitation", self.nom), self.old_payload))
        self.assertEqual(response.status_code, 400)
        self.assert_private(response)
        self.assert_no_recovery(response)

    def test_verified_old_resume_waiting_for_trip_lock_cannot_issue_upgraded_review(self):
        # Make a real pre-consent recovery ticket, then save the consent to reset.
        services.reset_consent(self.general, self.consent.pk, self.reset_data())
        student, nom, canonical, ticket = self.initial_resume()
        self.consent, _, self.old_payload = self.attachment_reply(self.trip)
        self.assertEqual(signing.loads(ticket, salt=RESUME_SALT)["consent_revision"], 1)
        response = self.committed_reset_while_request_waits(lambda: student.post(
            self.url("trip_invitation", nom), self.consent_data(
                attachment_data=canonical, attachment_resume_token=ticket)))
        self.assertEqual(response.status_code, 400)
        self.assert_private(response)
        self.assert_no_recovery(response)
