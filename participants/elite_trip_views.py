"""Role-isolated trip UI. No report grant, admin flag, or GET performs a write."""
import hashlib
import logging
import re
from collections import Counter

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.cache import patch_vary_headers
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.debug import sensitive_post_parameters

from accounts.models import Role

from .elite_trip_forms import GuardianTripConsentForm, EliteTripForm, CONSENT_FIELDS
from . import elite_trips as services
from . import elite_trip_followup as followup
from . import trip_notifications as notifications
from .models import EliteTrip, EliteTripNomination, GuardianTripConsent, Group

# Include missing/malformed paths and APPEND_SLASH redirects within these new
# feature prefixes, not only URL-resolved successful callbacks.
_PRIVATE_PATH = re.compile(r"^/participants/(?:elite-trips|my-trips|trip-invitations|trip-consents|student-simulation|support)(?:/.*)?$")
_LOGGER = logging.getLogger(__name__)


def private_response(response):
    response["Cache-Control"] = "private, no-store, no-cache, max-age=0, must-revalidate"
    response["CDN-Cache-Control"] = "no-store"
    response["Cloudflare-CDN-Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    # Native form POSTs need same-origin Origin/Referer for Django CSRF.
    # Never send private document URLs to any external origin.
    response["Referrer-Policy"] = "same-origin"
    response["X-Content-Type-Options"] = "nosniff"
    patch_vary_headers(response, ("Cookie",))
    return response


class EliteTripPrivateResponseMiddleware:
    """Integration must place this outside CSRF/forced-password middleware.

    Covers denials/redirects/errors produced BEFORE View.dispatch as well as the
    view responses. It changes caching only; global CSRF stays fully enforced.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        return private_response(response) if _PRIVATE_PATH.fullmatch(request.path_info) else response


def _error_text(error):
    return " ".join(error.messages)


class PrivateTripView(View):
    audience = "manager"
    http_method_names = ["get", "post", "head", "options"]
    template_name = ""
    page_title = "رحلات النخبة"
    actions = ()

    @method_decorator(sensitive_post_parameters("guardian_name", "guardian_relation", "notes", "signature", "review_token", "attachment_data", "attachment_resume_token"))
    def dispatch(self, request, *args, **kwargs):
        try:
            if not getattr(request.user, "is_authenticated", False):
                login = "accounts:login_participant" if self.audience == "student" else "accounts:login_supervisor"
                from django.contrib.auth.views import redirect_to_login
                from django.urls import reverse
                response = redirect_to_login(request.get_full_path(), reverse(login))
            else:
                actor = services._fresh_user(request.user)
                if actor is None:
                    raise PermissionDenied
                if self.audience == "manager":
                    services._require_actor(actor)
                elif self.audience == "followup":
                    if not services.can_manage_elite_trips(actor):
                        # Reject every write before parsing actions or loading
                        # an object, even when the caller crafts a manager POST.
                        if request.method not in ("GET", "HEAD", "OPTIONS") or not followup.can_follow_elite_trips(actor):
                            raise PermissionDenied
                        self.http_method_names = ["get", "head", "options"]
                elif self.audience == "student":
                    services._require_actor(actor, student=True)
                elif not (services.can_manage_elite_trips(actor) or services.can_use_student_trips(actor)):
                    raise PermissionDenied
                request.user = actor
                self.authorize_object(**kwargs)
                if request.method == "POST":
                    action = services._single(request.POST, "action")
                    if action not in self.actions:
                        return private_response(HttpResponse("الإجراء المطلوب غير معروف.", status=400))
                response = super().dispatch(request, *args, **kwargs)
        except PermissionDenied:
            response = HttpResponse("ليس لديك صلاحية الوصول إلى هذه الاستمارة.", status=403)
        except Http404:
            response = HttpResponse("الرحلة أو الاستمارة المطلوبة غير متاحة.", status=404)
        except ValidationError as error:
            response = HttpResponse(_error_text(error), status=400)
        except Exception as error:
            # Do not log payloads, notes, signatures, request.POST or exception
            # contents. Unexpected failures cannot look like a saved declaration.
            _LOGGER.error("EliteTrip operation failed (%s)", type(error).__name__)
            response = HttpResponse("تعذر إتمام الطلب الآن. لم يُؤكد الحفظ؛ أعد المحاولة لاحقًا.", status=500)
        return private_response(response)

    def authorize_object(self, **kwargs):
        """Optional object guard precedes action handling for student IDOR denials."""
        return None

    def context(self, frozen_trip=None, **kwargs):
        from .views import build_navbar
        active = "student_trips" if self.audience == "student" or services.can_use_student_trips(self.request.user) else "elite_trip_list"
        return {"navbar_items": build_navbar(self.request.user, active), "page_title": self.page_title,
                "error": "", **services.document_texts(frozen_trip), **kwargs}

    def render(self, context, status=200, template=None):
        return render(self.request, template or self.template_name, context, status=status)

    def trip(self, pk):
        try:
            pk = services._id(pk)
        except ValidationError:
            raise Http404 from None
        return get_object_or_404(EliteTrip, pk=pk)


class EliteTripListView(PrivateTripView):
    audience = "followup"
    template_name = "participants/elite_trips/list.html"
    actions = ("create",)

    def get(self, request):
        # Dispatch bound this actor's role. A later revocation must be denied
        # by the scoped reader, never interpreted as permission to manage.
        if request.user.role == Role.GROUP_SUPERVISOR:
            return self.render(
                self.context(trips=followup.followup_trip_list(request.user), page_title="استمارات الرحلات"),
                template="participants/elite_trips/followup_list.html",
            )
        services._require_actor(request.user)
        trips = EliteTrip.objects.annotate(
            selected_count=Count("nominations", filter=Q(nominations__is_selected=True, nominations__frozen_member=True), distinct=True),
            response_count=Count("nominations__consent", filter=Q(nominations__is_selected=True, nominations__frozen_member=True), distinct=True),
        )
        # Draft selected count is staged rather than frozen.
        for trip in trips:
            if trip.status == EliteTrip.Status.DRAFT:
                trip.selected_count = trip.nominations.filter(is_selected=True).count()
        return self.render(self.context(trips=trips))

    def post(self, request):
        trip = services.create_trip(request.user)
        return redirect("participants:elite_trip_edit", pk=trip.pk)


class EliteTripEditView(PrivateTripView):
    template_name = "participants/elite_trips/edit.html"
    actions = ("save",)

    def edit_context(self, trip, form=None, error=""):
        rows = services.staged_trip_rows(trip)
        if form is not None and form.is_bound:
            try:
                selected = {services._id(raw) for raw in self.request.POST.getlist("selected_ids")}
            except ValidationError:
                selected = set()
            for row in rows:
                row["is_selected"] = row["participant_id"] in selected
                row["reason"] = self.request.POST.get("reason_{}".format(row["participant_id"]), row["reason"])[:250]
        return self.context(trip, trip=trip, form=form if form is not None else EliteTripForm(instance=trip),
                            rows=rows, groups=Group.objects.order_by("name", "pk"),
                            selected_count=sum(row["is_selected"] and row["in_scope"] and row["eligible"] for row in rows),
                            roster_count=sum(row["in_scope"] and row["eligible"] for row in rows), version=trip.version, error=error)

    def get(self, request, pk):
        trip = self.trip(pk)
        if trip.status == EliteTrip.Status.APPROVED:
            return redirect("participants:elite_trip_manage", pk=pk)
        if trip.status != EliteTrip.Status.DRAFT:
            return redirect("participants:elite_trip_review", pk=pk)
        return self.render(self.edit_context(trip))

    def post(self, request, pk):
        trip = self.trip(pk)
        if trip.status != EliteTrip.Status.DRAFT or trip.approved_at is not None:
            raise ValidationError("تعديل المسودة متاح قبل الاعتماد فقط؛ تعديل الظهور والترشيحات له صفحة مستقلة للرحلة المعتمدة المفتوحة.")
        form = EliteTripForm(request.POST, instance=trip)
        if not form.is_valid():
            return self.render(self.edit_context(self.trip(pk), form=form), status=200)
        try:
            trip = services.save_trip_draft(request.user, pk, request.POST)
        except ValidationError as error:
            return self.render(self.edit_context(self.trip(pk), form=form, error=_error_text(error)), status=400)
        return redirect("participants:elite_trip_edit", pk=trip.pk)


class EliteTripReviewView(PrivateTripView):
    template_name = "participants/elite_trips/review.html"
    actions = ("approve",)

    def review_context(self, trip, error=""):
        rows = [row for row in services.staged_trip_rows(trip) if row["in_scope"] and row["eligible"]]
        selected = [row for row in rows if row["is_selected"]]
        form = EliteTripForm(data={name: getattr(trip, name + "_id") if name == "scope_group" else getattr(trip, name)
                                  for name in services.TRIP_FIELDS}, instance=trip, require_complete=True)
        complete = form.is_valid()
        return self.context(trip, trip=trip, trip_data=services.trip_data(trip), rows=rows, selected_rows=selected,
                            selected_count=len(selected), roster_count=len(rows), version=trip.version,
                            can_approve=trip.status == EliteTrip.Status.DRAFT and bool(selected) and complete,
                            form=form, error=error)

    def get(self, request, pk):
        return self.render(self.review_context(self.trip(pk)))

    def post(self, request, pk):
        try:
            trip = services.approve_trip(request.user, pk, services._single(request.POST, "version"), services._single(request.POST, "confirm"))
        except ValidationError as error:
            return self.render(self.review_context(self.trip(pk), error=_error_text(error)), status=400)
        return redirect("participants:elite_trip_responses", pk=trip.pk)


class EliteTripResponsesView(PrivateTripView):
    audience = "followup"
    template_name = "participants/elite_trips/responses.html"
    actions = ("close", "cancel")

    def response_context(self, trip, error=""):
        nominations = list(trip.nominations.filter(frozen_member=True).filter(
            Q(is_selected=True) | Q(consent__isnull=False),
        ).order_by("group_name", "rank_snapshot", "participant_id"))
        # Do not join/load the private binary signature in the follow-up list.
        consents = {item.nomination_id: item for item in GuardianTripConsent.objects.filter(nomination__in=nominations).defer("signature", "attachment")}
        active = [item for item in nominations if item.is_selected]
        active_consents = [consents[item.pk] for item in active if item.pk in consents]
        counts = Counter(item.decision for item in active_consents)
        archived_count = sum(not item.is_selected and item.pk in consents for item in nominations)
        filters = {name: self.request.GET.get(name, "").strip() for name in ("group", "status", "q")}
        filters["q"] = filters["q"][:100]
        # Operational additions carry their own nomination metadata. Never alter
        # or derive this filter solely from the original approval snapshot.
        group_names = {item.group_snapshot_id: item.group_name for item in nominations if item.group_snapshot_id is not None}
        groups = [{"id": pk, "name": name} for pk, name in sorted(group_names.items(), key=lambda item: (item[1], item[0]))]
        group_ids = {str(group["id"]) for group in groups}
        invalid = (any(len(self.request.GET.getlist(name)) > 1 for name in filters)
                   or (filters["group"] and filters["group"] not in group_ids)
                   or (filters["status"] and filters["status"] not in ("yes", "no", "pending")))
        rows = []
        if not invalid:
            for nomination in nominations:
                consent = consents.get(nomination.pk)
                decision = consent.decision if consent else "pending"
                code = "P{}".format(nomination.participant_id)
                if filters["group"] and str(nomination.group_snapshot_id) != filters["group"]:
                    continue
                if filters["status"] and decision != filters["status"]:
                    continue
                if filters["q"] and filters["q"].casefold() not in nomination.student_name.casefold() and filters["q"].casefold() not in code.casefold():
                    continue
                rows.append({"nomination_id": nomination.pk, "participant_id": nomination.participant_id,
                             "is_selected": nomination.is_selected,
                             "student_name": nomination.student_name, "student_code": code,
                             "group_id": nomination.group_snapshot_id, "group_name": nomination.group_name,
                             "points": nomination.points_snapshot, "rank": nomination.rank_snapshot,
                             "decision": decision, "decision_label": consent.get_decision_display() if consent else "بانتظار الرد",
                             "guardian_name": consent.guardian_name if consent else "",
                             "guardian_relation": consent.get_guardian_relation_display() if consent else "",
                             "notes": consent.notes if consent else "",
                             "notes_display": (consent.notes or "لا توجد ملاحظات") if consent else "بانتظار رد ولي الأمر",
                             "submitted_at": services.timezone.localtime(consent.submitted_at, services.RIYADH) if consent else None,
                             "consent_id": consent.pk if consent else None,
                             "can_reset_consent": bool(consent and nomination.is_selected
                                 and trip.status == EliteTrip.Status.APPROVED and trip.approved_at is not None)})
        active_rows = [row for row in rows if row["is_selected"]]
        archived_rows = [row for row in rows if not row["is_selected"]]
        return self.context(trip, trip=trip, trip_data=services.trip_data(trip), rows=rows, groups=groups, filters=filters,
                            active_rows=active_rows, archived_rows=archived_rows, archived_count=archived_count,
                            active_filtered_count=len(active_rows), archived_filtered_count=len(archived_rows),
                            kpis={"selected": len(active), "answered": len(active_consents), "yes": counts["yes"], "no": counts["no"], "pending": len(active) - len(active_consents)},
                            filtered_count=len(rows), version=trip.version, can_close=trip.status == EliteTrip.Status.APPROVED,
                            can_cancel=trip.status != EliteTrip.Status.CANCELLED, error=error or ("فلتر غير صالح؛ لم تُعرض بيانات خارج النطاق." if invalid else ""))

    def get(self, request, pk):
        if request.user.role == Role.GROUP_SUPERVISOR:
            return self.render(
                self.context(**followup.followup_response_context(request.user, pk, request.GET),
                             page_title="استمارات الرحلات"),
                template="participants/elite_trips/followup_responses.html",
            )
        services._require_actor(request.user)
        return self.render(self.response_context(self.trip(pk)))

    def post(self, request, pk):
        try:
            trip = services.change_trip_status(request.user, pk, {"close": "closed", "cancel": "cancelled"}[request.POST["action"]],
                                               services._single(request.POST, "version"), services._single(request.POST, "confirm"))
        except ValidationError as error:
            return self.render(self.response_context(self.trip(pk), error=_error_text(error)), status=400)
        return redirect("participants:elite_trip_responses", pk=trip.pk)


class StudentTripsView(PrivateTripView):
    audience = "student"
    template_name = "participants/elite_trips/student_trips.html"
    http_method_names = ["get", "head", "options"]
    page_title = "رحلاتي"

    def get(self, request):
        return self.render(self.context(trip_cards=services.student_trip_cards(request.user),
                                        **notifications.notification_context(request.user)))


def _notification_response(user):
    context = notifications.notification_context(user)
    return JsonResponse({"ok": True, "notifications": context["trip_notifications"],
                         "unread_count": context["trip_notifications_unread"],
                         "attention_count": context["trip_notifications_attention"]})


class TripNotificationsView(PrivateTripView):
    audience = "student"
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        return _notification_response(request.user)


class TripNotificationReadView(PrivateTripView):
    audience = "student"
    http_method_names = ["post", "options"]
    actions = ("read",)

    def authorize_object(self, **kwargs):
        try:
            pk = services._id(kwargs.get("pk"))
        except ValidationError:
            raise Http404 from None
        get_object_or_404(notifications.own_trip_notifications(self.request.user).only("pk"), pk=pk)

    def post(self, request, pk):
        notifications.mark_notification_read(request.user, pk)
        if "application/json" in request.headers.get("Accept", "").lower() and request.accepts("application/json"):
            return _notification_response(request.user)
        return redirect("participants:student_trips")


class TripInvitationView(PrivateTripView):
    audience = "student"
    template_name = "participants/elite_trips/invitation.html"
    actions = ("review", "submit")

    def authorize_object(self, **kwargs):
        self.nomination(kwargs.get("pk"))

    def nomination(self, pk):
        try:
            pk = services._id(pk)
        except ValidationError:
            raise Http404 from None
        return get_object_or_404(services.own_nominations(self.request.user, selected=True).select_related("trip"), pk=pk)

    def attachment_resume_binding(self, nomination, form, *, revision=None):
        # This ticket authorizes only re-review of these validated bytes, never
        # final submission. A fresh full-payload review token is still required.
        binding = {"user": self.request.user.pk, "nomination": nomination.pk,
                "trip": nomination.trip.snapshot_sha256,
                "attachment_sha256": hashlib.sha256(form.attachment_bytes).hexdigest(),
                "attachment_mime": form.attachment_mime}
        revision = services.consent_revision(nomination) if revision is None else revision
        if revision:
            binding["consent_revision"] = revision
        return binding

    def invitation_context(self, nomination, form=None, error="", *, recover_attachment=True, attachment_revision=None):
        consent = GuardianTripConsent.objects.filter(nomination=nomination).defer("signature", "attachment").first()
        form = form if form is not None else services.consent_form(nomination.trip)
        image = form.cleaned_data.get("signature", "") if form.is_bound and hasattr(form, "cleaned_data") else ""
        attachment_data = form.cleaned_data.get("attachment_data", "") if form.is_bound and hasattr(form, "cleaned_data") else ""
        if not recover_attachment:
            attachment_data = ""
            form.data = form.data.copy()
            form.data["attachment_data"] = ""
        resume_token = ""
        if attachment_data and form.attachment_bytes:
            # Bound fields normally show raw POST data; retain the canonical
            # file even when some other field failed initial validation.
            form.data = form.data.copy()
            form.data["attachment_data"] = attachment_data
            # Never promote validated old bytes to a newer reset revision.
            resume_token = signing.dumps(self.attachment_resume_binding(nomination, form, revision=attachment_revision),
                salt="participants.elite-trip.attachment-resume.v1", compress=True)
        nomination, safe_trip, consent = services.student_safe_objects(nomination, consent)
        return self.context(nomination.trip, nomination=nomination, trip=nomination.trip,
                            trip_data=services.trip_data(nomination.trip), form=form, consent=consent,
                            can_submit=nomination.trip.status == EliteTrip.Status.APPROVED and consent is None,
                            student_name=nomination.student_name, group_name=nomination.group_name,
                            has_attachment=bool(attachment_data), attachment_data_url=attachment_data,
                            attachment_mime=getattr(form, "attachment_mime", ""),
                            attachment_label=services.trip_data(nomination.trip).get("attachment_label", ""),
                            attachment_resume_token=resume_token,
                            signature_data_url=image, error=error)

    def get(self, request, pk):
        nomination = self.nomination(pk)
        consent = GuardianTripConsent.objects.filter(nomination=nomination).only("pk").first()
        if consent:
            return redirect("participants:trip_consent_detail", pk=consent.pk)
        return self.render(self.invitation_context(nomination))

    def post(self, request, pk):
        nomination = self.nomination(pk)
        if nomination.trip.status != EliteTrip.Status.APPROVED:
            return self.render(self.invitation_context(nomination, error="الرحلة مغلقة أو ملغاة؛ العرض تاريخي فقط ولا يقبل ردًا جديدًا."), status=400)
        if request.POST["action"] == "submit":
            services._single(request.POST, "confirm")
            services._single(request.POST, "review_token")
        attachment_revision = None
        resume_review = request.POST["action"] == "review" and bool(request.POST.get("attachment_resume_token"))
        form = services.consent_form(nomination.trip, request.POST, request.FILES,
                                     allow_reviewed_attachment=request.POST["action"] == "submit" or resume_review)
        valid = form.is_valid()
        if resume_review:
            try:
                ticket = signing.loads(services._single(request.POST, "attachment_resume_token"),
                    salt="participants.elite-trip.attachment-resume.v1", max_age=3600)
                if not form.attachment_bytes or not services.constant_time_compare(
                        services.digest(ticket), services.digest(self.attachment_resume_binding(nomination, form))):
                    raise signing.BadSignature
                attachment_revision = ticket.get("consent_revision", 0)
            except (signing.BadSignature, ValueError, TypeError, ValidationError):
                # Never mint a new recovery ticket from an untrusted resume.
                return self.render(self.invitation_context(nomination,
                    error="تعذر استعادة المرفق؛ اختر الملف مجددًا وراجع الاستمارة."), status=400)
        if not valid:
            return self.render(self.invitation_context(nomination, form=form,
                recover_attachment=request.POST["action"] != "submit", attachment_revision=attachment_revision), status=200)
        if request.POST["action"] == "submit":
            try:
                consent, _ = services.submit_consent(request.user, pk, request.POST, request.FILES)
            except ValidationError as error:
                # Expiry may require a new review, but only an authentic old
                # review of this exact payload may retain the file. Ignoring
                # age here cannot authorize final submission.
                recover = False
                recovery_revision = None
                try:
                    old_binding = signing.loads(services._single(request.POST, "review_token"), salt=services.REVIEW_SALT)
                    recover = services.constant_time_compare(services.digest(old_binding),
                        services.digest(services._review_binding(request.user, nomination, form)))
                    if recover:
                        recovery_revision = old_binding.get("consent_revision", 0)
                except (signing.BadSignature, ValueError, TypeError, ValidationError):
                    pass
                return self.render(self.invitation_context(self.nomination(pk), form=form,
                    error=_error_text(error), recover_attachment=recover, attachment_revision=recovery_revision), status=400)
            return redirect("participants:trip_consent_detail", pk=consent.pk)
        try:
            token = services.make_review_token(request.user, nomination, form, attachment_revision=attachment_revision)
        except ValidationError as error:
            return self.render(self.invitation_context(nomination, form=form, error=_error_text(error),
                recover_attachment=attachment_revision is None), status=400)
        values = {name: form.cleaned_data[name] for name in CONSENT_FIELDS}
        values["decision_label"] = dict(GuardianTripConsent.Decision.choices)[values["decision"]]
        values["guardian_relation_label"] = dict(GuardianTripConsent.Relation.choices)[values["guardian_relation"]]
        # The final payload consists ONLY of normalized reviewed values. The visible
        # review page is readonly and shows every value plus the normalized signature.
        normalized = {name: values[name] for name in CONSENT_FIELDS}
        attachment_data = form.cleaned_data.get("attachment_data", "")
        normalized["attachment_data"] = attachment_data
        confirmation_form = services.consent_form(nomination.trip, normalized, allow_reviewed_attachment=True)
        confirmation_form.is_valid()
        # File selection is only on the first page. Carry the bounded validated
        # bytes, not a file name or temporary public URL, through final review.
        confirmation_form.fields.pop("attachment", None)
        for field in confirmation_form.fields.values():
            field.widget = forms.HiddenInput()
        nomination, safe_trip, _ = services.student_safe_objects(nomination)
        return self.render(self.context(nomination.trip, review_page=True, nomination=nomination, trip=nomination.trip,
                                        trip_data=services.trip_data(nomination.trip), form=confirmation_form,
                                        review_values=values, signature_data_url=values["signature"], review_token=token,
                                        has_attachment=bool(attachment_data), attachment_data_url=attachment_data,
                                        attachment_mime=getattr(form, "attachment_mime", ""),
                                        attachment_size=len(getattr(form, "attachment_bytes", None) or b""),
                                        attachment_label=services.trip_data(nomination.trip).get("attachment_label", ""),
                                        student_name=nomination.student_name, group_name=nomination.group_name),
                           template="participants/elite_trips/consent_review.html")


class TripConsentDetailView(PrivateTripView):
    audience = "either"
    template_name = "participants/elite_trips/consent_detail.html"
    http_method_names = ["get", "head", "options"]

    def consent(self, pk):
        # Apply current actor scope BEFORE loading the consent or private blob.
        try:
            pk = services._id(pk)
        except ValidationError:
            raise Http404 from None
        return get_object_or_404(services.scoped_consents(self.request.user).select_related("nomination__trip").defer("attachment"), pk=pk)

    def get(self, request, pk):
        consent = self.consent(pk)
        context = services.consent_document_context(consent)
        context["can_reset_consent"] = (services.can_manage_elite_trips(request.user)
            and consent.nomination.is_selected and consent.nomination.frozen_member
            and consent.nomination.trip.status == EliteTrip.Status.APPROVED
            and consent.nomination.trip.approved_at is not None)
        if services.can_use_student_trips(request.user):
            nomination, trip, safe_consent = services.student_safe_objects(consent.nomination, consent)
            context.update(nomination=nomination, trip=trip, consent=safe_consent)
        return self.render(self.context(context["trip"], **context))


class TripConsentResetView(PrivateTripView):
    template_name = "participants/elite_trips/consent_reset.html"
    page_title = "مسح قرار ولي الأمر"
    actions = ("reset",)

    def reset_context(self, pk, *, error=""):
        try:
            pk = services._id(pk)
        except ValidationError:
            raise Http404 from None
        consent = get_object_or_404(services.scoped_consents(self.request.user).select_related("nomination__trip").only(
            "pk", "reference", "decision", "nomination_id", "nomination__id", "nomination__trip_id",
            "nomination__student_name", "nomination__is_selected", "nomination__frozen_member",
            "nomination__trip__id", "nomination__trip__title", "nomination__trip__status",
            "nomination__trip__approved_at", "nomination__trip__version", "nomination__trip__snapshot",
        ), pk=pk)
        nomination = consent.nomination
        trip = nomination.trip
        if not nomination.is_selected or not nomination.frozen_member or trip.status != EliteTrip.Status.APPROVED or trip.approved_at is None:
            raise ValidationError("مسح القرار متاح للمرشح الحالي في الرحلة المعتمدة المفتوحة فقط.")
        return self.context(trip, trip=trip, consent=consent, student_name=nomination.student_name,
                            decision_label=consent.get_decision_display(), version=trip.version, error=error)

    def get(self, request, pk):
        return self.render(self.reset_context(pk))

    def post(self, request, pk):
        try:
            if request.FILES:
                raise ValidationError("مسح القرار لا يقبل ملفات مرفقة أو بيانات رد جديد.")
            trip = services.reset_consent(request.user, pk, request.POST)
        except ValidationError as error:
            return self.render(self.reset_context(pk, error=_error_text(error)), status=400)
        messages.success(request, "تم مسح قرار ولي الأمر. عاد الطالب إلى بانتظار الرد، ويمكن إرسال استمارة جديدة من حسابه.")
        return redirect("participants:elite_trip_responses", pk=trip.pk)


class TripConsentPDFView(TripConsentDetailView):
    def get(self, request, pk):
        consent = self.consent(pk)  # Authorization always precedes import/render.
        try:
            from .elite_trip_pdf import render_consent_pdf
            body = render_consent_pdf(services.consent_document_context(consent))
        except Exception as error:
            _LOGGER.error("EliteTrip PDF unavailable (%s)", type(error).__name__)
            return HttpResponse("تعذر إنشاء ملف PDF الآن. حاول لاحقًا؛ الاستمارة المحفوظة لم تتغير.", status=503)
        response = HttpResponse(body, content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="trip-consent-{}.pdf"'.format(consent.reference)
        return response


class TripConsentAttachmentView(TripConsentDetailView):
    """The final binary SELECT repeats current actor/owner authorization."""
    def get(self, request, pk):
        from .elite_trip_attachments import MAX_OUTPUT_BYTES
        preview_values = request.GET.getlist("preview")
        if preview_values and preview_values != ["1"]:
            raise ValidationError("خيار المعاينة غير صالح؛ أعد فتح رابط المرفق من الاستمارة.")
        preview = bool(preview_values)
        try:
            pk = services._id(pk)
        except ValidationError:
            raise Http404 from None
        record = services.scoped_consents(request.user).filter(pk=pk).values(
            "attachment", "attachment_mime", "attachment_sha256", "reference",
        ).first()
        if record is None or not record["attachment"]:
            raise Http404
        body = bytes(record["attachment"])
        mime = record["attachment_mime"]
        if (mime not in ("image/jpeg", "image/png", "image/webp", "application/pdf")
                or len(body) > MAX_OUTPUT_BYTES
                or hashlib.sha256(body).hexdigest() != record["attachment_sha256"]):
            raise ValidationError("تعذر التحقق من سلامة المرفق المحفوظ؛ لم يتغير السجل.")
        extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}[mime]
        if preview and mime not in ("image/jpeg", "image/png", "image/webp"):
            raise ValidationError("المعاينة متاحة للصور فقط؛ يمكنك تنزيل مرفق PDF من الاستمارة.")
        response = HttpResponse(body, content_type=mime)
        disposition = "inline" if preview else "attachment"
        response["Content-Disposition"] = '{}; filename="trip-attachment-{}.{}"'.format(disposition, record["reference"], extension)
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response
