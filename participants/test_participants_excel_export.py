"""Real, in-memory XLSX regressions on synthetic data; no browser or PDF engine.

No TestCase subclasses are imported from other test modules (discovery must not
run another module's tests twice). Run with config.test_settings.
"""

import datetime
from contextlib import nullcontext
from io import BytesIO
from unittest import mock
from xml.etree import ElementTree
from zipfile import ZipFile, is_zipfile

from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from openpyxl import load_workbook

from accounts.models import Role, User
from .capabilities import can_prepare_reports
from .models import CircleAttendance, Group, MeetingAttendance, Participant, SupervisorReportPermission
from .views import ParticipantsDataExcelExportView


COLUMNS = [
    "#", "الاسم", "الهوية", "البيئة", "المرحلة", "الأميال", "النقاط",
    "النقاط الشرائية", "أيام حضور الحلقة", "مرات حضور اللقاء",
    "جوال المشارك", "جوال الولي", "حالة الحساب",
]
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ParticipantsExcelExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.general = cls.actor("general", Role.GENERAL_SUPERVISOR)
        cls.system = cls.actor("system", Role.SUPERADMIN)
        cls.supervisor = cls.actor("group", Role.GROUP_SUPERVISOR)
        cls.limited = cls.actor("limited", Role.LIMITED_SUPERVISOR)
        cls.disabled = cls.actor("disabled", Role.GENERAL_SUPERVISOR, is_active=False)
        cls.group_a = Group.objects.create(name="بيئة أ")
        cls.group_b = Group.objects.create(name="بيئة ب")
        cls.outside = Group.objects.create(name="بيئة خارج النطاق")
        cls.group_a.supervisor.add(cls.supervisor)
        cls.group_b.supervisor.add(cls.supervisor)
        # Neither insertion order nor any balance has the same ranking.
        cls.c = cls.student("0000000003", "خالد", cls.outside, "grade_6", 100, 30, 20)
        cls.a = cls.student("0000000001", "أحمد", cls.group_a, "grade_5", 200, 10, 30)
        cls.b = cls.student("0000000002", "بدر", cls.group_b, "grade_7", 300, 20, 10)
        cls.archived = cls.student("0000000004", "طالب مؤرشف", cls.group_a, "grade_7", 900, 90, 80, active=False)
        cls.attendance(cls.a, 2, 3)
        cls.attendance(cls.b, 3, 1)
        cls.attendance(cls.c, 1, 2)

    @staticmethod
    def actor(name, role, **extra):
        return User.objects.create_user(username="xlsx-" + name, role=role, password="synthetic-only", **extra)

    @staticmethod
    def student(identity, name, group, stage, miles, points, purchase, *, active=True):
        user = User.objects.create_user(national_id=identity, full_name=name, role=Role.PARTICIPANT, is_active=active)
        return Participant.objects.create(
            user=user, group=group, academic_stage=stage, miles=miles, points=points,
            purchase_points=purchase, phone="0500012345", guardian_phone="00966501234",
        )

    @staticmethod
    def attendance(student, circles, meetings):
        start = datetime.date(2026, 1, 1)
        CircleAttendance.objects.bulk_create([
            CircleAttendance(participant=student, date=start + datetime.timedelta(days=i), attended=i < circles)
            for i in range(circles + 1)
        ])
        MeetingAttendance.objects.bulk_create([
            MeetingAttendance(participant=student, week_start_date=start + datetime.timedelta(weeks=i), attended=i < meetings)
            for i in range(meetings + 1)
        ])

    def setUp(self):
        self.url = reverse("participants:participants_data_excel")
        self.factory = RequestFactory()
        self.client.force_login(self.general)

    def policy(self, actor, view=True, prepare=True):
        return SupervisorReportPermission.objects.update_or_create(
            supervisor=actor, defaults={"view_reports": view, "prepare_reports": prepare},
        )[0]

    def response(self, actor, *, method="get", **params):
        request = getattr(self.factory, method)(self.url, params)
        request.user = actor
        return ParticipantsDataExcelExportView.as_view()(request)

    def assert_private(self, response):
        self.assertIn("private", response.get("Cache-Control", ""))
        self.assertIn("no-store", response.get("Cache-Control", ""))

    def workbook(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], MIME)
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="participants_report.xlsx"')
        self.assert_private(response)
        self.assertTrue(is_zipfile(BytesIO(response.content)))
        with ZipFile(BytesIO(response.content)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("[Content_Types].xml", archive.namelist())
            self.assertIn("xl/workbook.xml", archive.namelist())
        workbook = load_workbook(BytesIO(response.content), data_only=False)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.sheetnames, ["الإعدادات والملخص", "بيانات المشاركين"])
        return workbook

    def sheet_rows(self, workbook):
        sheet = workbook["بيانات المشاركين"]
        header = next(row for row in range(1, sheet.max_row + 1)
                      if [sheet.cell(row, col).value for col in range(2, 15)] == COLUMNS)
        rows = []
        row = header + 1
        while sheet.cell(row, 2).data_type == "n" and isinstance(sheet.cell(row, 2).value, int):
            rows.append([sheet.cell(row, col) for col in range(2, 15)])
            row += 1
        return sheet, header, rows

    def values(self, actor=None, **params):
        workbook = self.workbook(self.response(actor or self.general, **params))
        _, _, rows = self.sheet_rows(workbook)
        values = [[cell.value for cell in row] for row in rows]
        self.assertEqual([row[0] for row in values], list(range(1, len(rows) + 1)))
        return values

    def assert_names(self, names, actor=None, **params):
        self.assertEqual([row[1] for row in self.values(actor, **params)], names)

    def assert_no_participant_queries(self, queries):
        for query in queries:
            sql = query["sql"].lower()
            for table in ("participants_participant", "participants_group", "participants_circleattendance", "participants_meetingattendance"):
                self.assertNotIn('from "' + table + '"', sql)

    def test_route_and_class_contract(self):
        self.assertEqual(self.url, "/participants/data/export-excel/")
        self.assertIs(resolve(self.url).func.view_class, ParticipantsDataExcelExportView)

    def test_real_workbook_exact_columns_types_counts_styles_and_riyadh_issue_time(self):
        issued = datetime.datetime(2026, 12, 8, 6, 30, tzinfo=datetime.timezone.utc)
        with mock.patch("participants.views.timezone.now", return_value=issued):
            response = self.client.get(self.url, {"sort_by": "full_name", "sort_dir": "asc"})
        workbook = self.workbook(response)
        sheet, header, rows = self.sheet_rows(workbook)
        self.assertEqual(len(rows), 3)
        self.assertEqual([cell.value for cell in rows[0]], [
            1, "أحمد", "0000000001", "بيئة أ", "خامس ابتدائي", 200, 10, 30,
            2, 3, "0500012345", "00966501234", "النشط",
        ])
        for row in rows:
            for index in (0, 5, 6, 7, 8, 9):
                self.assertEqual(row[index].data_type, "n")
                self.assertIsInstance(row[index].value, int)
                self.assertEqual(row[index].number_format, "#,##0")
            for index in (1, 2, 3, 4, 10, 11, 12):
                self.assertEqual(row[index].data_type, "s")
                self.assertEqual(row[index].number_format, "@")
        self.assertEqual(sheet.freeze_panes, "B" + str(header + 1))
        self.assertEqual(sheet.auto_filter.ref, f"B{header}:N{header + 3}")
        self.assertEqual(len(sheet.tables), 1)
        self.assertEqual(sheet.print_title_rows, f"${header}:${header}")
        for worksheet in workbook:
            self.assertTrue(worksheet.sheet_view.rightToLeft)
            self.assertFalse(worksheet.sheet_view.showGridLines)
            self.assertTrue(worksheet.freeze_panes)
            content = " ".join(str(cell.value) for row in worksheet for cell in row if cell.value)
            self.assertIn("2026-12-08 09:30:00+03:00", content)
            self.assertIn("Asia/Riyadh", content)
        self.assertEqual(sheet.cell(header, 2).fill.fgColor.rgb, "00F7F3EA")

    def test_all_role_defaults_and_anonymous_are_private(self):
        for actor, expected in ((self.general, 200), (self.system, 200), (self.supervisor, 200),
                                (self.limited, 403), (self.a.user, 403), (self.disabled, 403), (AnonymousUser(), 302)):
            with self.subTest(role=getattr(actor, "role", None)):
                response = self.response(actor)
                self.assertEqual(response.status_code, expected)
                self.assert_private(response)
                if expected != 200:
                    self.assertNotIn("Content-Disposition", response)
        self.assert_names(["بدر", "أحمد"], self.supervisor)
        self.assert_names(["بدر", "أحمد", "خالد"], self.system)

    def test_explicit_limited_grant_includes_all_groups_but_not_archive(self):
        self.policy(self.limited)
        self.assert_names(["بدر", "أحمد", "خالد"], self.limited, status="all")
        self.assert_names(["أحمد", "خالد"], self.limited, group=[self.outside.name, self.group_a.name])

    def test_denied_roles_policies_and_view_only_reject_before_data_or_import(self):
        for actor in (self.general, self.supervisor, self.system, self.limited):
            for view, prepare in ((False, False), (True, False), (False, True)):
                self.policy(actor, view, prepare)
                with self.subTest(role=actor.role, view=view, prepare=prepare), \
                     mock.patch.object(ParticipantsDataExcelExportView, "_get_participants") as builder, \
                     mock.patch("builtins.__import__", wraps=__import__) as importer, \
                     CaptureQueriesContext(connection) as queries:
                    response = self.response(actor)
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)
                builder.assert_not_called()
                self.assertFalse(any(call.args and call.args[0].endswith(("participant_exports", "report_center_exports"))
                                     for call in importer.call_args_list))
                self.assert_no_participant_queries(queries)

    def test_view_only_hides_both_export_buttons_but_keeps_table(self):
        for actor in (self.general, self.system, self.supervisor, self.limited):
            with self.subTest(role=actor.role):
                self.policy(actor, True, False)
                self.client.force_login(actor)
                response = self.client.get(reverse("participants:participants_data"))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'id="roster-table"')
                self.assertNotContains(response, 'id="export-excel-btn"')
                self.assertNotContains(response, 'id="export-pdf-btn"')
                self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_authorized_template_contains_adjacent_native_downloads_and_version(self):
        response = self.client.get(reverse("participants:participants_data"))
        self.assertContains(response, 'id="export-excel-btn" class="export-pdf-btn" download')
        self.assertContains(response, 'id="export-pdf-btn" class="export-pdf-btn" download')
        self.assertContains(response, 'js/participants-data.js?v=20261208-excel1')
        self.assertContains(response, 'flex-wrap:wrap')
        self.assertContains(response, 'min-height:44px')

    def test_cached_grant_is_rejected_after_current_revocation_even_after_initial_guard(self):
        policy = self.policy(self.general)
        stale = User.objects.select_related("report_permissions").get(pk=self.general.pk)
        self.assertTrue(can_prepare_reports(stale))
        request = self.factory.get(self.url)
        request.user = stale
        for view, prepare in ((True, False), (False, False), (False, True)):
            with self.subTest(view=view, prepare=prepare):
                SupervisorReportPermission.objects.filter(pk=policy.pk).update(view_reports=view, prepare_reports=prepare)
                with self.assertRaises(PermissionDenied):
                    ParticipantsDataExcelExportView()._get_participants(request)
                with mock.patch("participants.capabilities.can_prepare_reports", return_value=True), \
                     mock.patch("builtins.__import__", wraps=__import__) as importer, \
                     CaptureQueriesContext(connection) as queries:
                    response = self.response(stale)
                self.assertEqual(response.status_code, 403)
                self.assert_private(response)
                self.assertFalse(any(call.args and call.args[0].endswith(("participant_exports", "report_center_exports"))
                                     for call in importer.call_args_list))
                self.assert_no_participant_queries(queries)

    def test_stale_activity_role_and_deleted_user_never_authorize(self):
        self.policy(self.limited)
        stale = User.objects.select_related("report_permissions").get(pk=self.limited.pk)
        for changes in ({"is_active": False}, {"is_active": True, "role": Role.PARTICIPANT}):
            User.objects.filter(pk=stale.pk).update(**changes)
            for bypass_first_guard in (False, True):
                with self.subTest(changes=changes, bypass=bypass_first_guard), \
                     mock.patch("participants.capabilities.can_prepare_reports", return_value=True) if bypass_first_guard else nullcontext():
                    with CaptureQueriesContext(connection) as queries:
                        response = self.response(stale)
                    self.assertEqual(response.status_code, 403)
                    self.assert_private(response)
                    self.assert_no_participant_queries(queries)
        User.objects.filter(pk=stale.pk).delete()
        self.assertEqual(self.response(stale).status_code, 403)

    def test_forged_memory_role_or_grant_cannot_authorize_student(self):
        student = self.a.user
        student.role = Role.GENERAL_SUPERVISOR
        student.is_superuser = True
        student.canReports = True
        self.assertEqual(self.response(student).status_code, 403)

    def test_all_current_assignments_ignore_submitted_names_and_removed_assignment(self):
        stale = User.objects.prefetch_related("group_set").get(pk=self.supervisor.pk)
        self.assertEqual(len(stale.group_set.all()), 2)
        for names in ([self.outside.name], [self.group_a.name], [self.group_a.name, self.group_a.name]):
            self.assert_names(["بدر", "أحمد"], stale, group=names, status="all")
        self.group_b.supervisor.remove(self.supervisor)
        self.assert_names(["أحمد"], stale, group=[self.group_b.name, self.outside.name])
        self.group_a.supervisor.remove(self.supervisor)
        self.assert_names([], stale, group=[self.outside.name])

    def test_global_name_filter_repeated_values_and_unknown_names(self):
        self.policy(self.limited)
        for actor in (self.general, self.system, self.limited):
            self.assert_names(["خالد", "أحمد"], actor, group=[self.group_a.name, self.outside.name, self.group_a.name], sort_by="points", sort_dir="desc")
            self.assert_names([], actor, group=["بيئة لا توجد"])

    def test_status_matches_pdf_contract_and_only_general_system_can_archive(self):
        for actor in (self.general, self.system):
            self.assert_names(["بدر", "أحمد", "خالد"], actor)
            rows = self.values(actor, status="inactive")
            self.assertEqual([row[1] for row in rows], ["طالب مؤرشف"])
            self.assertEqual(rows[0][-1], "المؤرشف")
            self.assertEqual(len(self.values(actor, status="all")), 4)
            self.assertEqual(len(self.values(actor, status="invalid")), 3)
        self.policy(self.limited)
        for actor, expected in ((self.supervisor, ["بدر", "أحمد"]), (self.limited, ["بدر", "أحمد", "خالد"])):
            for status in ("active", "inactive", "all", "invalid"):
                self.assert_names(expected, actor, status=status)

    def test_nonparticipant_profiles_excluded_even_with_all_status(self):
        User.objects.filter(pk=self.b.user_id).update(role=Role.LIMITED_SUPERVISOR)
        self.assert_names(["أحمد", "خالد"], status="active")
        self.assert_names(["طالب مؤرشف", "أحمد", "خالد"], status="all")

    def test_all_allowlisted_sorts_in_both_directions(self):
        orders = {
            "full_name": (["أحمد", "بدر", "خالد"], ["خالد", "بدر", "أحمد"]),
            "group": (["أحمد", "بدر", "خالد"], ["خالد", "بدر", "أحمد"]),
            "academic_stage": (["بدر", "أحمد", "خالد"], ["خالد", "أحمد", "بدر"]),
            "miles": (["خالد", "أحمد", "بدر"], ["بدر", "أحمد", "خالد"]),
            "points": (["أحمد", "بدر", "خالد"], ["خالد", "بدر", "أحمد"]),
            "purchase_points": (["بدر", "خالد", "أحمد"], ["أحمد", "خالد", "بدر"]),
            "circle_days_attended": (["خالد", "أحمد", "بدر"], ["بدر", "أحمد", "خالد"]),
            "meetings_attended": (["بدر", "خالد", "أحمد"], ["أحمد", "خالد", "بدر"]),
        }
        for key, (ascending, descending) in orders.items():
            for direction, expected in (("asc", ascending), ("desc", descending)):
                with self.subTest(key=key, direction=direction):
                    self.assert_names(expected, sort_by=key, sort_dir=direction)

    def test_invalid_missing_or_unsafe_sorts_default_to_miles_descending(self):
        cases = [{}, {"sort_by": "points"}, {"sort_dir": "asc"},
                 {"sort_by": "points", "sort_dir": "ASC"}, {"sort_by": "points", "sort_dir": ""}]
        cases += [{"sort_by": key, "sort_dir": "asc"} for key in
                  ("", "user__password", "__class__", "-points", "?", "points); DROP TABLE participants_participant; --")]
        for params in cases:
            with self.subTest(params=params):
                self.assert_names(["بدر", "أحمد", "خالد"], **params)

    def test_numeric_and_text_ties_keep_name_then_pk_baseline_in_both_directions(self):
        Participant.objects.filter(pk__in=[self.a.pk, self.b.pk, self.c.pk]).update(
            miles=7, points=7, purchase_points=7, group=self.group_a, academic_stage="grade_5",
        )
        for key in ("miles", "points", "purchase_points", "group", "academic_stage"):
            for direction in ("asc", "desc"):
                self.assert_names(["أحمد", "بدر", "خالد"], sort_by=key, sort_dir=direction)
        User.objects.filter(pk__in=[self.a.user_id, self.b.user_id, self.c.user_id]).update(full_name="اسم مكرر")
        CircleAttendance.objects.all().delete()
        MeetingAttendance.objects.all().delete()
        for key in ("full_name", "points", "circle_days_attended", "meetings_attended"):
            for direction in ("asc", "desc"):
                self.assertEqual([row[2] for row in self.values(sort_by=key, sort_dir=direction)],
                                 ["0000000003", "0000000001", "0000000002"])

    def test_text_trim_case_and_group_ties_are_stable(self):
        for participant, name in ((self.a, " alpha "), (self.b, "ALPHA"), (self.c, "Beta")):
            User.objects.filter(pk=participant.user_id).update(full_name=name)
        for direction, names in (("asc", [" alpha ", "ALPHA", "Beta"]), ("desc", ["Beta", " alpha ", "ALPHA"])):
            self.assert_names(names, sort_by="full_name", sort_dir=direction)
        Participant.objects.filter(pk=self.b.pk).update(group=self.group_a)
        self.assert_names([" alpha ", "ALPHA", "Beta"], sort_by="group", sort_dir="asc")
        self.assert_names(["Beta", " alpha ", "ALPHA"], sort_by="group", sort_dir="desc")

    def test_zero_and_double_digit_attendance_are_numeric_and_distinct(self):
        CircleAttendance.objects.filter(participant=self.c).delete()
        MeetingAttendance.objects.filter(participant=self.c).delete()
        self.attendance(self.c, 10, 12)
        zero = self.student("0000000005", "سعد", None, "grade_7", 0, 0, 0)
        rows = self.values(sort_by="full_name", sort_dir="asc")
        counts = {row[2]: (row[8], row[9]) for row in rows}
        self.assertEqual(counts, {self.a.user.national_id: (2, 3), self.b.user.national_id: (3, 1),
                                  self.c.user.national_id: (10, 12), zero.user.national_id: (0, 0)})
        for key, ascending in (("circle_days_attended", ["سعد", "أحمد", "بدر", "خالد"]),
                               ("meetings_attended", ["سعد", "بدر", "أحمد", "خالد"])):
            self.assert_names(ascending, sort_by=key, sort_dir="asc")
            self.assert_names(list(reversed(ascending)), sort_by=key, sort_dir="desc")

    def test_null_group_and_missing_contact_are_readable_not_invented_numbers(self):
        Participant.objects.filter(pk=self.a.pk).update(group=None, phone="", guardian_phone="")
        User.objects.filter(pk=self.a.user_id).update(national_id=None, username="xlsx-no-identity")
        row = next(row for row in self.values() if row[1] == "أحمد")
        self.assertEqual([row[index] for index in (2, 3, 10, 11)], ["—"] * 4)
        self.assertEqual(len(self.values()), 3)

    def test_formula_prefixes_invalid_xml_and_urls_stay_explicit_text_without_external_links(self):
        prefixes = ["=1+1", "+SUM(1)", "-1+1", "@SUM(1)", "\t=1+1", "\r=1+1", "https://evil.invalid/?x=1&y=2"]
        for value in prefixes:
            with self.subTest(value=value):
                User.objects.filter(pk=self.a.user_id).update(full_name=value + "\x01<&>")
                Group.objects.filter(pk=self.group_a.pk).update(name="=group<&>\x02")
                Participant.objects.filter(pk=self.a.pk).update(phone="=1+1", guardian_phone="+00123")
                response = self.response(self.general)
                workbook = self.workbook(response)
                _, _, rows = self.sheet_rows(workbook)
                row = next(row for row in rows if row[2].value == "0000000001")
                self.assertEqual(row[1].value, value.replace("\r", "\n") + "<&>")
                self.assertEqual(row[3].value, "=group<&>")
                self.assertEqual(row[10].value, "=1+1")
                self.assertEqual(row[11].value, "+00123")
                for index in (1, 2, 3, 10, 11):
                    self.assertEqual(row[index].data_type, "s")
                    self.assertIsNone(row[index].hyperlink)
                with ZipFile(BytesIO(response.content)) as archive:
                    self.assertFalse(any("externalLinks" in name or name.endswith(".bin") for name in archive.namelist()))
                    for name in archive.namelist():
                        if not name.endswith((".xml", ".rels")):
                            continue
                        root = ElementTree.fromstring(archive.read(name))
                        self.assertFalse(any(node.tag.rsplit("}", 1)[-1] == "f" for node in root.iter()), name)
                        self.assertFalse(any(node.attrib.get("TargetMode") == "External" for node in root.iter()), name)
                        self.assertNotIn(b"<!DOCTYPE", archive.read(name))

    def test_empty_result_is_a_complete_workbook_with_headers_and_no_private_data(self):
        response = self.response(self.general, group=["بيئة لا توجد"])
        workbook = self.workbook(response)
        sheet, header, rows = self.sheet_rows(workbook)
        self.assertEqual(rows, [])
        self.assertEqual(sheet.freeze_panes, f"B{header + 1}")
        content = " ".join(str(cell.value) for row in sheet for cell in row if cell.value)
        self.assertIn("لا توجد نتائج مطابقة", content)
        for student in (self.a, self.b, self.c, self.archived):
            self.assertNotIn(student.user.national_id, content)

    def test_search_remains_local_and_is_not_a_server_filter(self):
        self.assert_names(["بدر", "أحمد", "خالد"], q=self.a.user.national_id, search="أحمد")

    def test_current_role_change_restricts_stale_general_to_current_group_assignments(self):
        self.policy(self.general)
        stale = User.objects.select_related("report_permissions").get(pk=self.general.pk)
        self.group_b.supervisor.add(self.general)
        User.objects.filter(pk=self.general.pk).update(role=Role.GROUP_SUPERVISOR)
        self.assert_names(["بدر"], stale, status="all", group=[self.outside.name])

    def test_stale_account_manager_cannot_export_archived_after_current_demotion(self):
        from .views import ParticipantsDataPDFExportView
        for old_role in (Role.GENERAL_SUPERVISOR, Role.SUPERADMIN):
            for new_role in (Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR):
                User.objects.filter(pk=self.general.pk).update(role=old_role)
                self.policy(self.general)
                stale = User.objects.get(pk=self.general.pk)
                self.group_a.supervisor.add(self.general)
                User.objects.filter(pk=self.general.pk).update(role=new_role)
                expected = ["أحمد"] if new_role == Role.GROUP_SUPERVISOR else ["بدر", "أحمد", "خالد"]
                for status in ("all", "inactive"):
                    with self.subTest(old=old_role, current=new_role, status=status):
                        self.assert_names(expected, stale, status=status)
                        request = self.factory.get(self.url, {"status": status})
                        request.user = stale
                        queryset = ParticipantsDataPDFExportView()._get_participants(request)
                        self.assertFalse(queryset.filter(user__is_active=False).exists())
                self.assertEqual(stale.role, old_role)

    def test_nonadministrative_and_inactive_denied_before_builder_or_export_import(self):
        for actor in (self.a.user, self.disabled, AnonymousUser()):
            with self.subTest(actor=getattr(actor, "role", None)), \
                 mock.patch.object(ParticipantsDataExcelExportView, "_get_participants") as builder, \
                 mock.patch("builtins.__import__", wraps=__import__) as importer, \
                 CaptureQueriesContext(connection) as queries:
                response = self.response(actor)
            self.assertEqual(response.status_code, 302 if not actor.is_authenticated else 403)
            self.assert_private(response)
            builder.assert_not_called()
            self.assertFalse(any(call.args and call.args[0].endswith(("participant_exports", "report_center_exports"))
                                 for call in importer.call_args_list))
            self.assert_no_participant_queries(queries)

    def test_untrusted_identity_remains_text_not_formula_or_number(self):
        for identity in ("=1+1", "+00123", "-00123", "@SUM(1)", "0000012345"):
            User.objects.filter(pk=self.a.user_id).update(national_id=identity)
            workbook = self.workbook(self.response(self.general))
            _, _, rows = self.sheet_rows(workbook)
            row = next(row for row in rows if row[1].value == "أحمد")
            self.assertEqual(row[2].value, identity)
            self.assertEqual(row[2].data_type, "s")
            self.assertEqual(row[2].number_format, "@")
            self.assertIsNone(row[2].hyperlink)

    def test_partial_save_failure_never_becomes_download(self):
        def fail_save(workbook, stream):
            stream.write(b"PK-partial-private-workbook")
            raise OSError("private-identity-secret")
        with mock.patch("openpyxl.workbook.workbook.Workbook.save", autospec=True, side_effect=fail_save), \
             mock.patch("logging.Logger._log") as log:
            response = self.response(self.general)
        self.assertEqual(response.status_code, 503)
        self.assert_private(response)
        self.assertNotIn("Content-Disposition", response)
        self.assertNotIn(b"PK-partial", response.content)
        self.assertNotIn(b"private-identity-secret", response.content)
        log.assert_not_called()

    def test_get_does_not_write_domain_models_or_balances(self):
        models = [model for label in ("accounts", "participants") for model in apps.get_app_config(label).get_models()
                  if not model._meta.proxy]
        models.append(Group.supervisor.through)
        def snapshot():
            return {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
        before = snapshot()
        writes = []
        def watch(execute, sql, params, many, context):
            if sql.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP"}:
                writes.append(sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(watch):
            self.values(status="all", sort_by="purchase_points", sort_dir="asc")
            self.values(group=[self.group_a.name], sort_by="points", sort_dir="desc")
            self.workbook(self.client.get(self.url, {"status": "all", "sort_by": "miles", "sort_dir": "desc"}))
        self.assertEqual(writes, [])
        self.assertEqual(snapshot(), before)

    def test_post_is_405_private_without_data_or_export_import(self):
        with mock.patch.object(ParticipantsDataExcelExportView, "_get_participants") as builder, \
             mock.patch("builtins.__import__", wraps=__import__) as importer:
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 405)
        self.assert_private(response)
        self.assertNotIn("Content-Disposition", response)
        builder.assert_not_called()
        self.assertFalse(any(call.args and call.args[0].endswith("participant_exports") for call in importer.call_args_list))

    def test_excel_never_imports_weasyprint_or_calls_pdf_generation(self):
        native_import = __import__
        def guarded_import(name, *args, **kwargs):
            if name == "weasyprint" or name.startswith("weasyprint."):
                raise AssertionError("Excel must not load the PDF engine")
            return native_import(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=guarded_import), \
             mock.patch("participants.views.render_to_string") as html:
            self.assert_names(["بدر", "أحمد", "خالد"])
        html.assert_not_called()

    def test_render_or_import_failure_is_arabic_503_without_attachment_or_private_exception_log(self):
        for failure in (ImportError("private-identity-secret"), OSError("private-identity-secret"), ValueError("private-identity-secret")):
            with self.subTest(error=type(failure).__name__), \
                 mock.patch("participants.participant_exports.export_participants_xlsx", side_effect=failure), \
                 mock.patch("logging.Logger._log") as log:
                response = self.response(self.general)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
            self.assert_private(response)
            self.assertNotIn("Content-Disposition", response)
            self.assertIn("تعذر تصدير بيانات المشاركين", response.content.decode())
            self.assertNotIn("private-identity-secret", response.content.decode())
            log.assert_not_called()
        native_import = __import__
        def unavailable(name, *args, **kwargs):
            if name == "participant_exports":
                raise ImportError("private-identity-secret")
            return native_import(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=unavailable):
            response = self.response(self.general)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Content-Disposition", response)
        self.assert_private(response)
