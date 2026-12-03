"""Cancelled trips are hidden, not deleted; local synthetic databases only."""
from unittest import mock

from django.test import TestCase

from . import elite_trips as services
from . import trip_notifications as notifications
from .models import EliteTrip, EliteTripNotification
from .test_elite_trip_consents import EliteTripFixtureMixin


class CancelledTripVisibilityTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=2)

    def setUp(self):
        self.client.force_login(self.general)

    def published(self, title):
        return self.approved_trip(title=title,
            selected_ids=[str(self.a[0].pk), str(self.b[0].pk)])

    def cancel(self, trip):
        return services.change_trip_status(self.general, trip.pk, EliteTrip.Status.CANCELLED,
                                          trip.version, "yes")

    def assert_hidden_pages(self, client, title):
        for route in ("dashboard", "student_trips"):
            response = client.get(self.url(route))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, title)
            self.assert_private(response)
        response = client.get(self.url("trip_notifications"))
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertNotIn(title, response.content.decode())
        return data

    def test_drafts_and_cancelled_unapproved_drafts_never_appear_or_emit(self):
        draft = self.create_trip()
        self.save_trip(draft, title="مسودة مخفية مصطنعة")
        cancelled = self.create_trip()
        self.save_trip(cancelled, title="مسودة ملغاة مصطنعة")
        self.cancel(cancelled)
        clients = [self.login(student.user) for student in self.a]
        before = self.domain_state()
        for client in clients:
            for title in (draft.title, cancelled.title):
                data = self.assert_hidden_pages(client, title)
                self.assertEqual(data["notifications"], [])
                self.assertEqual(data["attention_count"], 0)
                self.assertEqual(data["unread_count"], 0)
        self.assertFalse(EliteTripNotification.objects.exists())
        self.assertEqual(self.domain_state(), before)

    def test_selected_and_non_selected_lose_cards_and_all_old_events_not_history(self):
        trip = self.published("تجريبي ملغى لا يظهر للطلاب")
        original = EliteTripNotification.objects.get(nomination=self.nomination(trip))
        notifications.mark_notification_read(self.a[0].user, original.pk)
        trip = self.cancel(trip)
        clients = [(student, self.login(student.user)) for student in self.a]
        before = self.domain_state()
        for student, client in clients:
            data = self.assert_hidden_pages(client, trip.title)
            self.assertEqual(data["notifications"], [])
            self.assertEqual(data["attention_count"], 0)
            self.assertEqual(data["unread_count"], 0)
            self.assertFalse(services.own_nominations(student.user).exists())
            self.assertEqual(services.student_trip_cards(student.user), [])
            self.assertEqual(services.pending_trip_invitation_count(student.user), 0)
        self.assertEqual(EliteTripNotification.objects.filter(nomination__trip=trip).count(), 8)
        self.assertEqual(self.domain_state(), before)

    def test_other_approved_and_closed_trips_and_counts_stay_visible(self):
        cancelled = self.published("ملغاة مصطنعة مخفية")
        approved = self.published("معتمدة مصطنعة ظاهرة")
        closed = self.published("مغلقة مصطنعة ظاهرة")
        closed = services.change_trip_status(self.general, closed.pk, "closed", closed.version, "yes")
        self.cancel(cancelled)
        clients = [(student, self.login(student.user)) for student in self.a]
        before = self.domain_state()
        for student, client in clients:
            data = self.assert_hidden_pages(client, cancelled.title)
            cards = services.student_trip_cards(student.user)
            self.assertEqual({card["trip_id"] for card in cards}, {approved.pk, closed.pk})
            self.assertEqual(data["unread_count"], 3)
            self.assertEqual(data["attention_count"], 2)
            self.assertEqual(len(data["notifications"]), 3)
            for route in ("dashboard", "student_trips"):
                response = client.get(self.url(route))
                self.assertContains(response, approved.title)
                self.assertContains(response, closed.title)
        self.assertEqual(self.domain_state(), before)

    def test_old_links_and_pending_submit_are_private_404_without_mutations(self):
        trip = self.published("ملغاة برابط قديم")
        nomination = self.nomination(trip)
        student, payload, _ = self.review_reply(nomination)
        event = EliteTripNotification.objects.get(nomination=nomination)
        self.cancel(trip)
        before = self.domain_state()
        for response in (
            student.get(self.url("trip_invitation", nomination)),
            student.post(self.url("trip_invitation", nomination), payload),
            student.post(self.url("trip_invitation", nomination), self.consent_data()),
            student.post(self.url("trip_notification_read", event), {"action": "read"},
                         HTTP_ACCEPT="application/json"),
        ):
            self.assertEqual(response.status_code, 404)
            self.assert_private(response)
        self.assertEqual(self.domain_state(), before)

    def test_cancelled_consents_hidden_for_owner_but_manager_keeps_complete_record(self):
        trip = self.published("رحلة ملغاة بسجل محفوظ")
        nomination = self.nomination(trip)
        consent, _ = self.final_reply(nomination, notes="ملاحظة ولي محفوظة")
        self.cancel(trip)
        student = self.login(nomination.participant.user)
        before = self.domain_state()
        with mock.patch("participants.elite_trip_pdf.render_consent_pdf", return_value=b"%PDF-synthetic") as render:
            for route in ("trip_consent_detail", "trip_consent_pdf"):
                response = student.get(self.url(route, consent))
                self.assertEqual(response.status_code, 404)
                self.assert_private(response)
            render.assert_not_called()
            for route in ("elite_trip_list", "elite_trip_review", "elite_trip_responses"):
                response = self.client.get(self.url(route, None if route == "elite_trip_list" else trip))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, trip.title)
            detail = self.client.get(self.url("trip_consent_detail", consent))
            self.assertEqual(detail.status_code, 200)
            self.assertContains(detail, "ملاحظة ولي محفوظة")
            pdf = self.client.get(self.url("trip_consent_pdf", consent))
            self.assertEqual(pdf.status_code, 200)
            self.assert_private(pdf)
            render.assert_called_once()
            self.assertEqual(render.call_args.args[0]["consent"].pk, consent.pk)
        self.assertEqual(self.domain_state(), before)

    def test_cancel_after_close_hides_all_versions_without_marking_events_read(self):
        trip = self.published("أرشيف ملغى مخفي")
        trip = services.change_trip_status(self.general, trip.pk, "closed", trip.version, "yes")
        self.assertEqual(notifications.own_trip_notifications(self.a[0].user).count(), 2)
        self.cancel(trip)
        student = self.login(self.a[0].user)
        before = self.domain_state()
        data = self.assert_hidden_pages(student, trip.title)
        self.assertEqual(data["attention_count"], 0)
        self.assertEqual(data["notifications"], [])
        self.assertEqual(EliteTripNotification.objects.filter(nomination__trip=trip, read_at=None).count(), 12)
        self.assertEqual(self.domain_state(), before)
