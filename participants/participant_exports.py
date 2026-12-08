"""In-memory Excel adapter for an already-authorized, ordered participant roster.

Scope, status and ordering belong to the view. This adapter exports only the
roster's explicit columns, never administrative tools or private report notes.
The shared renderer keeps untrusted text as OOXML strings, not formulas.
"""

from .report_center_exports import export_reports_xlsx


PARTICIPANT_EXPORT_COLUMNS = [
    "#", "الاسم", "الهوية", "البيئة", "المرحلة", "الأميال", "النقاط",
    "النقاط الشرائية", "أيام حضور الحلقة", "مرات حضور اللقاء",
    "جوال المشارك", "جوال الولي", "حالة الحساب",
]


def export_participants_xlsx(participants, generated_at):
    """Return a complete workbook, preserving identifiers and phones as text."""
    rows = []
    for index, participant in enumerate(participants, 1):
        rows.append({"cells": [
            index,
            participant.user.full_name or "—",
            participant.user.national_id or "—",
            participant.group.name if participant.group else "—",
            participant.get_academic_stage_display() or "—",
            participant.miles,
            participant.points,
            participant.purchase_points,
            participant.circle_days_attended,
            participant.meetings_attended,
            participant.phone or "—",
            participant.guardian_phone or "—",
            "النشط" if participant.user.is_active else "المؤرشف",
        ]})
    return export_reports_xlsx([{
        "key": "participants_data",
        "title": "بيانات المشاركين",
        "description": "رحّال — بيانات المشاركين ضمن النطاق والفلاتر المسموحة وقت الإصدار.",
        "metrics": [{"label": "عدد المشاركين", "value": len(rows)}],
        "notes": [
            "عدادا الحضور تراكميان للسجلات التي تحمل حضورًا فعليًا، دون مضاعفة بين العدادين.",
            "البحث النصي محلي في الجدول ولا يقيّد ملف التصدير.",
        ],
        "sections": [{"title": "قائمة المشاركين", "columns": PARTICIPANT_EXPORT_COLUMNS, "rows": rows}],
    }], [{"label": "المنطقة الزمنية", "value": "الرياض — Asia/Riyadh"}], generated_at)
