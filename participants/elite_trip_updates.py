"""Operational post-approval changes; signed trip/consent snapshots stay intact."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from accounts.models import Role
from . import elite_trips as services
from .models import EliteTrip, EliteTripNomination, Participant


def _scope(trip):
    value = trip.snapshot.get("trip", {}).get("scope_group", "")
    return services._id(value) if value not in (None, "") else None


def _open(trip):
    if trip.status != EliteTrip.Status.APPROVED or trip.approved_at is None:
        raise ValidationError("يمكن تعديل الظهور والترشيحات للرحلة المعتمدة المفتوحة فقط؛ المغلقة والملغاة للعرض.")


def published_trip_rows(trip):
    """Candidate display is read-only, with explicit retention of old selections."""
    scope = _scope(trip)
    candidates = Participant.objects.filter(group__isnull=False, user__role=Role.PARTICIPANT,
        user__is_active=True, user__is_staff=False, user__is_superuser=False).select_related("user", "group")
    if scope is not None:
        candidates = candidates.filter(group_id=scope)
    nominations = {item.participant_id: item for item in trip.nominations.filter(frozen_member=True)}
    responded = set(trip.nominations.filter(consent__isnull=False).values_list("participant_id", flat=True))
    rows = []
    for participant in candidates.order_by("group__name", "user__full_name", "pk"):
        nomination = nominations.pop(participant.pk, None)
        rows.append({"participant_id": participant.pk,
            "student_name": nomination.student_name if nomination else participant.user.full_name,
            "group_name": nomination.group_name if nomination else participant.group.name,
            "group_id": nomination.group_snapshot_id if nomination else participant.group_id,
            "is_selected": bool(nomination and nomination.is_selected), "eligible": True,
            "in_scope": True, "can_select": True, "has_response": participant.pk in responded})
    for nomination in nominations.values():
        rows.append({"participant_id": nomination.participant_id, "student_name": nomination.student_name,
            "group_name": nomination.group_name, "group_id": nomination.group_snapshot_id,
            "is_selected": nomination.is_selected, "eligible": False, "in_scope": False,
            "can_select": nomination.is_selected, "has_response": nomination.participant_id in responded})
    rows.sort(key=lambda row: (row["group_name"], row["student_name"], row["participant_id"]))
    return rows


def update_published_trip(actor, trip_id, data):
    services._require_actor(actor)
    services._confirm(services._single(data, "confirm"))
    action = services._single(data, "action", required=False)
    if action and action != "update":
        raise ValidationError("الإجراء المطلوب غير معروف.")
    visibility = services._single(data, "student_visibility")
    if visibility not in EliteTrip.StudentVisibility.values:
        raise ValidationError("اختر ظهور الرحلة للمرشحين فقط أو للمرشحين وغير المرشحين.")
    version = services._single(data, "version")
    permitted = {"action", "version", "confirm", "student_visibility", "selected_ids", "csrfmiddlewaretoken"}
    if any(name not in permitted for name in data):
        raise ValidationError("هذا التعديل للظهور والترشيحات فقط؛ تفاصيل الرحلة المعتمدة لا تتغير.")
    raw = data.getlist("selected_ids") if hasattr(data, "getlist") else data.get("selected_ids", [])
    if not isinstance(raw, (list, tuple)):
        raise ValidationError("قائمة الطلاب غير صالحة.")
    selected = [services._id(value) for value in raw]
    if len(selected) != len(set(selected)):
        raise ValidationError("أُرسل الطالب أكثر من مرة؛ أعد فتح الصفحة.")
    selected = set(selected)
    with transaction.atomic():
        actor, users = services._lock_users(actor, roster=True)
        trip = get_object_or_404(EliteTrip.objects.select_for_update(), pk=trip_id)
        _open(trip)
        services._version(trip, version)
        eligible, groups, ranks = services._locked_roster(users)
        scope = _scope(trip)
        eligible = {item.pk: item for item in eligible if scope is None or item.group_id == scope}
        existing = {item.participant_id: item for item in trip.nominations.order_by("pk").select_for_update()}
        old_selected = {pk for pk, item in existing.items() if item.frozen_member and item.is_selected}
        # An unchanged historical selection can be retained even after a transfer
        # or account disable. Re-adding it later must satisfy current eligibility.
        if not selected.issubset(set(eligible) | old_selected):
            raise ValidationError("اختر طلابًا نشطين داخل نطاق الرحلة؛ لا يمكن إضافة طالب خارج النطاق أو حساب غير مؤهل.")
        changed_ids = old_selected ^ selected
        new = []
        changed = []
        now = timezone.now()
        for participant_id in selected - old_selected:
            participant = eligible[participant_id]
            nomination = existing.get(participant_id)
            if nomination is None:
                nomination = EliteTripNomination(trip=trip, participant=participant)
                new.append(nomination)
            else:
                changed.append(nomination)
            if not nomination.frozen_member:
                nomination.student_name = users[participant.user_id].full_name
                nomination.group_name = groups[participant.group_id].name
                nomination.group_snapshot_id = participant.group_id
                nomination.points_snapshot = participant.points
                nomination.rank_snapshot = ranks[participant_id]
                nomination.frozen_member = True
            nomination.is_selected = True
            if nomination.notified_at is None:
                nomination.notified_at = now
        for participant_id in old_selected - selected:
            nomination = existing[participant_id]
            nomination.is_selected = False
            changed.append(nomination)
        old_visibility = trip.student_visibility
        if not changed_ids and old_visibility == visibility:
            return trip
        services._persist_roster(new, changed)
        trip.student_visibility = visibility
        trip.version += 1
        trip.save(update_fields=["student_visibility", "version", "updated_at"])
        services._audit(trip, actor, "published_updated", version=trip.version,
            previous_version=trip.version - 1, added_count=len(selected - old_selected),
            removed_count=len(old_selected - selected),
            added_ids=sorted(selected - old_selected), removed_ids=sorted(old_selected - selected),
            previous_visibility=old_visibility, student_visibility=visibility)
        notify_ids = set(trip.nominations.filter(participant_id__in=changed_ids, frozen_member=True).values_list("pk", flat=True))
        if old_visibility == EliteTrip.StudentVisibility.SELECTED and visibility == EliteTrip.StudentVisibility.ALL:
            notify_ids.update(trip.nominations.filter(frozen_member=True, is_selected=False).values_list("pk", flat=True))
        from .trip_notifications import emit_trip_notifications
        emit_trip_notifications(trip, nomination_ids=notify_ids)
        return trip
