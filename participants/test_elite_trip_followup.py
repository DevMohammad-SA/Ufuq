"""Synthetic current-environment follow-up regressions; SQLite test settings only.

Import the plain fixture mixin, never another module's TestCase classes: Django
would discover imported test classes a second time. Reads use real HTTP/ORM;
consents are created through the student's actual review/final-submit endpoints.
"""
import re
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models import QuerySet
from django.http import QueryDict
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from accounts.models import Role, User
from . import elite_trip_followup as followup
from . import elite_trips as services
from .elite_trip_views import EliteTripListView, EliteTripResponsesView
from .models import Group, Participant, SupervisorReportPermission
from .test_elite_trip_consents import EliteTripFixtureMixin, trip_models


class EliteTripEnvironmentFollowupTests(EliteTripFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seed(roster_size=3)

    def setUp(self):
        self.client.force_login(self.general)
        # The reusable fixture's default selected_ids assumes 16 students.
        self.trip = self.approved_trip(
            selected_ids=[p.pk for p in self.a + self.b],
            title="رحلة متابعة مصطنعة",
        )
        self.reader = self.login(self.group_supervisor)

    def responses(self, **params):
        return self.reader.get(self.url("elite_trip_responses", self.trip), params)

    def reply_pair(self):
        yes, _ = self.final_reply(self.nomination(self.trip, self.a[0]),
            guardian_name="ولي خاص مصطنع", notes="ملاحظة ولي خاصة مصطنعة")
        no, _ = self.final_reply(self.nomination(self.trip, self.a[1]), decision="no",
            guardian_name="ولي رافض مصطنع", notes="ملاحظة رفض خاصة مصطنعة")
        self.final_reply(self.nomination(self.trip, self.b[0]),
            guardian_name="ولي خارج النطاق مصطنع", notes="سر بيئة أخرى مصطنع")
        return yes, no

    def codes(self, response):
        return {row["student_code"] for row in response.context["rows"]}

    def expected_codes(self, students):
        return {f"P{p.pk}" for p in students}

    def assert_kpis(self, response, *, selected=3, answered=2, yes=1, no=1, pending=1):
        self.assertEqual(response.context["kpis"], {
            "selected": selected, "answered": answered, "yes": yes,
            "no": no, "pending": pending,
        })

    def assert_read_sql(self, captured):
        statements = [item["sql"] for item in captured]
        self.assertFalse(any(re.match(r"\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", sql, re.I)
                             for sql in statements), statements)

    def assert_no_private_projection(self, captured):
        # Authentication itself loads a User normally; inspect feature/domain
        # SELECTs, not Django's session/authentication queries.
        domain = ("participants_elitetrip", "participants_guardiantripconsent",
                  "participants_participant")
        forbidden = (
            "snapshot", "snapshot_sha256", "points_snapshot", "rank_snapshot",
            "reason", "guardian_name", "guardian_relation", "notes", "signature",
            "signature_sha256", "trip_sha256", "content_sha256", "reference",
            "national_id", "phone", "guardian_phone", "points", "miles",
            "purchase_points", "submitted_by_id", "verification_method",
        )
        for item in captured:
            sql = item["sql"]
            if not sql.lstrip().upper().startswith("SELECT") or not any(t in sql for t in domain):
                continue
            projection = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.I)[0]
            for field in forbidden:
                self.assertNotRegex(projection, rf'\."{field}"', f"Private column in SELECT: {sql}")

    def test_active_group_reads_real_list_and_response_routes_without_report_grant(self):
        self.assertFalse(SupervisorReportPermission.objects.filter(supervisor=self.group_supervisor).exists())
        for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
            response = self.reader.get(self.url(name, obj))
            self.assertEqual(response.status_code, 200)
            self.assert_private(response)
            self.assertContains(response, "استمارات الرحلات")
        self.assertEqual(self.codes(self.responses()), self.expected_codes(self.a))

    def test_non_group_roles_are_denied_despite_admin_flags_assignments_and_report_grants(self):
        for user in (self.system, self.limited, self.a[0].user):
            self.group_a.supervisor.add(user)
            SupervisorReportPermission.objects.update_or_create(supervisor=user,
                defaults={"view_reports": True, "prepare_reports": True, "granted_by": self.general})
            User.objects.filter(pk=user.pk).update(is_staff=True, is_superuser=True)
            client = self.login(user)
            before = self.domain_state()
            for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
                with self.subTest(role=user.role, route=name):
                    response = client.get(self.url(name, obj))
                    self.assertEqual(response.status_code, 403)
                    self.assert_private(response)
            self.assertEqual(self.domain_state(), before)

    def test_anonymous_requests_redirect_to_supervisor_login_and_remain_private(self):
        for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
            response = Client().get(self.url(name, obj))
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.startswith(reverse("accounts:login_supervisor")))
            self.assert_private(response)
        self.assertFalse(followup.can_follow_elite_trips(AnonymousUser()))

    def test_inactive_roles_cannot_read_even_with_an_existing_authenticated_session(self):
        for user in (self.group_supervisor, self.general, self.limited, self.system):
            client = self.login(user)
            User.objects.filter(pk=user.pk).update(is_active=False)
            for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
                with self.subTest(role=user.role, route=name):
                    response = client.get(self.url(name, obj))
                    self.assertIn(response.status_code, (302, 403))
                    self.assert_private(response)
            self.assertFalse(followup.can_follow_elite_trips(user))

    def test_can_follow_is_group_only_and_rechecks_database_role_and_activity(self):
        self.assertTrue(followup.can_follow_elite_trips(self.group_supervisor))
        for user in (self.general, self.system, self.limited, self.a[0].user):
            self.assertFalse(followup.can_follow_elite_trips(user))
        User.objects.filter(pk=self.group_supervisor.pk).update(role=Role.LIMITED_SUPERVISOR)
        self.assertFalse(followup.can_follow_elite_trips(self.group_supervisor))
        with self.assertRaises(PermissionDenied):
            followup.scoped_nominations(self.group_supervisor)
        User.objects.filter(pk=self.group_supervisor.pk).update(role=Role.GROUP_SUPERVISOR, is_active=False)
        self.assertFalse(followup.can_follow_elite_trips(self.group_supervisor))

    def test_stale_general_and_group_objects_cannot_enter_followup_or_manager_views(self):
        # Normal HTTP reloads a session's User; RequestFactory additionally proves
        # that a caller retaining an old in-memory role is rejected, not upgraded.
        for user, new_role in ((self.general, Role.GROUP_SUPERVISOR),
                               (self.group_supervisor, Role.LIMITED_SUPERVISOR)):
            self.group_a.supervisor.add(user)
            User.objects.filter(pk=user.pk).update(role=new_role)
            for view, path, kwargs in (
                (EliteTripListView, self.url("elite_trip_list"), {}),
                (EliteTripResponsesView, self.url("elite_trip_responses", self.trip), {"pk": self.trip.pk}),
            ):
                request = RequestFactory().get(path)
                request.user = user
                response = view.as_view()(request, **kwargs)
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)

    def test_existing_http_session_obeys_role_revocation_on_next_request(self):
        User.objects.filter(pk=self.group_supervisor.pk).update(role=Role.LIMITED_SUPERVISOR)
        response = self.responses()
        self.assertEqual(response.status_code, 403)
        self.assert_private(response)
        self.assertEqual(self.reader.get(self.url("elite_trip_list")).status_code, 403)

    def test_revocation_between_dispatch_and_get_never_falls_back_to_manager_data(self):
        self.reply_pair()
        for view, path in (
            (EliteTripListView, self.url("elite_trip_list")),
            (EliteTripResponsesView, self.url("elite_trip_responses", self.trip)),
        ):
            for change in ({"is_active": False}, {"role": Role.LIMITED_SUPERVISOR},
                           {"role": Role.PARTICIPANT}, {"role": Role.GENERAL_SUPERVISOR}):
                with self.subTest(view=view.__name__, change=change):
                    User.objects.filter(pk=self.group_supervisor.pk).update(
                        role=Role.GROUP_SUPERVISOR, is_active=True)
                    original_get = view.get

                    def revoke_then_get(instance, request, *args, **kwargs):
                        # A real DB revocation after dispatch's fresh guard,
                        # immediately before the actual GET implementation.
                        User.objects.filter(pk=request.user.pk).update(**change)
                        return original_get(instance, request, *args, **kwargs)

                    with mock.patch.object(view, "get", revoke_then_get):
                        with CaptureQueriesContext(connection) as captured:
                            response = self.reader.get(path)
                    self.assertEqual(response.status_code, 403)
                    self.assert_private(response)
                    self.assert_no_private_projection(captured)

    def test_explicit_report_denial_does_not_remove_followup_or_expand_its_scope(self):
        SupervisorReportPermission.objects.create(supervisor=self.group_supervisor,
            view_reports=False, prepare_reports=False, granted_by=self.general)
        response = self.responses()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.codes(response), self.expected_codes(self.a))
        self.assertEqual(self.reader.get(self.url("elite_trip_list")).status_code, 200)
        self.assertEqual(self.reader.get(reverse("participants:student_report")).status_code, 403)

    def test_group_with_no_assignment_has_empty_list_and_no_direct_trip_access(self):
        self.group_a.supervisor.remove(self.group_supervisor)
        response = self.reader.get(self.url("elite_trip_list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["trips"], [])
        self.assertEqual(self.responses().status_code, 404)

    def test_all_current_many_to_many_assignments_and_shared_supervisors_are_supported(self):
        other = self.make_user("shared-environment", Role.GROUP_SUPERVISOR)
        self.group_a.supervisor.add(other)
        self.group_b.supervisor.add(self.group_supervisor)
        self.reply_pair()
        response = self.responses()
        self.assertEqual(self.codes(response), self.expected_codes(self.a + self.b))
        self.assert_kpis(response, selected=6, answered=3, yes=2, no=1, pending=3)
        self.assertEqual({g["id"] for g in response.context["groups"]}, {self.group_a.pk, self.group_b.pk})
        row = self.reader.get(self.url("elite_trip_list")).context["trips"][0]
        self.assertEqual((row["selected_count"], row["response_count"]), (6, 3))
        self.assertEqual(self.codes(self.login(other).get(self.url("elite_trip_responses", self.trip))),
                         self.expected_codes(self.a))

    def test_assignment_revocation_immediately_removes_rows_counts_and_direct_access(self):
        self.group_b.supervisor.add(self.group_supervisor)
        self.group_a.supervisor.remove(self.group_supervisor)
        response = self.responses()
        self.assertEqual(self.codes(response), self.expected_codes(self.b))
        self.assertEqual(response.context["groups"], [{"id": self.group_b.pk, "name": self.group_b.name}])
        self.group_b.supervisor.remove(self.group_supervisor)
        self.assertEqual(self.reader.get(self.url("elite_trip_list")).context["trips"], [])
        self.assertEqual(self.responses().status_code, 404)

    def test_scoped_query_is_lazy_and_assignment_revocation_is_applied_at_evaluation(self):
        with CaptureQueriesContext(connection) as captured:
            query = followup.scoped_nominations(self.group_supervisor).filter(trip=self.trip)
        self.assertIsInstance(query, QuerySet)
        self.assertFalse(any("participants_elitetripnomination" in q["sql"] for q in captured))
        self.group_a.supervisor.remove(self.group_supervisor)
        self.assertEqual(list(query.values_list("student_name", flat=True)), [])

    def test_lazy_query_rechecks_role_after_construction_before_final_select(self):
        query = followup.scoped_nominations(self.group_supervisor).filter(trip=self.trip)
        User.objects.filter(pk=self.group_supervisor.pk).update(role=Role.LIMITED_SUPERVISOR)
        self.assertEqual(list(query.values_list("student_name", flat=True)), [])

    def test_lazy_query_rechecks_activity_after_construction_before_final_select(self):
        query = followup.scoped_nominations(self.group_supervisor).filter(trip=self.trip)
        User.objects.filter(pk=self.group_supervisor.pk).update(is_active=False)
        self.assertEqual(list(query.values_list("student_name", flat=True)), [])

    def test_lazy_query_rechecks_participant_environment_before_name_select(self):
        query = followup.scoped_nominations(self.group_supervisor).filter(trip=self.trip)
        Participant.objects.filter(pk__in=[p.pk for p in self.a]).update(group=self.group_b)
        self.assertEqual(list(query.values_list("student_name", flat=True)), [])

    def test_prefetched_old_group_assignments_cannot_restore_revoked_access(self):
        actor = User.objects.prefetch_related("group_set").get(pk=self.group_supervisor.pk)
        self.assertEqual(list(actor.group_set.all()), [self.group_a])
        self.group_a.supervisor.remove(actor)
        self.assertEqual(followup.followup_trip_list(actor), [])
        self.assertEqual(list(followup.scoped_nominations(actor).values_list("student_name", flat=True)), [])

    def test_transfer_changes_readership_and_current_group_but_preserves_snapshot_name(self):
        next_supervisor = self.make_user("receiving", Role.GROUP_SUPERVISOR)
        self.group_b.supervisor.add(next_supervisor)
        next_reader = self.login(next_supervisor)
        nomination = self.nomination(self.trip, self.a[0])
        consent, _ = self.final_reply(nomination)
        consent_before = (consent.decision, bytes(consent.signature), consent.content_sha256)
        before = (self.trip.snapshot, self.trip.snapshot_sha256, nomination.student_name,
                  nomination.group_name, nomination.group_snapshot_id)
        Participant.objects.filter(pk=self.a[0].pk).update(group=self.group_b, points=789)
        User.objects.filter(pk=self.a[0].user_id).update(full_name="اسم حالي لا يبدل اللقطة")
        Group.objects.filter(pk=self.group_b.pk).update(name="بيئة حالية بعد النقل")
        old = self.responses()
        self.assertEqual(self.codes(old), self.expected_codes(self.a[1:]))
        new = next_reader.get(self.url("elite_trip_responses", self.trip))
        self.assertEqual(self.codes(new), self.expected_codes([self.a[0]] + self.b))
        row = next(r for r in new.context["rows"] if r["student_code"] == f"P{self.a[0].pk}")
        self.assertEqual(row["student_name"], before[2])
        self.assertEqual((row["group_id"], row["group_name"]), (self.group_b.pk, "بيئة حالية بعد النقل"))
        self.assertEqual(row["decision"], "yes")
        self.assertNotContains(new, "اسم حالي لا يبدل اللقطة")
        self.trip.refresh_from_db(); nomination.refresh_from_db()
        self.assertEqual((self.trip.snapshot, self.trip.snapshot_sha256, nomination.student_name,
                          nomination.group_name, nomination.group_snapshot_id), before)
        consent.refresh_from_db()
        self.assertEqual((consent.decision, bytes(consent.signature), consent.content_sha256), consent_before)

    def test_student_without_current_environment_is_not_listed_or_counted(self):
        Participant.objects.filter(pk=self.a[0].pk).update(group=None)
        response = self.responses()
        self.assertEqual(self.codes(response), self.expected_codes(self.a[1:]))
        self.assertEqual(response.context["kpis"]["selected"], 2)
        self.assertNotContains(response, self.ungrouped.user.full_name)
        Participant.objects.filter(pk__in=[p.pk for p in self.a[1:]]).update(group=None)
        self.assertEqual(self.responses().status_code, 404)
        self.assertEqual(self.reader.get(self.url("elite_trip_list")).context["trips"], [])

    def test_only_selected_frozen_members_count_not_excluded_or_out_of_scope_staging(self):
        trip = self.approved_trip(scope_group=str(self.group_a.pk),
            selected_ids=[self.a[0].pk, self.a[1].pk, self.b[0].pk], title="رحلة نطاق مصطنعة")
        self.group_b.supervisor.add(self.group_supervisor)
        response = self.reader.get(self.url("elite_trip_responses", trip))
        self.assertEqual(self.codes(response), self.expected_codes(self.a[:2]))
        self.assert_kpis(response, selected=2, answered=0, yes=0, no=0, pending=2)
        self.assertEqual(response.context["groups"], [{"id": self.group_a.pk, "name": self.group_a.name}])

    def test_list_is_primitive_minimal_dicts_with_scoped_yes_no_and_pending_counts(self):
        self.reply_pair()
        response = self.reader.get(self.url("elite_trip_list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["trips"]), 1)
        row = response.context["trips"][0]
        self.assertIsInstance(row, dict)
        self.assertEqual(set(row), {"pk", "title", "date", "status", "status_label", "selected_count",
                                    "response_count", "yes_count", "no_count", "pending_count"})
        self.assertEqual((row["pk"], row["title"], row["status"]),
                         (self.trip.pk, self.trip.title, "approved"))
        self.assertEqual((row["selected_count"], row["response_count"], row["yes_count"],
                          row["no_count"], row["pending_count"]), (3, 2, 1, 1, 1))

    def test_response_contract_has_only_safe_trip_rows_groups_and_kpis(self):
        self.reply_pair()
        response = self.responses()
        self.assertIsInstance(response.context["trip"], dict)
        self.assertEqual(set(response.context["trip"]), {"pk", "title", "date", "status", "status_label"})
        self.assertEqual(len(response.context["rows"]), 3)
        for row in response.context["rows"]:
            self.assertEqual(set(row), {"student_name", "student_code", "group_id", "group_name",
                                        "decision", "decision_label"})
            self.assertIn(row["decision"], {"yes", "no", "pending"})
            self.assertTrue(row["decision_label"])
        self.assertEqual(response.context["groups"], [{"id": self.group_a.pk, "name": self.group_a.name}])
        self.assertEqual(response.context["filters"], {"q": "", "group": "", "status": ""})
        self.assertEqual(response.context["filtered_count"], 3)
        self.assertEqual(response.context["error"], "")
        self.assert_kpis(response)

    def test_approved_and_closed_are_visible_draft_and_cancelled_are_hidden(self):
        Trip, _, _, _ = trip_models()
        for status, visible in (("approved", True), ("closed", True), ("draft", False), ("cancelled", False)):
            Trip.objects.filter(pk=self.trip.pk).update(status=status)
            listing = self.reader.get(self.url("elite_trip_list"))
            result = self.responses()
            with self.subTest(status=status):
                self.assertEqual(result.status_code, 200 if visible else 404)
                self.assertEqual([row["pk"] for row in listing.context["trips"]],
                                 [self.trip.pk] if visible else [])
                self.assert_private(result)
                self.assert_private(listing)
                if not visible:
                    self.assertNotContains(listing, self.trip.title)

    def test_missing_or_other_environment_only_trip_ids_are_404_without_names(self):
        outside = self.approved_trip(scope_group=str(self.group_b.pk),
            selected_ids=[p.pk for p in self.b], title="عنوان رحلة خارج النطاق مصطنع")
        for pk in (outside.pk, 9999999, 9223372036854775808):
            response = self.reader.get(reverse("participants:elite_trip_responses", kwargs={"pk": pk}))
            self.assertEqual(response.status_code, 404)
            self.assert_private(response)
            self.assertNotContains(response, outside.title, status_code=404)
            for student in self.b:
                self.assertNotContains(response, student.user.full_name, status_code=404)
        self.assertNotContains(self.reader.get(self.url("elite_trip_list")), outside.title)

    def test_each_decision_filter_and_answered_alias_preserve_unfiltered_kpis(self):
        self.reply_pair()
        cases = {"answered": self.a[:2], "yes": self.a[:1], "no": self.a[1:2], "pending": self.a[2:]}
        for status, expected in cases.items():
            with self.subTest(status=status):
                response = self.responses(status=status)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.codes(response), self.expected_codes(expected))
                self.assertEqual(response.context["filtered_count"], len(expected))
                self.assertEqual(response.context["error"], "")
                self.assert_kpis(response)

    def test_group_filter_is_current_permitted_environment_and_counts_stay_global_to_scope(self):
        self.group_b.supervisor.add(self.group_supervisor)
        self.reply_pair()
        response = self.responses(group=str(self.group_b.pk), status="answered")
        self.assertEqual(self.codes(response), self.expected_codes(self.b[:1]))
        self.assert_kpis(response, selected=6, answered=3, yes=2, no=1, pending=3)
        self.assertEqual({g["id"] for g in response.context["groups"]}, {self.group_a.pk, self.group_b.pk})

    def test_search_matches_snapshot_name_or_public_p_code_only(self):
        self.reply_pair()
        User.objects.filter(pk=self.a[0].user_id).update(national_id="9000000001")
        Participant.objects.filter(pk=self.a[0].pk).update(phone="0500000001", guardian_phone="0500000002")
        for query, expected in ((self.a[0].user.full_name, self.a[:1]),
                                (f"p{self.a[1].pk}", self.a[1:2]),
                                (self.b[0].user.full_name, []),
                                ("ولي خاص مصطنع", []), ("ملاحظة ولي خاصة مصطنعة", []),
                                ("9000000001", []), ("0500000001", []), ("0500000002", [])):
            with self.subTest(query=query):
                response = self.responses(q=query)
                self.assertEqual(self.codes(response), self.expected_codes(expected))
                self.assertEqual(response.context["error"], "")
                self.assert_kpis(response)

    def test_forged_or_repeated_filters_fail_closed_without_scope_expansion(self):
        self.reply_pair()
        cases = (
            {"group": str(self.group_b.pk)}, {"group": "9999999"}, {"group": "0"},
            {"group": "-1"}, {"group": "1 OR 1=1"}, {"group": "all"},
            {"status": "approved"}, {"status": "maybe"},
            {"group": [str(self.group_a.pk), str(self.group_a.pk)]},
            {"group": [str(self.group_a.pk), str(self.group_b.pk)]},
            {"status": ["yes", "pending"]}, {"status": ["yes", "yes"]},
            {"q": ["", ""]}, {"q": [self.a[0].user.full_name, self.b[0].user.full_name]},
        )
        for params in cases:
            with self.subTest(params=params):
                response = self.responses(**params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["rows"], [])
                self.assertEqual(response.context["filtered_count"], 0)
                self.assertTrue(response.context["error"])
                self.assert_kpis(response)
                self.assertEqual(response.context["groups"], [{"id": self.group_a.pk, "name": self.group_a.name}])
                # Echoing the user's own q in its escaped search input is not
                # a roster disclosure; no result row may contain any name.
                body = re.search(r"<tbody>(.*?)</tbody>", response.content.decode(), re.S).group(1)
                for student in self.a + self.b:
                    self.assertNotIn(student.user.full_name, body)
                self.assert_private(response)

    def test_unknown_extra_filter_ids_cannot_change_the_authorized_scope(self):
        response = self.responses(participant=str(self.b[0].pk), nomination=str(self.nomination(self.trip, self.b[0]).pk),
                                  scope_group=str(self.group_b.pk), user=str(self.general.pk), role="general_supervisor")
        # Unknown keys may be ignored or rejected, but may never expand scope.
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.codes(response).issubset(self.expected_codes(self.a)))
        for student in self.b:
            self.assertNotContains(response, student.user.full_name)

    def test_public_response_never_contains_guardian_notes_signature_or_document_links(self):
        yes, no = self.reply_pair()
        response = self.responses()
        for value in (yes.guardian_name, no.guardian_name, yes.notes, no.notes,
                      str(yes.reference), str(no.reference), "data:image/png;base64,",
                      self.url("trip_consent_detail", yes), self.url("trip_consent_pdf", yes),
                      self.url("elite_trip_edit", self.trip), self.url("elite_trip_review", self.trip)):
            self.assertNotContains(response, value)
        for student in self.b:
            self.assertNotContains(response, student.user.full_name)
        for private_key in ("consent", "nomination", "trip_data", "version", "can_close", "can_cancel"):
            self.assertNotIn(private_key, response.context)

    def test_helper_and_http_selects_do_not_load_snapshots_private_fields_or_rewards(self):
        self.reply_pair()
        with CaptureQueriesContext(connection) as captured:
            listing = followup.followup_trip_list(self.group_supervisor)
            context = followup.followup_response_context(self.group_supervisor, self.trip.pk, QueryDict())
        self.assertTrue(listing)
        self.assertEqual(len(context["rows"]), 3)
        self.assert_no_private_projection(captured)
        self.assert_read_sql(captured)
        with CaptureQueriesContext(connection) as captured:
            response = self.responses()
            listing = self.reader.get(self.url("elite_trip_list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(listing.status_code, 200)
        self.assert_no_private_projection(captured)
        self.assert_read_sql(captured)

    def test_denied_document_and_pdf_access_never_selects_private_bytes(self):
        yes, _ = self.reply_pair()
        for name in ("trip_consent_detail", "trip_consent_pdf"):
            with self.subTest(route=name):
                with CaptureQueriesContext(connection) as captured:
                    response = self.reader.get(self.url(name, yes))
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)
                self.assertFalse(any("participants_guardiantripconsent" in q["sql"] for q in captured))
                self.assert_no_private_projection(captured)
        self.assertFalse(services.scoped_consents(self.group_supervisor).exists())

    def test_edit_review_student_invitation_and_student_routes_remain_role_isolated(self):
        nomination = self.nomination(self.trip)
        routes = (("elite_trip_edit", self.trip), ("elite_trip_review", self.trip),
                  ("trip_invitation", nomination), ("student_trips", None), ("trip_notifications", None))
        before = self.domain_state()
        for name, obj in routes:
            response = self.reader.get(self.url(name, obj))
            self.assertEqual(response.status_code, 403)
            self.assert_private(response)
        self.assertEqual(self.domain_state(), before)

    def test_every_post_is_403_before_action_parsing_or_trip_lookup(self):
        paths = (self.url("elite_trip_list"), self.url("elite_trip_responses", self.trip),
                 reverse("participants:elite_trip_responses", kwargs={"pk": 9999999}),
                 self.url("elite_trip_edit", self.trip), self.url("elite_trip_review", self.trip))
        payloads = ({}, {"action": "unknown"}, {"action": ["close", "cancel"]},
                    {"action": "create"}, {"action": "close", "confirm": "yes", "version": self.trip.version},
                    {"action": "cancel", "confirm": "yes", "version": self.trip.version},
                    {"action": "approve", "confirm": "yes", "version": self.trip.version},
                    {"action": "save", "selected_ids": [self.b[0].pk]})
        before = self.domain_state()
        for path in paths:
            for payload in payloads:
                with self.subTest(path=path, payload=payload):
                    with CaptureQueriesContext(connection) as captured:
                        response = self.reader.post(path, payload)
                    self.assertEqual(response.status_code, 403)
                    self.assert_private(response)
                    self.assertFalse(any("participants_elitetrip" in q["sql"] for q in captured),
                                     "Denied POST must precede any trip/object lookup")
                    self.assert_read_sql(captured)
        self.assertEqual(self.domain_state(), before)

    def test_authenticated_post_with_valid_csrf_is_still_denied_by_followup_role(self):
        client = self.login(self.group_supervisor, csrf=True)
        page = client.get(self.url("elite_trip_list"))
        self.assertEqual(page.status_code, 200)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        before = self.domain_state()
        for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
            response = client.post(self.url(name, obj), {
                "csrfmiddlewaretoken": token, "action": "close", "confirm": "yes",
                "version": self.trip.version,
            })
            self.assertEqual(response.status_code, 403)
            self.assert_private(response)
        self.assertEqual(self.domain_state(), before)

    def test_put_patch_delete_are_also_forbidden_for_readonly_group(self):
        before = self.domain_state()
        for method in (self.reader.put, self.reader.patch, self.reader.delete):
            for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
                response = method(self.url(name, obj), {"action": "cancel"})
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)
        self.assertEqual(self.domain_state(), before)

    def test_head_and_options_are_readonly_and_options_never_advertises_post(self):
        before = self.domain_state()
        for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
            path = self.url(name, obj)
            for method in (self.reader.head, self.reader.options):
                with CaptureQueriesContext(connection) as captured:
                    response = method(path)
                self.assertEqual(response.status_code, 200)
                self.assert_private(response)
                self.assert_read_sql(captured)
                if method == self.reader.head:
                    self.assertEqual(response.content, b"")
                else:
                    allowed = {value.strip() for value in response["Allow"].split(",")}
                    self.assertEqual(allowed, {"GET", "HEAD", "OPTIONS"})
        self.assertEqual(self.domain_state(), before)

    def test_get_with_forged_actions_cannot_mutate_any_domain_state(self):
        self.reply_pair()
        before = self.domain_state()
        with CaptureQueriesContext(connection) as captured:
            for action in ("create", "save", "approve", "close", "cancel", "submit", "read"):
                params = {"action": action, "confirm": "yes", "version": self.trip.version,
                          "selected_ids": [self.b[0].pk]}
                for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
                    response = self.reader.get(self.url(name, obj), params)
                    self.assertEqual(response.status_code, 200)
                    self.assert_private(response)
        self.assert_read_sql(captured)
        self.assertEqual(self.domain_state(), before)

    def test_group_cannot_call_manager_or_consent_write_services_directly(self):
        nomination = self.nomination(self.trip)
        calls = (
            lambda: services.create_trip(self.group_supervisor),
            lambda: services.save_trip_draft(self.group_supervisor, self.trip.pk, QueryDict()),
            lambda: services.approve_trip(self.group_supervisor, self.trip.pk, self.trip.version, "yes"),
            lambda: services.change_trip_status(self.group_supervisor, self.trip.pk, "closed", self.trip.version, "yes"),
            lambda: services.change_trip_status(self.group_supervisor, self.trip.pk, "cancelled", self.trip.version, "yes"),
            lambda: services.submit_consent(self.group_supervisor, nomination.pk, QueryDict()),
        )
        before = self.domain_state()
        for call in calls:
            with self.assertRaises(PermissionDenied):
                call()
        self.assertEqual(self.domain_state(), before)

    def test_general_management_path_and_student_own_consent_are_unchanged(self):
        yes, _ = self.reply_pair()
        general_list = self.client.get(self.url("elite_trip_list"))
        self.assertEqual(general_list.status_code, 200)
        self.assertTemplateUsed(general_list, "participants/elite_trips/list.html")
        self.assertContains(general_list, "إنشاء مسودة رحلة")
        manager = self.client.get(self.url("elite_trip_responses", self.trip))
        self.assertTemplateUsed(manager, "participants/elite_trips/responses.html")
        self.assertContains(manager, yes.notes)
        self.assertContains(manager, self.b[0].user.full_name)
        owner = self.login(self.a[0].user)
        page = owner.get(self.url("trip_consent_detail", yes))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, yes.guardian_name)
        self.assert_private(page)

    def test_general_can_still_close_after_group_denial_without_privilege_leak(self):
        before = self.domain_state()
        payload = {"action": "close", "confirm": "yes", "version": self.trip.version}
        self.assertEqual(self.reader.post(self.url("elite_trip_responses", self.trip), payload).status_code, 403)
        self.assertEqual(self.domain_state(), before)
        response = self.client.post(self.url("elite_trip_responses", self.trip), payload)
        self.assertEqual(response.status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.status, "closed")
        self.assertEqual(self.responses().status_code, 200)

    def test_followup_navigation_is_secondary_students_section_and_works_when_reports_denied(self):
        from .views import build_navbar
        SupervisorReportPermission.objects.create(supervisor=self.group_supervisor,
            view_reports=False, prepare_reports=False, granted_by=self.general)
        navbar = build_navbar(self.group_supervisor, "elite_trip_list")
        matches = [item for item in navbar if item["key"] == "elite_trip_list"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["label"], "استمارات الرحلات")
        self.assertEqual(matches[0]["group"], "students")
        self.assertFalse(matches[0]["mobile_primary"])
        self.assertEqual(matches[0]["url"], self.url("elite_trip_list"))
        for name, obj in (("elite_trip_list", None), ("elite_trip_responses", self.trip)):
            response = self.reader.get(self.url(name, obj))
            self.assertContains(response, 'href="' + self.url("elite_trip_list") + '"')
            active = [item for item in response.context["navbar_items"] if item["key"] == "elite_trip_list"]
            self.assertEqual(len(active), 1)
            self.assertTrue(active[0]["active"])

    def test_navigation_does_not_grant_trip_links_to_other_roles_or_a_stale_group(self):
        from .views import build_navbar
        for user in (self.system, self.limited, self.a[0].user):
            self.assertFalse(any(item["key"] == "elite_trip_list" for item in build_navbar(user, "")))
        manager = [item for item in build_navbar(self.general, "") if item["key"] == "elite_trip_list"]
        self.assertEqual(len(manager), 1)
        self.assertEqual(manager[0]["label"], "ترشيح رحلة النخبة")
        User.objects.filter(pk=self.group_supervisor.pk).update(role=Role.LIMITED_SUPERVISOR)
        self.assertFalse(any(item["key"] == "elite_trip_list"
                             for item in build_navbar(self.group_supervisor, "")))

    def test_followup_templates_use_existing_rtl_responsive_shell_without_write_forms(self):
        for name, obj, template in (
            ("elite_trip_list", None, "followup_list.html"),
            ("elite_trip_responses", self.trip, "followup_responses.html"),
        ):
            response = self.reader.get(self.url(name, obj))
            self.assertTemplateUsed(response, "participants/elite_trips/" + template)
            self.assertTemplateUsed(response, "participants/app_base.html")
            self.assertContains(response, 'dir="rtl"')
            self.assertContains(response, 'class="elite-trips"')
            self.assertContains(response, "css/elite-trips.css")
            html = response.content.decode()
            # The shell's legitimate logout POST is unrelated to trip management.
            for tag in re.findall(r"<form\b[^>]*>", html, re.I):
                if re.search(r'method=["\']post["\']', tag, re.I):
                    self.assertIn(reverse("accounts:logout"), tag)
            for field in ("action", "guardian_name", "signature", "confirm", "version", "selected_ids"):
                self.assertNotRegex(html, rf'<(?:input|textarea|select)\b[^>]*name=["\']{field}["\']')
            for text in ("إنشاء مسودة رحلة", "تأكيد إغلاق الرحلة", "تأكيد إلغاء الرحلة", "تنزيل PDF", "معاينة الاستمارة"):
                self.assertNotContains(response, text)
        response = self.responses()
        self.assertContains(response, "et-table")
        self.assertContains(response, "data-label=")
        css = (Path(settings.BASE_DIR) / "static/css/elite-trips.css").read_text()
        self.assertRegex(css, r"@media\s*\(max-width:\s*720px\)")
        self.assertIn(".et-table", css)
        self.assertIn("grid-template-columns", css)

    def test_snapshot_names_current_group_trip_title_and_search_are_html_escaped(self):
        Trip, Nomination, _, _ = trip_models()
        payloads = {
            "student": '<script>window.syntheticStudent=1</script>',
            "group": '<img src=x onerror="syntheticGroup()">',
            "trip": '<svg onload="syntheticTrip()">',
            "q": '\"><script>syntheticQuery()</script>',
        }
        Nomination.objects.filter(pk=self.nomination(self.trip).pk).update(student_name=payloads["student"])
        Group.objects.filter(pk=self.group_a.pk).update(name=payloads["group"])
        Trip.objects.filter(pk=self.trip.pk).update(title=payloads["trip"])
        response = self.responses()
        for key in ("student", "group", "trip"):
            self.assertContains(response, escape(payloads[key]))
            self.assertNotContains(response, payloads[key])
        listing = self.reader.get(self.url("elite_trip_list"))
        self.assertContains(listing, escape(payloads["trip"]))
        self.assertNotContains(listing, payloads["trip"])
        search = self.responses(q=payloads["q"])
        self.assertContains(search, escape(payloads["q"]))
        self.assertNotContains(search, payloads["q"])

    def test_invalid_filter_and_missing_object_responses_are_private_and_readonly(self):
        before = self.domain_state()
        for path in (
            self.url("elite_trip_responses", self.trip) + "?group=9999999",
            reverse("participants:elite_trip_responses", kwargs={"pk": 9999999}),
            "/participants/elite-trips/9999999/no-such-path/",
        ):
            with CaptureQueriesContext(connection) as captured:
                response = self.reader.get(path)
            self.assertIn(response.status_code, (200, 404))
            self.assert_private(response)
            self.assert_read_sql(captured)
            self.assert_no_private_projection(captured)
        self.assertEqual(self.domain_state(), before)
