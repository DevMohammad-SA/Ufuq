"""Read-only response status for current environment supervisors.

Never pass trip/consent model instances to this audience: a deferred private
field can otherwise be loaded by a template or an innocent context helper.
"""
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import Http404

from accounts.models import Role

from .elite_trips import _fresh_user, _id
from .models import EliteTrip, EliteTripNomination, Group


FOLLOWUP_STATUSES = (EliteTrip.Status.APPROVED, EliteTrip.Status.CLOSED)
DECISION_LABELS = {"yes": "موافق", "no": "غير موافق", "pending": "لم يجب"}


def can_follow_elite_trips(user):
    actor = _fresh_user(user)
    return actor is not None and actor.role == Role.GROUP_SUPERVISOR


def scoped_nominations(user):
    """Authorization remains in the final SELECT, not a prefetched ID list.

    Both M2M assignments and participant membership are current. A transfer
    changes the reader, not the frozen invitation or its historical contents.
    """
    actor = _fresh_user(user)
    if actor is None or actor.role != Role.GROUP_SUPERVISOR:
        raise PermissionDenied
    groups = Group.objects.filter(
        supervisor__pk=actor.pk,
        supervisor__role=Role.GROUP_SUPERVISOR,
        supervisor__is_active=True,
    ).values("pk")
    return EliteTripNomination.objects.filter(
        participant__group_id__in=groups,
        frozen_member=True,
        is_selected=True,
        trip__status__in=FOLLOWUP_STATUSES,
    )


def _counts():
    return {
        "selected_count": Count("pk"),
        "response_count": Count("pk", filter=Q(consent__decision__in=("yes", "no"))),
        "yes_count": Count("pk", filter=Q(consent__decision="yes")),
        "no_count": Count("pk", filter=Q(consent__decision="no")),
    }


def _trip_metadata(record):
    return {
        "pk": record["trip_id"],
        "title": record["trip__title"],
        "date": record["trip__date"],
        "status": record["trip__status"],
        "status_label": dict(EliteTrip.Status.choices)[record["trip__status"]],
    }


def followup_trip_list(user):
    records = scoped_nominations(user).order_by().values(
        "trip_id", "trip__title", "trip__date", "trip__status",
    ).annotate(**_counts()).order_by("-trip_id")
    return [
        {**_trip_metadata(record),
         **{key: record[key] for key in _counts()},
         "pending_count": record["selected_count"] - record["response_count"]}
        for record in records
    ]


def followup_response_context(user, pk, params):
    # Object authorization precedes loading even the trip's title. No full trip
    # or snapshot is fetched, including for missing/out-of-scope requests.
    from django.core.exceptions import ValidationError
    try:
        pk = _id(pk)
    except ValidationError:
        raise Http404 from None
    nominations = scoped_nominations(user).filter(trip_id=pk)
    metadata = nominations.order_by().values(
        "trip_id", "trip__title", "trip__date", "trip__status",
    ).first()
    if metadata is None:
        raise Http404
    counts = nominations.aggregate(**_counts())
    kpis = {
        "selected": counts["selected_count"],
        "answered": counts["response_count"],
        "yes": counts["yes_count"],
        "no": counts["no_count"],
        "pending": counts["selected_count"] - counts["response_count"],
    }
    groups = [
        {"id": record["participant__group_id"], "name": record["participant__group__name"]}
        for record in nominations.order_by("participant__group__name", "participant__group_id").values(
            "participant__group_id", "participant__group__name",
        ).distinct()
    ]
    filters = {name: params.get(name, "").strip() for name in ("group", "status", "q")}
    filters["q"] = filters["q"][:100]
    invalid = (
        any(len(params.getlist(name)) > 1 for name in filters)
        or (filters["group"] and filters["group"] not in {str(group["id"]) for group in groups})
        or (filters["status"] and filters["status"] not in ("answered", "pending", "yes", "no"))
    )
    rows = []
    if not invalid:
        visible = nominations
        if filters["group"]:
            visible = visible.filter(participant__group_id=filters["group"])
        if filters["status"] == "answered":
            visible = visible.filter(consent__decision__in=("yes", "no"))
        elif filters["status"] == "pending":
            visible = visible.filter(consent__isnull=True)
        elif filters["status"]:
            visible = visible.filter(consent__decision=filters["status"])
        # The SQL scope is still applied on this final name/decision SELECT.
        records = visible.order_by("participant__group__name", "student_name", "participant_id").values(
            "student_name", "participant_id", "participant__group_id",
            "participant__group__name", "consent__decision",
        )
        for record in records:
            code = "P{}".format(record["participant_id"])
            if (filters["q"] and filters["q"].casefold() not in record["student_name"].casefold()
                    and filters["q"].casefold() not in code.casefold()):
                continue
            decision = record["consent__decision"] or "pending"
            rows.append({
                "student_name": record["student_name"], "student_code": code,
                "group_id": record["participant__group_id"], "group_name": record["participant__group__name"],
                "decision": decision, "decision_label": DECISION_LABELS[decision],
            })
    return {
        "trip": _trip_metadata(metadata), "kpis": kpis, "groups": groups,
        "filters": filters, "rows": rows, "filtered_count": len(rows),
        "error": "فلتر غير صالح؛ لم تُعرض بيانات خارج النطاق." if invalid else "",
    }
