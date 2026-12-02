"""Synthetic display-only regressions; never use production accounts/data."""
from datetime import time
from types import ModuleType
from unittest import mock
import sys

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase

from .elite_trip_forms import EliteTripForm
from .templatetags.trip_times import trip_time_12h
from .test_elite_trip_consents import EliteTripFixtureMixin


class TripTimeFilterTests(SimpleTestCase):
    def test_midnight_noon_morning_and_evening(self):
        cases = {
            "00:00": "12:00 ص", "00:05:00": "12:05 ص",
            "01:02": "1:02 ص", "11:59:00": "11:59 ص",
            "12:00": "12:00 م", "12:35:00": "12:35 م",
            "13:05": "1:05 م", "19:15:00": "7:15 م",
            "23:59": "11:59 م",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(trip_time_12h(raw), expected)
                self.assertEqual(trip_time_12h(time.fromisoformat(raw)), expected)

    def test_nonzero_seconds_and_fraction_are_not_rounded(self):
        for raw, expected in [
            ("19:15:09", "7:15:09 م"),
            ("00:00:01", "12:00:01 ص"),
            ("12:35:00.123400", "12:35:00.1234 م"),
            ("19:15:00+03:00", "7:15 م"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(trip_time_12h(raw), expected)

    def test_missing_or_malformed_clocks_do_not_invent_a_time(self):
        for raw in (None, "", "not-a-time", "25:00", "12:99", 0, False,
                    "<script>alert(1)</script>"):
            with self.subTest(raw=raw):
                self.assertEqual(trip_time_12h(raw), "")
        html = render_to_string("participants/elite_trips/_trip_data.html", {
            "trip_data": {"title": "<img src=x onerror=alert(1)>",
                          "time": "invalid", "departure_time": None, "return_time": ""}})
        self.assertEqual(html.count('<bdi dir="ltr">غير محدد</bdi>'), 3)
        self.assertIn("&lt;img", html)
        self.assertNotIn("<img src=x", html)

    def test_native_time_input_keeps_standard_24_hour_value(self):
        # Native picker presentation belongs to the browser; POST stays ISO.
        form = EliteTripForm(initial={"return_time": time(19, 15)})
        html = str(form["return_time"])
        self.assertIn('type="time"', html)
        self.assertIn('value="19:15"', html)
        self.assertNotIn("7:15", html)


class TripTimePageTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=1)

    def setUp(self):
        self.client.force_login(self.general)

    def trip_with_screenshot_times(self, *, approved=False):
        trip = self.create_trip()
        self.save_trip(trip, time="12:35", departure_time="12:35", return_time="19:15")
        if approved:
            self.approve_trip(trip)
        return trip

    def assert_clock_html(self, html):
        self.assertEqual(html.count('<bdi dir="ltr">12:35 م</bdi>'), 2)
        self.assertEqual(html.count('<bdi dir="ltr">7:15 م</bdi>'), 1)
        self.assertNotIn("19:15:00", html)
        self.assertIn("2027-02-12", html)

    def test_draft_review_get_formats_all_three_times_without_writes(self):
        trip = self.trip_with_screenshot_times()
        before = self.domain_state()
        response = self.client.get(self.url("elite_trip_review", trip))
        self.assertEqual(response.status_code, 200)
        self.assert_clock_html(response.content.decode())
        self.assert_private(response)
        self.assertEqual(self.domain_state(), before)
        trip.refresh_from_db()
        self.assertEqual(trip.return_time, time(19, 15))

    def test_approved_review_and_invitation_read_frozen_iso_without_writes(self):
        trip = self.trip_with_screenshot_times(approved=True)
        nomination = self.nomination(trip)
        student = self.login(nomination.participant.user)
        before = self.domain_state()
        for client, url in ((self.client, self.url("elite_trip_review", trip)),
                            (student, self.url("trip_invitation", nomination))):
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assert_clock_html(response.content.decode())
            self.assert_private(response)
        self.assertEqual(self.domain_state(), before)
        trip.refresh_from_db()
        self.assertEqual(trip.snapshot["trip"]["return_time"], "19:15:00")

    def test_guardian_review_and_saved_reply_use_same_display(self):
        trip = self.trip_with_screenshot_times(approved=True)
        nomination = self.nomination(trip)
        _, _, review = self.review_reply(nomination)
        self.assert_clock_html(review.content.decode())
        consent, _ = self.final_reply(nomination)
        student = self.login(nomination.participant.user)
        before = self.domain_state()
        for client in (self.client, student):
            response = client.get(self.url("trip_consent_detail", consent))
            self.assertEqual(response.status_code, 200)
            self.assert_clock_html(response.content.decode())
            self.assert_private(response)
        self.assertEqual(self.domain_state(), before)
        trip.refresh_from_db()
        self.assertEqual(trip.snapshot_sha256, consent.trip_sha256)
        self.assertEqual(trip.snapshot["trip"]["return_time"], "19:15:00")

    def test_actual_pdf_html_loads_custom_filter_and_preserves_document(self):
        trip = self.trip_with_screenshot_times(approved=True)
        consent, _ = self.final_reply(self.nomination(trip))
        engine = mock.MagicMock()
        engine.HTML.return_value.write_pdf.return_value = b"%PDF-1.7 synthetic\n%%EOF"
        fonts = ModuleType("weasyprint.text.fonts")
        fonts.FontConfiguration = lambda: None
        before = self.domain_state()
        with mock.patch.dict(sys.modules, {"weasyprint": engine,
                "weasyprint.text": ModuleType("weasyprint.text"),
                "weasyprint.text.fonts": fonts}):
            response = self.client.get(self.url("trip_consent_pdf", consent))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assert_private(response)
        html = engine.HTML.call_args.kwargs["string"]
        self.assert_clock_html(html)
        self.assertIn(str(consent.reference), html)
        self.assertIn(consent.trip_sha256, html)
        self.assertEqual(self.domain_state(), before)
