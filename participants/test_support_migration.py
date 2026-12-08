"""0031 is additive and preserves existing grants and participant balances."""
from importlib import import_module

from django.db import connection, migrations
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class GranularSupportMigrationTests(TransactionTestCase):
    migrate_from = [("participants", "0030_task_grade_permissions")]
    migrate_to = [("participants", "0031_granular_capabilities_support")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        self.latest = executor.loader.graph.leaf_nodes()
        executor.migrate(self.migrate_from)
        self.old_apps = executor.loader.project_state(self.migrate_from).apps

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.latest)
        super().tearDown()

    def test_0031_preserves_identity_balances_policies_and_legacy_flags(self):
        old_user = self.old_apps.get_model("accounts", "User")
        old_cap = self.old_apps.get_model("participants", "SupervisorCapability")
        old_participant = self.old_apps.get_model("participants", "Participant")
        old_report = self.old_apps.get_model("participants", "SupervisorReportPermission")
        old_grade = self.old_apps.get_model("participants", "SupervisorTaskGradePermission")
        supervisor = old_user.objects.create(username="migration-granular-supervisor", role="limited_supervisor")
        student = old_user.objects.create(username="migration-granular-student", role="participant")
        old_participant.objects.create(user=student, academic_stage="grade_7", points=31, miles=310, purchase_points=9)
        old_cap.objects.create(supervisor=supervisor, manage_store=True, follow_tasks=True, manage_students=True,
                               granted_by=supervisor)
        old_report.objects.create(supervisor=supervisor, view_reports=True, prepare_reports=False, granted_by=supervisor)
        old_grade.objects.create(supervisor=supervisor, enabled=False, granted_by=supervisor)
        models = (old_user, old_cap, old_participant, old_report, old_grade)
        before = {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        for model in models:
            current = new_apps.get_model(model._meta.app_label, model._meta.model_name)
            fields = [field.attname for field in model._meta.concrete_fields]
            self.assertEqual(list(current.objects.order_by("pk").values(*fields)), before[model._meta.label])
        current_cap = new_apps.get_model("participants", "SupervisorCapability")
        old_names = {field.name for field in old_cap._meta.fields}
        details = [field for field in current_cap._meta.fields if field.name not in old_names]
        self.assertEqual(len(details), 10)
        row = current_cap.objects.get(supervisor_id=supervisor.pk)
        for field in details:
            self.assertTrue(field.null)
            self.assertIsNone(getattr(row, field.name))
        for name in ("SupportTicket", "SupportMessage"):
            self.assertFalse(new_apps.get_model("participants", name).objects.exists())
        migration = import_module("participants.migrations.0031_granular_capabilities_support").Migration
        self.assertFalse(any(isinstance(operation, migrations.RunPython) for operation in migration.operations))
