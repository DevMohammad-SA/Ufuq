"""Private image-preview regressions using synthetic, disposable test databases.

Reuse plain fixture mixins/helpers only, never another module's TestCase classes.
Requests exercise real ORM, signing, permissions, middleware and templates. Only
explicit concurrent-revocation injection wraps application operations. The PWA
regression executes the unchanged worker's actual fetch handler in bounded Node.
"""
import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from PIL import Image
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from accounts.models import Role, User
from . import elite_trips as services
from .elite_trip_attachments import MAX_OUTPUT_BYTES
from .models import EliteTrip, GuardianTripConsent
from .test_elite_trip_options_attachments import image_file, pdf_file, response_body
from .test_elite_trip_postapproval import PublishedTripFixtureMixin


class _Tags(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class EliteTripAttachmentPreviewTests(PublishedTripFixtureMixin, TestCase):
    def saved(self, **changes):
        trip = self.attachment_trip(**changes)
        consent, owner, fields = self.attachment_reply(trip)
        return trip, consent, owner, fields

    def preview_url(self, consent):
        return self.url("trip_consent_attachment", consent) + "?preview=1"

    def assert_image_response(self, response, consent, *, disposition="inline"):
        self.assertEqual(response.status_code, 200, response.content[:300])
        body = response_body(response)
        self.assertEqual(body, bytes(consent.attachment))
        self.assertEqual(response["Content-Type"], consent.attachment_mime)
        self.assertTrue(response["Content-Disposition"].startswith(disposition + ";"))
        image = Image.open(io.BytesIO(body))
        image.load()
        self.assertGreater(image.width, 0)
        self.assertGreater(image.height, 0)
        self.assert_private(response)
        return image

    def assert_unavailable(self, response, consent, statuses=(400, 404)):
        self.assertIn(response.status_code, statuses)
        self.assert_private(response)
        self.assertFalse(response.get("Content-Disposition", ""))
        self.assertNotEqual(response_body(response), bytes(consent.attachment or b""))
        self.assertNotIn(base64.b64encode(bytes(consent.attachment or b"sentinel")).decode(),
                         response.content.decode())

    def transition(self, trip, action):
        response = self.client.post(self.url("elite_trip_responses", trip), {
            "action": action, "version": trip.version, "confirm": "yes"})
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()

    def test_owner_inline_returns_the_real_reviewed_normalized_image(self):
        trip, consent, owner, fields = self.saved()
        with CaptureQueriesContext(connection) as captured:
            response = owner.get(self.preview_url(consent))
        image = self.assert_image_response(response, consent)
        self.assertEqual(image.format, "JPEG")
        self.assertEqual(image.size, (420, 240))
        self.assertEqual(bytes(consent.attachment), base64.b64decode(fields["attachment_data"].split(",", 1)[1]))
        self.assertEqual(hashlib.sha256(response.content).hexdigest(), consent.attachment_sha256)
        self.assertNotIn("private-source", image.info)
        self.assert_guarded_blob_select(captured)
        self.assert_no_writes(captured)

    def test_both_current_general_supervisors_can_preview_the_same_image(self):
        trip, consent, owner, _ = self.saved()
        second_manager = self.login(self.general2)
        before = self.domain_state()
        for manager in (self.client, second_manager):
            with self.subTest(manager=manager):
                with CaptureQueriesContext(connection) as captured:
                    response = manager.get(self.preview_url(consent))
                self.assert_image_response(response, consent)
                self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_valid_stored_jpeg_png_webp_preview_preserves_bytes_and_mime(self):
        trip, consent, owner, _ = self.saved()
        # New uploads normalize to JPEG; valid older/private stored formats must
        # remain byte-for-byte readable rather than being re-encoded by GET.
        for fmt, mime in (("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")):
            with self.subTest(format=fmt):
                body = image_file(fmt).read()
                GuardianTripConsent.objects.filter(pk=consent.pk).update(
                    attachment=body, attachment_mime=mime, attachment_sha256=hashlib.sha256(body).hexdigest())
                consent.refresh_from_db()
                before = self.domain_state()
                with CaptureQueriesContext(connection) as captured:
                    response = owner.get(self.preview_url(consent))
                self.assertEqual(self.assert_image_response(response, consent).format, fmt)
                self.assert_no_writes(captured)
                self.assertEqual(self.domain_state(), before)

    def test_without_preview_query_image_download_remains_attachment(self):
        trip, consent, owner, _ = self.saved()
        for client in (owner, self.client):
            for suffix in ("", "?unrelated=1"):
                with self.subTest(suffix=suffix):
                    response = client.get(self.url("trip_consent_attachment", consent) + suffix)
                    self.assert_image_response(response, consent, disposition="attachment")
                    self.assertEqual(response["Content-Disposition"],
                        'attachment; filename="trip-attachment-{}.jpg"'.format(consent.reference))

    def test_inline_uuid_filename_and_privacy_security_headers_contain_no_pii(self):
        trip, consent, owner, _ = self.saved()
        response = owner.get(self.preview_url(consent))
        self.assert_image_response(response, consent)
        self.assertEqual(response["Content-Disposition"],
            'inline; filename="trip-attachment-{}.jpg"'.format(consent.reference))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual(response["Cloudflare-CDN-Cache-Control"], "no-store")
        self.assertEqual(response["Pragma"], "no-cache")
        self.assertEqual(response["Expires"], "0")
        self.assertIn("Cookie", response["Vary"])
        disposition = response["Content-Disposition"]
        for private in (self.a[0].user.full_name, self.a[0].user.username,
                        consent.guardian_name, trip.attachment_label, "synthetic-private-proof"):
            self.assertNotIn(private, disposition)

    def test_malformed_preview_values_are_400_before_any_binary_projection(self):
        trip, consent, owner, _ = self.saved()
        before = self.domain_state()
        for query in ("preview=", "preview", "preview=0", "preview=true", "preview=True",
                      "preview=01", "preview=2", "preview=%201", "preview=1%20",
                      "preview=1&preview=1", "preview=1&preview=0", "preview=&preview=1"):
            with self.subTest(query=query):
                with CaptureQueriesContext(connection) as captured:
                    response = owner.get(self.url("trip_consent_attachment", consent) + "?" + query)
                self.assert_unavailable(response, consent, statuses=(400,))
                self.assert_no_blob_select(captured)
                self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_pdf_preview_is_400_but_original_pdf_download_is_unchanged(self):
        trip = self.attachment_trip()
        consent, owner, _ = self.attachment_reply(trip, upload=pdf_file())
        before = self.domain_state()
        for client in (owner, self.client):
            with CaptureQueriesContext(connection) as captured:
                preview = client.get(self.preview_url(consent))
                download = client.get(self.url("trip_consent_attachment", consent))
            self.assert_unavailable(preview, consent, statuses=(400,))
            self.assertEqual(download.status_code, 200)
            self.assertEqual(response_body(download), bytes(consent.attachment))
            self.assertTrue(download.content.startswith(b"%PDF-"))
            self.assertEqual(download["Content-Type"], "application/pdf")
            self.assertEqual(download["Content-Disposition"],
                'attachment; filename="trip-attachment-{}.pdf"'.format(consent.reference))
            self.assert_private(download)
            self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_anonymous_and_missing_reference_are_private_and_never_return_blob(self):
        trip, consent, owner, _ = self.saved()
        with CaptureQueriesContext(connection) as captured:
            anonymous = Client().get(self.preview_url(consent))
        self.assert_unavailable(anonymous, consent, statuses=(302, 403))
        self.assert_no_blob_select(captured)
        self.assert_no_writes(captured)
        missing = self.preview_url(consent).replace(f"/{consent.pk}/attachment/", "/999999999/attachment/")
        for client in (owner, self.client):
            with CaptureQueriesContext(connection) as captured:
                response = client.get(missing)
            self.assert_unavailable(response, consent, statuses=(404,))
            self.assert_no_writes(captured)

    def test_other_student_idor_and_review_token_never_grant_inline_access(self):
        trip, consent, owner, fields = self.saved()
        for participant in (self.a[1], self.b[0]):
            client = self.login(participant.user)
            before = self.domain_state()
            with CaptureQueriesContext(connection) as captured:
                response = client.get(self.preview_url(consent) + "&review_token=" + fields["review_token"]
                    + f"&user={self.a[0].user_id}&confirm=yes")
            self.assert_unavailable(response, consent, statuses=(404,))
            self.assert_guarded_blob_select(captured)
            self.assert_no_writes(captured)
            self.assertEqual(self.domain_state(), before)

    def test_environment_report_grant_system_and_staff_flags_do_not_grant_access(self):
        trip, consent, owner, _ = self.saved()
        User.objects.filter(pk=self.group_supervisor.pk).update(is_staff=True, is_superuser=True)
        for user in (self.group_supervisor, self.limited, self.system):
            client = self.login(user)
            with self.subTest(role=user.role):
                with CaptureQueriesContext(connection) as captured:
                    response = client.get(self.preview_url(consent))
                self.assert_unavailable(response, consent, statuses=(403,))
                self.assert_no_blob_select(captured)
                self.assert_no_writes(captured)

    def test_owner_current_sql_role_active_staff_and_superuser_flags_are_required(self):
        trip, consent, owner, _ = self.saved()
        for changes in ({"is_staff": True}, {"is_superuser": True}, {"is_active": False},
                        {"role": Role.LIMITED_SUPERVISOR}, {"role": Role.GROUP_SUPERVISOR}):
            with self.subTest(changes=changes):
                User.objects.filter(pk=self.a[0].user_id).update(role=Role.PARTICIPANT,
                    is_active=True, is_staff=False, is_superuser=False)
                lazy = services.scoped_consents(self.a[0].user)
                User.objects.filter(pk=self.a[0].user_id).update(**changes)
                self.assertFalse(lazy.filter(pk=consent.pk).exists())
                with CaptureQueriesContext(connection) as captured:
                    response = owner.get(self.preview_url(consent))
                self.assert_unavailable(response, consent, statuses=(302, 403))
                self.assert_no_blob_select(captured)
                self.assert_no_writes(captured)

    def test_manager_revocation_after_dispatch_precedes_binary_projection(self):
        from .elite_trip_views import TripConsentAttachmentView
        trip, consent, owner, _ = self.saved()
        original = TripConsentAttachmentView.get
        for changes in ({"role": Role.GROUP_SUPERVISOR}, {"role": Role.LIMITED_SUPERVISOR},
                        {"role": Role.SUPERADMIN}, {"is_active": False}):
            with self.subTest(changes=changes):
                User.objects.filter(pk=self.general.pk).update(role=Role.GENERAL_SUPERVISOR, is_active=True)
                def revoke(view, request, *args, **kwargs):
                    User.objects.filter(pk=request.user.pk).update(**changes)
                    return original(view, request, *args, **kwargs)
                with mock.patch.object(TripConsentAttachmentView, "get", revoke):
                    with CaptureQueriesContext(connection) as captured:
                        response = self.client.get(self.preview_url(consent))
                self.assert_unavailable(response, consent, statuses=(403, 404))
                self.assert_no_blob_select(captured)

    def test_owner_revocation_or_promotion_after_dispatch_cannot_upgrade_to_manager(self):
        from .elite_trip_views import TripConsentAttachmentView
        trip, consent, owner, _ = self.saved()
        original = TripConsentAttachmentView.get
        for changes in ({"role": Role.GENERAL_SUPERVISOR}, {"is_staff": True},
                        {"is_superuser": True}, {"is_active": False}):
            with self.subTest(changes=changes):
                User.objects.filter(pk=self.a[0].user_id).update(role=Role.PARTICIPANT,
                    is_active=True, is_staff=False, is_superuser=False)
                def revoke(view, request, *args, **kwargs):
                    User.objects.filter(pk=request.user.pk).update(**changes)
                    return original(view, request, *args, **kwargs)
                with mock.patch.object(TripConsentAttachmentView, "get", revoke):
                    with CaptureQueriesContext(connection) as captured:
                        response = owner.get(self.preview_url(consent))
                self.assert_unavailable(response, consent, statuses=(403, 404))
                self.assert_no_blob_select(captured)

    def test_final_binary_select_rechecks_revocation_after_scope_was_constructed(self):
        trip, consent, owner, _ = self.saved()
        original = services.scoped_consents
        for actor, client in ((self.a[0].user, owner), (self.general, self.client)):
            with self.subTest(role=actor.role):
                def revoke_after_scope(user):
                    query = original(user)
                    User.objects.filter(pk=user.pk).update(is_active=False)
                    return query
                with mock.patch.object(services, "scoped_consents", revoke_after_scope):
                    with CaptureQueriesContext(connection) as captured:
                        response = client.get(self.preview_url(consent))
                self.assert_unavailable(response, consent, statuses=(404,))
                blob_selects = [row["sql"] for row in captured if re.search(
                    r'^\s*SELECT\s+"participants_guardiantripconsent"\."attachment"', row["sql"], re.I)]
                self.assertEqual(len(blob_selects), 1)
                self.assertIn("EXISTS", blob_selects[0].upper())
                for guard in ('"is_active"', '"role"', '"frozen_member"', '"approved_at"'):
                    self.assertIn(guard, blob_selects[0])
                if actor.role == Role.PARTICIPANT:
                    self.assert_guarded_blob_select(captured)
                User.objects.filter(pk=actor.pk).update(is_active=True)

    def test_get_preview_detail_and_download_never_write_history_or_storage(self):
        trip, consent, owner, _ = self.saved()
        before = self.domain_state()
        history = self.history(trip)
        with tempfile.TemporaryDirectory(prefix="trip-preview-test-") as directory:
            with override_settings(MEDIA_ROOT=directory):
                with mock.patch.object(default_storage, "save", side_effect=AssertionError("GET must not save")), \
                     mock.patch.object(default_storage, "delete", side_effect=AssertionError("GET must not delete")):
                    for client in (owner, self.client):
                        for url in (self.preview_url(consent), self.url("trip_consent_attachment", consent),
                                    self.url("trip_consent_detail", consent)):
                            with CaptureQueriesContext(connection) as captured:
                                response = client.get(url)
                                self.assertEqual(response.status_code, 200)
                                response_body(response)
                            self.assert_no_writes(captured)
                            self.assert_private(response)
                self.assertEqual(list(Path(directory).rglob("*")), [])
        self.assertEqual(self.domain_state(), before)
        self.assert_history(trip, history)

    def test_closed_trip_keeps_owner_and_manager_image_archive_readable(self):
        trip, consent, owner, _ = self.saved()
        self.transition(trip, "close")
        before = self.domain_state()
        for client in (owner, self.client):
            with CaptureQueriesContext(connection) as captured:
                response = client.get(self.preview_url(consent))
                detail = client.get(self.url("trip_consent_detail", consent))
            self.assert_image_response(response, consent)
            self.assertEqual(detail.context["attachment_preview_url"], self.preview_url(consent))
            self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_cancelled_trip_preview_is_manager_only_without_erasing_archive(self):
        trip, consent, owner, _ = self.saved()
        self.transition(trip, "cancel")
        second_manager = self.login(self.general2)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            response = owner.get(self.preview_url(consent))
        self.assert_unavailable(response, consent, statuses=(404,))
        self.assert_guarded_blob_select(captured)
        self.assert_no_writes(captured)
        for manager in (self.client, second_manager):
            self.assert_image_response(manager.get(self.preview_url(consent)), consent)
        self.assertEqual(self.domain_state(), before)

    def test_removed_nomination_retains_private_owned_preview_not_an_invitation(self):
        trip, consent, owner, _ = self.saved(student_visibility="selected")
        history = self.history(trip)
        self.update(trip, selected_ids=[str(self.b[0].pk)])
        for closed in (False, True):
            if closed:
                self.transition(trip, "close")
            before = self.domain_state()
            with CaptureQueriesContext(connection) as captured:
                for client in (owner, self.client):
                    self.assert_image_response(client.get(self.preview_url(consent)), consent)
                detail = owner.get(self.url("trip_consent_detail", consent))
                invitation = owner.get(self.url("trip_invitation", self.nomination(trip)))
            self.assertEqual(detail.context["attachment_preview_url"], self.preview_url(consent))
            self.assertEqual(invitation.status_code, 404)
            self.assert_no_writes(captured)
            self.assertEqual(self.domain_state(), before)
            self.assert_history(trip, history)

    def test_invalid_stored_hash_mime_size_or_missing_file_never_returns_inline_bytes(self):
        trip, consent, owner, _ = self.saved()
        clean = {"attachment": bytes(consent.attachment), "attachment_mime": consent.attachment_mime,
                 "attachment_sha256": consent.attachment_sha256}
        oversized = b"x" * (MAX_OUTPUT_BYTES + 1)
        cases = ({"attachment_sha256": "0" * 64}, {"attachment_mime": "text/html"},
                 {"attachment_mime": "image/svg+xml"}, {"attachment": oversized,
                  "attachment_sha256": hashlib.sha256(oversized).hexdigest()},
                 {"attachment": None}, {"attachment": b""})
        for changes in cases:
            with self.subTest(fields=list(changes), mime=changes.get("attachment_mime")):
                GuardianTripConsent.objects.filter(pk=consent.pk).update(**{**clean, **changes})
                consent.refresh_from_db()
                before = self.domain_state()
                for client in (owner, self.client):
                    for url in (self.preview_url(consent), self.url("trip_consent_attachment", consent)):
                        with CaptureQueriesContext(connection) as captured:
                            response = client.get(url)
                        self.assert_unavailable(response, consent)
                        self.assert_no_writes(captured)
                self.assertEqual(self.domain_state(), before)

    def test_image_detail_uses_native_details_lazy_image_fullsize_link_and_deferred_blob(self):
        trip, consent, owner, _ = self.saved()
        before = self.domain_state()
        for client in (owner, self.client):
            with CaptureQueriesContext(connection) as captured:
                page = client.get(self.url("trip_consent_detail", consent))
            self.assertEqual(page.status_code, 200)
            self.assert_private(page)
            self.assertEqual(page.context["attachment_preview_url"], self.preview_url(consent))
            self.assertEqual(page.context["attachment_download_url"], self.url("trip_consent_attachment", consent))
            self.assertIn("attachment", page.context["consent"].get_deferred_fields())
            self.assert_no_blob_select(captured)
            self.assert_no_writes(captured)
            html = page.content.decode()
            self.assertNotIn(base64.b64encode(bytes(consent.attachment)).decode(), html)
            self.assertNotIn("data:" + consent.attachment_mime, html)
            self.assertNotRegex(html, r"(?i)<(?:iframe|object|embed)\b")
            details = re.findall(r"<details\b[^>]*>(.*?)</details>", html, re.S | re.I)
            sections = [section for section in details if "معاينة صورة المرفق" in section]
            self.assertEqual(len(sections), 1)
            self.assertIn("<summary>معاينة صورة المرفق</summary>", sections[0])
            tags = _Tags(sections[0]).tags
            images = [attrs for tag, attrs in tags if tag == "img"]
            self.assertEqual(len(images), 1)
            self.assertEqual(images[0]["src"], self.preview_url(consent))
            self.assertEqual(images[0].get("loading"), "lazy")
            style = images[0].get("style", "").replace(" ", "")
            self.assertIn("max-width:100%", style)
            self.assertIn("aspect-ratio:auto", style)
            fullsize = [attrs for tag, attrs in tags if tag == "a" and attrs.get("href") == self.preview_url(consent)]
            self.assertEqual(len(fullsize), 1)
            self.assertEqual(fullsize[0].get("target"), "_blank")
            self.assertTrue({"noopener", "noreferrer"}.issubset(set(fullsize[0].get("rel", "").split())))
            self.assertNotIn("download", fullsize[0])
        self.assertEqual(self.domain_state(), before)

    def test_pdf_and_no_attachment_details_have_no_preview_url_or_inline_document(self):
        pdf_trip = self.attachment_trip()
        pdf_consent, pdf_owner, _ = self.attachment_reply(pdf_trip, upload=pdf_file())
        empty_trip = self.approved_trip()
        empty_consent, _ = self.final_reply(self.nomination(empty_trip))
        empty_owner = self.login(self.a[0].user)
        before = self.domain_state()
        for consent, owner, has_file in ((pdf_consent, pdf_owner, True), (empty_consent, empty_owner, False)):
            for client in (owner, self.client):
                with CaptureQueriesContext(connection) as captured:
                    page = client.get(self.url("trip_consent_detail", consent))
                self.assertEqual(page.status_code, 200)
                self.assertFalse(page.context["attachment_preview_url"])
                self.assertEqual(bool(page.context["attachment_download_url"]), has_file)
                self.assertEqual(page.context["has_attachment"], has_file)
                self.assertNotContains(page, "?preview=1")
                self.assertNotContains(page, "<summary>معاينة صورة المرفق</summary>")
                self.assertNotRegex(page.content.decode(), r"(?i)<(?:iframe|object|embed)\b")
                self.assert_no_blob_select(captured)
                self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_simulation_rewrites_preview_url_and_enforces_simulated_ownership(self):
        trip, consent, owner, _ = self.saved()
        second_manager = self.login(self.general2)
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            page = self.client.get(self.simulation_url(self.a[0], "trip_consent_detail", consent))
        expected = self.simulation_url(self.a[0], "trip_consent_attachment", consent) + "?preview=1"
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["attachment_preview_url"], expected)
        self.assertContains(page, 'src="' + expected + '"')
        self.assertContains(page, 'href="' + expected + '"')
        self.assert_no_blob_select(captured)
        self.assert_no_writes(captured)
        for manager in (self.client, second_manager):
            with CaptureQueriesContext(connection) as captured:
                response = manager.get(expected)
                denied = manager.get(self.simulation_url(self.a[1], "trip_consent_attachment", consent) + "?preview=1")
            self.assert_image_response(response, consent)
            self.assert_unavailable(denied, consent, statuses=(404,))
            self.assert_guarded_blob_select(captured)
            self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)

    def test_simulation_current_target_and_actor_filters_and_no_post_are_enforced(self):
        trip, consent, owner, _ = self.saved()
        url = self.simulation_url(self.a[0], "trip_consent_attachment", consent) + "?preview=1"
        before = self.domain_state()
        for method in (self.client.post, self.client.put, self.client.patch, self.client.delete):
            with CaptureQueriesContext(connection) as captured:
                response = method(url, {"action": "submit", "confirm": "yes"})
            self.assert_unavailable(response, consent, statuses=(405,))
            self.assert_no_blob_select(captured)
            self.assert_no_writes(captured)
        self.assertEqual(self.domain_state(), before)
        for changes in ({"is_staff": True}, {"is_superuser": True}, {"is_active": False},
                        {"role": Role.LIMITED_SUPERVISOR}):
            User.objects.filter(pk=self.a[0].user_id).update(role=Role.PARTICIPANT,
                is_active=True, is_staff=False, is_superuser=False)
            User.objects.filter(pk=self.a[0].user_id).update(**changes)
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(url)
            self.assert_unavailable(response, consent, statuses=(404,))
            self.assert_no_blob_select(captured)
            self.assert_no_writes(captured)
        User.objects.filter(pk=self.a[0].user_id).update(role=Role.PARTICIPANT,
            is_active=True, is_staff=False, is_superuser=False)
        for user in (self.group_supervisor, self.limited, self.system):
            client = self.login(user)
            with CaptureQueriesContext(connection) as captured:
                response = client.get(url)
            self.assert_unavailable(response, consent, statuses=(403,))
            self.assert_no_blob_select(captured)
            self.assert_no_writes(captured)

    def test_actual_service_worker_bypasses_image_and_document_preview_queries(self):
        trip, consent, owner, _ = self.saved()
        url = self.preview_url(consent)
        self.assert_image_response(owner.get(url), consent)
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node is required to execute the real PWA fetch handler")
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert').strict;
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const listeners = {};
let fetches = 0, cacheCalls = 0;
const context = {
  URL, Request, Response,
  self: {location: {origin: 'https://synthetic.test'},
         addEventListener: (name, handler) => {listeners[name] = handler;}},
  fetch: async request => {fetches++; return new Response('network-only');},
  caches: {open: async () => {cacheCalls++; throw Error('Unexpected private cache access');},
           match: async () => {cacheCalls++; throw Error('Unexpected private cache match');}}
};
vm.runInNewContext(fs.readFileSync(input.worker, 'utf8'), context);
assert.equal(typeof listeners.fetch, 'function');
(async () => {
  const cases = [
    {path: input.path, mode: 'no-cors', destination: 'image'},
    {path: input.path, mode: 'navigate', destination: 'image'},
    {path: input.path, mode: 'navigate', destination: 'document'},
    {path: input.base, mode: 'navigate', destination: 'document'},
    {path: input.base + '?preview=1&preview=0', mode: 'navigate', destination: 'document'},
    {path: input.base + '?preview=0', mode: 'navigate', destination: 'document'}
  ];
  for (const item of cases) {
    let intercepted = false;
    listeners.fetch({request: {method: 'GET', url: 'https://synthetic.test' + item.path,
      mode: item.mode, destination: item.destination},
      respondWith: () => {intercepted = true;},
      waitUntil: () => {throw Error('Unexpected private background/cache work');}});
    assert.equal(intercepted, false, JSON.stringify(item));
  }
  assert.equal(fetches, 0);
  assert.equal(cacheCalls, 0);
  let pending;
  listeners.fetch({request: {method: 'GET', mode: 'navigate', destination: 'document',
      url: 'https://synthetic.test/participants/dashboard/'},
      respondWith: value => {pending = value;}});
  assert.ok(pending, 'Positive control must execute the registered handler');
  assert.equal(await (await pending).text(), 'network-only');
  assert.equal(fetches, 1);
  assert.equal(cacheCalls, 0);
  console.log(JSON.stringify({bypassed: cases.length, positiveControl: true}));
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        before = self.domain_state()
        result = subprocess.run([node, "-e", script], input=json.dumps({
            "worker": str(Path(settings.BASE_DIR) / "static/js/pwa-service-worker.js"),
            "path": url, "base": self.url("trip_consent_attachment", consent)}),
            text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"bypassed": 6, "positiveControl": True})
        self.assertEqual(self.domain_state(), before)
