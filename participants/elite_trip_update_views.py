"""Manager-only operational trip UI; all writes belong to the update service."""
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect

from . import elite_trip_updates as updates
from . import elite_trips as services
from .elite_trip_views import PrivateTripView, _error_text
from .models import EliteTrip


class EliteTripManageForm(forms.Form):
    student_visibility = forms.ChoiceField(
        choices=EliteTrip.StudentVisibility.choices, label="ظهور الرحلة للطالب",
        error_messages={"required": "اختر سياسة ظهور الرحلة.", "invalid_choice": "اختر إحدى سياسات الظهور المتاحة."},
    )


class EliteTripManageView(PrivateTripView):
    template_name = "participants/elite_trips/manage.html"
    page_title = "تعديل الظهور والترشيحات"
    actions = ("update",)

    def manage_context(self, trip, *, error="", bound=False):
        # Every displayed participant comes from the authorized read-only roster.
        # Never look up a foreign submitted ID to reconstruct a failed request.
        rows = updates.published_trip_rows(trip)
        form = EliteTripManageForm(self.request.POST if bound else None,
                                   initial={"student_visibility": trip.student_visibility})
        if bound:
            form.is_valid()
            try:
                selected = {services._id(raw) for raw in self.request.POST.getlist("selected_ids")}
            except ValidationError:
                # Malformed IDs cannot turn an error into a silently cleared roster.
                selected = None
            if selected is not None:
                for row in rows:
                    row["is_selected"] = row["participant_id"] in selected
        return self.context(trip, trip=trip, trip_data=services.trip_data(trip),
                            rows=rows, form=form, version=trip.version,
                            selected_count=sum(row["is_selected"] for row in rows),
                            can_update=trip.status == EliteTrip.Status.APPROVED and trip.approved_at is not None,
                            error=error)

    def get(self, request, pk):
        trip = self.trip(pk)
        if trip.status == EliteTrip.Status.DRAFT:
            return redirect("participants:elite_trip_edit", pk=trip.pk)
        if trip.status != EliteTrip.Status.APPROVED or trip.approved_at is None:
            return redirect("participants:elite_trip_responses", pk=trip.pk)
        return self.render(self.manage_context(trip))

    def post(self, request, pk):
        try:
            trip = updates.update_published_trip(request.user, pk, request.POST)
        except ValidationError as error:
            # The service may have waited for a concurrent save/close. Use a new
            # trip, roster and version, but retain the manager's visible choices.
            return self.render(self.manage_context(self.trip(pk), error=_error_text(error), bound=True), status=400)
        messages.success(request, "تم حفظ ظهور الرحلة والترشيحات. اللقطة الأصلية والردود والوثائق المحفوظة لم تتغير.")
        return redirect("participants:elite_trip_manage", pk=trip.pk)
