from django.urls import path

from . import views
from .report_views import StudentReportView
from .report_center_views import ReportCenterView, ReportCenterExportView
from .permission_views import TaskReviewPermissionsView
from .student_views import StudentDetailView
from .management_views import (
    ParticipantEditView, SupervisorListView, SupervisorFormView, SupervisorDeleteView,
    SupervisorGrantGeneralView, SupervisorCapabilitiesView, LimitedSupervisorDashboardView,
)
from .participant_lifecycle import ParticipantDeleteView, ParticipantRestoreView
from .student_management import StudentManagementListView
from .supervisor_permissions import SupervisorStudentReportsView
from .student_simulation import StudentSimulationListView, StudentSimulationView
from .support_views import (
    SupportTicketListView, SupportTicketNewView, SupportTicketDetailView, SupportTicketImageView,
)
from .elite_trip_views import (
    EliteTripListView, EliteTripEditView, EliteTripReviewView, EliteTripResponsesView,
    StudentTripsView, TripInvitationView, TripConsentDetailView, TripConsentPDFView,
    TripNotificationsView, TripNotificationReadView, TripConsentAttachmentView,
    TripConsentResetView,
)
from .elite_trip_update_views import EliteTripManageView

app_name = "participants"

urlpatterns = [
    path("dashboard/", views.ParticipantDashboardView.as_view(), name="dashboard"),
    path("supervisor/dashboard/", views.SupervisorDashboardView.as_view(), name="supervisor_dashboard"),
    path("support/", SupportTicketListView.as_view(), name="support_list"),
    path("support/new/", SupportTicketNewView.as_view(), name="support_new"),
    path("support/<int:pk>/", SupportTicketDetailView.as_view(), name="support_detail"),
    path("support/<int:ticket_pk>/images/<int:message_pk>/", SupportTicketImageView.as_view(), name="support_image"),
    path("student-simulation/", StudentSimulationListView.as_view(), name="student_simulation_list"),
    path("student-simulation/<int:student_pk>/", StudentSimulationView.as_view(), name="student_simulation_start"),
    path("student-simulation/<int:student_pk>/<path:student_path>", StudentSimulationView.as_view(), name="student_simulation"),
    path("quran-circle/", views.QuranCircleAttendanceView.as_view(), name="quran_circle_attendance"),
    path("weekly-activity/", views.WeeklyActivityAttendanceView.as_view(), name="weekly_activity_attendance"),
    path("elite-trip-attendance/", views.EliteTripAttendanceView.as_view(), name="elite_trip_attendance"),
    path("elite-trips/", EliteTripListView.as_view(), name="elite_trip_list"),
    path("elite-trips/<int:pk>/edit/", EliteTripEditView.as_view(), name="elite_trip_edit"),
    path("elite-trips/<int:pk>/manage/", EliteTripManageView.as_view(), name="elite_trip_manage"),
    path("elite-trips/<int:pk>/review/", EliteTripReviewView.as_view(), name="elite_trip_review"),
    path("elite-trips/<int:pk>/responses/", EliteTripResponsesView.as_view(), name="elite_trip_responses"),
    path("my-trips/", StudentTripsView.as_view(), name="student_trips"),
    path("my-trips/notifications/", TripNotificationsView.as_view(), name="trip_notifications"),
    path("my-trips/notifications/<int:pk>/read/", TripNotificationReadView.as_view(), name="trip_notification_read"),
    path("trip-invitations/<int:pk>/", TripInvitationView.as_view(), name="trip_invitation"),
    path("trip-consents/<int:pk>/", TripConsentDetailView.as_view(), name="trip_consent_detail"),
    path("trip-consents/<int:pk>/pdf/", TripConsentPDFView.as_view(), name="trip_consent_pdf"),
    path("trip-consents/<int:pk>/attachment/", TripConsentAttachmentView.as_view(), name="trip_consent_attachment"),
    path("trip-consents/<int:pk>/reset/", TripConsentResetView.as_view(), name="trip_consent_reset"),
    path("import/", views.ParticipantImportView.as_view(), name="import_participants"),
    path("add-participant/", views.AddParticipantView.as_view(), name="add_participant"),
    path("general-supervisor/dashboard/", views.GeneralSupervisorDashboardView.as_view(), name="general_supervisor_dashboard"),
    path("points-snapshots/", views.PointsSnapshotHistoryView.as_view(), name="points_snapshot_history"),
    path("extra-points/", views.ExtraPointsView.as_view(), name="extra_points"),
    path("points-ledger/", views.PointsLedgerView.as_view(), name="points_ledger"),
    path("data/", views.ParticipantsDataView.as_view(), name="participants_data"),
    path("student-report/", StudentReportView.as_view(), name="student_report"),
    path("reports/", ReportCenterView.as_view(), name="report_center"),
    path("reports/export/", ReportCenterExportView.as_view(), name="report_center_export"),
    path("students/manage/", StudentManagementListView.as_view(), name="student_management"),
    path("students/<int:pk>/", StudentDetailView.as_view(), name="student_detail"),
    path("students/<int:pk>/edit/", ParticipantEditView.as_view(), name="participant_edit"),
    path("students/<int:pk>/delete/", ParticipantDeleteView.as_view(), name="participant_delete"),
    path("students/<int:pk>/restore/", ParticipantRestoreView.as_view(), name="participant_restore"),
    path("supervisors/", SupervisorListView.as_view(), name="supervisor_list"),
    path("supervisors/add/", SupervisorFormView.as_view(), name="supervisor_add"),
    path("supervisors/<int:pk>/edit/", SupervisorFormView.as_view(), name="supervisor_edit"),
    path("supervisors/<int:pk>/delete/", SupervisorDeleteView.as_view(), name="supervisor_delete"),
    path("supervisors/<int:pk>/grant-general/", SupervisorGrantGeneralView.as_view(), name="supervisor_grant_general"),
    path("supervisors/<int:pk>/capabilities/", SupervisorCapabilitiesView.as_view(), name="supervisor_capabilities"),
    path("supervisors/<int:pk>/student-reports/", SupervisorStudentReportsView.as_view(), name="supervisor_student_reports"),
    path("limited-supervisor/dashboard/", LimitedSupervisorDashboardView.as_view(), name="limited_supervisor_dashboard"),
    path("data/export-pdf/", views.ParticipantsDataPDFExportView.as_view(), name="participants_data_pdf"),
    path("data/export-excel/", views.ParticipantsDataExcelExportView.as_view(), name="participants_data_excel"),
    path("tasks/review/", views.WeeklyTaskReviewView.as_view(), name="weekly_task_review"),
    path("tasks/review-permissions/", TaskReviewPermissionsView.as_view(), name="task_review_permissions"),
    path("tasks/archive/", views.TasksArchiveView.as_view(), name="tasks_archive"),
    path("tasks/submit/", views.TaskSubmissionView.as_view(), name="task_submission"),
    path("store/", views.StoreView.as_view(), name="store"),
    path("store/management/", views.StoreManagementView.as_view(), name="store_management"),
]
