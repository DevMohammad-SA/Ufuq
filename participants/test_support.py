"""Private support regressions: synthetic local test databases only."""
import io
import re
import uuid
from html.parser import HTMLParser
from unittest.mock import patch

from PIL import Image, PngImagePlugin
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import Role, User
from .models import Participant, SupportMessage, SupportTicket
from .support import create_ticket, support_nav_state
from .support_forms import MAX_INPUT_BYTES
from .test_elite_trip_consents import EliteTripFixtureMixin, hidden_value


class SupportFormHTML(HTMLParser):
    """Extract actual successful hidden controls, preserving duplicates."""
    def __init__(self, response):
        super().__init__()
        self.forms, self.ids, self.current = [], [], None
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and "support-form" in attrs.get("class", "").split():
            self.current = {}
            self.forms.append(self.current)
        if self.current is not None:
            if attrs.get("id"):
                self.ids.append(attrs["id"])
            if tag == "input" and attrs.get("type") == "hidden" and attrs.get("name"):
                self.current.setdefault(attrs["name"], []).append(attrs.get("value", ""))

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


def png_upload(*, metadata=False, size=(80, 40), animated=False):
    from django.core.files.uploadedfile import SimpleUploadedFile
    image = Image.new("RGB", size, "white")
    stream = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text("private", "synthetic-secret-metadata")
    if animated:
        image.save(stream, format="PNG", save_all=True,
                   append_images=[Image.new("RGB", size, "black")], duration=100, loop=0)
    else:
        image.save(stream, format="PNG", pnginfo=info)
    return SimpleUploadedFile("question.png", stream.getvalue(), content_type="image/png")


class SupportTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=2)

    def setUp(self):
        self.student_client = self.login(self.a[0].user)
        self.general_client = self.login(self.general)
        self.new_url = reverse("participants:support_new")
        self.list_url = reverse("participants:support_list")

    def data(self, **changes):
        data = {"subject": "سؤال مصطنع للدعم", "body": "كيف أتابع مهمتي؟", "request_nonce": str(uuid.uuid4())}
        data.update(changes)
        return data

    def ticket(self, student=None, image=False):
        student = student or self.a[0]
        data = self.data()
        files = {"image": png_upload(metadata=True)} if image else None
        return create_ticket(student.user, data, files)[0]

    def detail(self, ticket):
        return reverse("participants:support_detail", kwargs={"pk": ticket.pk})

    def image_url(self, ticket, message=None):
        message = message or ticket.messages.only("pk").get()
        return reverse("participants:support_image", kwargs={"ticket_pk": ticket.pk, "message_pk": message.pk})

    def reply(self, ticket, **changes):
        data = {"action": "reply", "body": "رد مصطنع", "request_nonce": str(uuid.uuid4()), "version": str(ticket.version)}
        data.update(changes)
        return data

    def private(self, response):
        for name in ("Cache-Control", "CDN-Cache-Control", "Cloudflare-CDN-Cache-Control"):
            self.assertIn("no-store", response[name])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_create_without_image_saved_and_general_and_environment_receive(self):
        response = self.student_client.post(self.new_url, self.data())
        self.assertEqual(response.status_code, 302)
        ticket = SupportTicket.objects.get()
        self.assertEqual(ticket.participant_id, self.a[0].pk)
        self.assertEqual(ticket.messages.get().body, "كيف أتابع مهمتي؟")
        for actor in (self.general, self.general2, self.group_supervisor):
            response = self.login(actor).get(self.list_url)
            self.assertContains(response, ticket.subject)
            self.private(response)

    def test_student_only_own_tickets_and_images_before_binary_select(self):
        ticket = self.ticket(self.b[0], image=True)
        self.assertNotContains(self.student_client.get(self.list_url), ticket.subject)
        self.assertEqual(self.student_client.get(self.detail(ticket)).status_code, 404)
        with CaptureQueriesContext(connection) as queries:
            response = self.student_client.get(self.image_url(ticket))
        self.assertEqual(response.status_code, 404)
        self.private(response)
        self.assertNotIn('"participants_supportmessage"."image"', "\n".join(q["sql"] for q in queries))

    def test_environment_current_multigroup_scope_and_transfer(self):
        a_ticket, b_ticket = self.ticket(), self.ticket(self.b[0])
        client = self.login(self.group_supervisor)
        self.assertEqual(client.get(self.detail(a_ticket)).status_code, 200)
        self.assertEqual(client.get(self.detail(b_ticket)).status_code, 404)
        self.group_b.supervisor.add(self.group_supervisor)
        self.assertEqual(client.get(self.detail(b_ticket)).status_code, 200)
        self.group_b.supervisor.remove(self.group_supervisor)
        Participant.objects.filter(pk=self.a[0].pk).update(group=self.group_b)
        self.assertEqual(client.get(self.detail(a_ticket)).status_code, 404)
        self.assertEqual(self.general_client.get(self.detail(a_ticket)).status_code, 200)

    def test_student_without_group_can_ask_general(self):
        ticket = self.ticket(self.ungrouped)
        self.assertEqual(self.general_client.get(self.detail(ticket)).status_code, 200)
        self.assertEqual(self.login(self.group_supervisor).get(self.detail(ticket)).status_code, 404)

    def test_system_limited_and_privileged_student_denied(self):
        ticket = self.ticket()
        for actor in (self.system, self.limited, self.wrong_role.user):
            for url in (self.list_url, self.detail(ticket), self.new_url):
                self.assertEqual(self.login(actor).get(url).status_code, 403)
        User.objects.filter(pk=self.a[0].user_id).update(is_staff=True)
        self.assertEqual(self.student_client.get(self.list_url).status_code, 403)

    def test_image_normalized_private_and_metadata_stripped(self):
        response = self.student_client.post(self.new_url, self.data(image=png_upload(metadata=True, size=(2000, 1000))))
        self.assertEqual(response.status_code, 302)
        ticket = SupportTicket.objects.get()
        message = ticket.messages.get()
        self.assertEqual((message.image_width, message.image_height), (1600, 800))
        self.assertNotIn(b"synthetic-secret-metadata", bytes(message.image))
        response = self.student_client.get(self.image_url(ticket, message))
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response.content, bytes(message.image))
        self.private(response)

    def test_invalid_svg_corrupt_and_animated_images_do_not_create(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        for upload in (SimpleUploadedFile("bad.png", b"<svg><script/></svg>", content_type="image/png"),
                       SimpleUploadedFile("bad.jpg", b"not an image"), png_upload(animated=True)):
            response = self.student_client.post(self.new_url, self.data(image=upload))
            self.assertEqual(response.status_code, 400)
            self.assertEqual(SupportTicket.objects.count(), 0)
            self.private(response)

    def test_oversized_image_and_pixel_limit_rejected(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        response = self.student_client.post(self.new_url, self.data(image=SimpleUploadedFile("big.png", b"x" * (MAX_INPUT_BYTES + 1))))
        self.assertEqual(response.status_code, 400)
        with patch("participants.support_forms.MAX_PIXELS", 100):
            response = self.student_client.post(self.new_url, self.data(image=png_upload()))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(SupportTicket.objects.exists())

    def test_repeated_fields_unknown_fields_and_nonce_invalid_rejected(self):
        for changes in ({"body": ["one", "two"]}, {"subject": ["one", "two"]},
                        {"request_nonce": "invalid"}, {"participant": str(self.b[0].pk)},
                        {"image": "not-file"}, {"subject": "x" * 151}, {"body": "x" * 4001}):
            response = self.student_client.post(self.new_url, self.data(**changes))
            self.assertEqual(response.status_code, 400)
        self.assertFalse(SupportTicket.objects.exists())

    def test_identical_create_retry_no_duplicate_changed_payload_denied(self):
        data = self.data()
        self.assertEqual(self.student_client.post(self.new_url, data).status_code, 302)
        self.assertEqual(self.student_client.post(self.new_url, data).status_code, 302)
        self.assertEqual(SupportTicket.objects.count(), 1)
        self.assertEqual(SupportMessage.objects.count(), 1)
        self.assertEqual(self.student_client.post(self.new_url, {**data, "body": "different"}).status_code, 400)
        self.assertEqual(SupportMessage.objects.count(), 1)

    def test_exact_reply_retry_bypasses_stale_version_without_repeat(self):
        ticket = self.ticket()
        data = self.reply(ticket)
        for _ in range(2):
            self.assertEqual(self.student_client.post(self.detail(ticket), data).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.version, 2)
        self.assertEqual(ticket.messages.count(), 2)
        response = self.student_client.post(self.detail(ticket), {**data, "body": "changed"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ticket.messages.count(), 2)

    def test_stale_reply_conflict_and_staff_status_student_reopens(self):
        ticket = self.ticket()
        stale = self.reply(ticket)
        status_data = {"action": "status", "status": "closed", "version": "1", "request_nonce": str(uuid.uuid4())}
        self.assertEqual(self.general_client.post(self.detail(ticket), status_data).status_code, 302)
        response = self.student_client.post(self.detail(ticket), stale)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "رد مصطنع", status_code=409)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "closed")
        self.assertEqual(self.student_client.post(self.detail(ticket), self.reply(ticket)).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "open")
        self.assertEqual(ticket.messages.count(), 3)

    def test_student_status_action_and_cross_scope_post_denied(self):
        ticket = self.ticket()
        response = self.student_client.post(self.detail(ticket), {"action": "status", "status": "closed", "version": "1", "request_nonce": str(uuid.uuid4())})
        self.assertEqual(response.status_code, 403)
        foreign = self.ticket(self.b[0])
        response = self.student_client.post(self.detail(foreign), self.reply(foreign))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(foreign.messages.count(), 1)

    def test_assignment_revoked_before_post_denied(self):
        ticket = self.ticket()
        client = self.login(self.group_supervisor)
        self.assertEqual(client.get(self.detail(ticket)).status_code, 200)
        self.group_a.supervisor.remove(self.group_supervisor)
        self.assertEqual(client.post(self.detail(ticket), self.reply(ticket)).status_code, 404)
        self.assertEqual(ticket.messages.count(), 1)

    def test_assignment_revocation_before_lazy_message_select_hides_bodies(self):
        from django.core.paginator import Paginator
        ticket = self.ticket()
        original = Paginator.get_page

        def revoke_after_count(paginator, number):
            page = original(paginator, number)
            if getattr(paginator.object_list, "model", None) is SupportMessage:
                self.group_a.supervisor.remove(self.group_supervisor)
            return page

        with patch("participants.support_views.Paginator.get_page", revoke_after_count):
            response = self.login(self.group_supervisor).get(self.detail(ticket))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, ticket.messages.get().body)
        self.assertContains(response, "لا توجد رسائل بعد")

    def test_role_and_activity_revocation(self):
        ticket = self.ticket()
        client = self.login(self.general)
        User.objects.filter(pk=self.general.pk).update(role=Role.LIMITED_SUPERVISOR)
        self.assertEqual(client.post(self.detail(ticket), self.reply(ticket)).status_code, 403)
        User.objects.filter(pk=self.a[0].user_id).update(is_active=False)
        self.assertIn(self.student_client.post(self.new_url, self.data()).status_code, (302, 403))
        self.assertEqual(SupportTicket.objects.count(), 1)

    def test_create_atomic_rollback_on_message_failure(self):
        with patch.object(SupportMessage.objects, "create", side_effect=RuntimeError("synthetic failure")):
            response = self.student_client.post(self.new_url, self.data())
        self.assertEqual(response.status_code, 500)
        self.assertFalse(SupportTicket.objects.exists())
        self.private(response)

    def test_no_get_writes_no_binary_in_html_and_pagination(self):
        ticket = self.ticket(image=True)
        for index in range(21):
            SupportMessage.objects.create(ticket=ticket, author=self.general, author_kind="staff", author_name="الدعم",
                body=f"رد مصطنع {index}", request_nonce=uuid.uuid4(), payload_sha256="0" * 64)
        for url in (self.list_url, self.new_url, self.detail(ticket)):
            with CaptureQueriesContext(connection) as queries:
                response = self.student_client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(any(re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE)\b", q["sql"], re.I) for q in queries))
            self.assertNotIn('"participants_supportmessage"."image"', "\n".join(q["sql"] for q in queries))
        response = self.student_client.get(self.detail(ticket), {"page": 2})
        self.assertEqual(len(response.context["thread"]), 2)

    def test_early_csrf_malformed_and_anonymous_cache_protection(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.a[0].user)
        response = client.post(self.new_url, self.data())
        self.assertEqual(response.status_code, 403)
        self.private(response)
        for url, status in (("/participants/support/missing/", 404), ("/participants/support", 301), (self.list_url, 302)):
            response = Client().get(url)
            self.assertEqual(response.status_code, status)
            self.private(response)

    def test_csrf_valid_form_success(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.a[0].user)
        response = client.get(self.new_url)
        data = self.data(csrfmiddlewaretoken=hidden_value(response, "csrfmiddlewaretoken"))
        self.assertEqual(client.post(self.new_url, data).status_code, 302)

    def test_native_reply_and_status_hidden_controls_save_with_valid_csrf(self):
        ticket = self.ticket()
        for actor, action in ((self.a[0].user, "reply"), (self.general, "reply"), (self.general, "status")):
            client = Client(enforce_csrf_checks=True)
            client.force_login(actor)
            parser = SupportFormHTML(client.get(self.detail(ticket)))
            self.assertEqual(len(parser.ids), len(set(parser.ids)))
            data = next(item for item in parser.forms if item.get("action") == [action])
            self.assertTrue(all(len(values) == 1 for values in data.values()))
            data["body" if action == "reply" else "status"] = "رد من النموذج الفعلي" if action == "reply" else "closed"
            response = client.post(self.detail(ticket), data)
            self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.version, 4)
        self.assertEqual(ticket.messages.count(), 4)
        self.assertEqual(ticket.status, "closed")

    def test_filters_scoped_and_html_escaped(self):
        ticket = self.ticket()
        SupportTicket.objects.filter(pk=ticket.pk).update(subject="<script>unsafe</script>")
        response = self.student_client.get(self.list_url)
        self.assertNotContains(response, "<script>unsafe</script>")
        self.assertContains(response, "&lt;script&gt;unsafe&lt;/script&gt;")
        self.assertEqual(self.student_client.get(self.list_url, {"status": "invalid"}).status_code, 400)
        self.assertEqual(self.login(self.group_supervisor).get(self.list_url, {"group": self.group_b.pk}).status_code, 404)

    def test_nav_scoped_active_count_and_original_bottom_primaries(self):
        from .views import build_navbar
        self.ticket()
        self.ticket(self.b[0])
        self.assertEqual(support_nav_state(self.group_supervisor), {"enabled": True, "count": 1})
        self.assertEqual(support_nav_state(self.general)["count"], 2)
        self.assertFalse(support_nav_state(self.system)["enabled"])
        entries = build_navbar(self.a[0].user, "support")
        self.assertEqual([e["key"] for e in entries if e["mobile_primary"]], ["home", "tasks", "store"])
        self.assertEqual(next(e for e in entries if e["key"] == "support")["badge_count"], 1)

    def test_simulation_reads_disabled_forms_private_image_no_writes(self):
        ticket = self.ticket(image=True)
        prefix = reverse("participants:student_simulation_start", kwargs={"student_pk": self.a[0].pk})
        for path in (self.list_url, self.new_url, self.detail(ticket), self.image_url(ticket)):
            url = prefix + path.lstrip("/")
            with CaptureQueriesContext(connection) as queries:
                response = self.general_client.get(url)
            self.assertEqual(response.status_code, 200)
            self.private(response)
            self.assertFalse(any(re.match(r"\s*(INSERT|UPDATE|DELETE)\b", q["sql"], re.I) for q in queries))
            if path in (self.new_url, self.detail(ticket)):
                self.assertContains(response, "disabled")
            self.assertEqual(self.general_client.post(url, self.data()).status_code, 405)
        self.assertEqual(ticket.messages.count(), 1)
