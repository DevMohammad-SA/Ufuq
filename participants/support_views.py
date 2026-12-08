"""Native Arabic support UI: GET/HEAD are read-only, images require fresh scope."""
import logging

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.debug import sensitive_post_parameters

from accounts.models import Role
from . import support as services
from .elite_trip_views import private_response
from .models import Group, SupportMessage, SupportTicket
from .support_forms import SupportReplyForm, SupportStatusForm, SupportTicketForm

_LOGGER = logging.getLogger(__name__)
_TICKET_FIELDS = (
    "pk", "subject", "status", "version", "created_at", "updated_at", "participant_id",
    "participant__id", "participant__user_id", "participant__group_id",
    "participant__user__id", "participant__user__full_name",
    "participant__group__id", "participant__group__name",
)
_MESSAGE_FIELDS = (
    "pk", "ticket_id", "author_id", "author_kind", "author_name", "body", "created_at",
    "image_size", "image_width", "image_height", "is_status_update", "status_from", "status_to", "author__id",
)


def _ticket_rows(user):
    return services.scoped_tickets(user).select_related(
        "participant__user", "participant__group").only(*_TICKET_FIELDS)


def _single(mapping, key, default=""):
    values = mapping.getlist(key)
    if len(values) > 1:
        raise ValidationError("لا تُكرر حقول البحث أو التصفية.")
    return values[0].strip() if values else default


class PrivateSupportView(View):
    http_method_names = ["get", "post", "head", "options"]
    student_only = False
    template_name = ""

    @method_decorator(sensitive_post_parameters("subject", "body", "image", "request_nonce"))
    def dispatch(self, request, *args, **kwargs):
        try:
            if not getattr(request.user, "is_authenticated", False):
                response = redirect_to_login(request.get_full_path(), reverse("accounts:login_participant"))
            else:
                actor = services._require_actor(services._fresh_user(request.user), student=self.student_only)
                request.user = actor
                if getattr(request, "student_simulation", False) and request.method not in ("GET", "HEAD"):
                    return private_response(HttpResponseNotAllowed(["GET", "HEAD"], "المحاكاة للعرض فقط؛ لم يُحفظ أي تغيير."))
                self.authorize_object(**kwargs)
                response = super().dispatch(request, *args, **kwargs)
        except PermissionDenied:
            response = HttpResponse("ليس لديك صلاحية الوصول إلى الدعم الفني أو تنفيذ هذا الإجراء.", status=403)
        except Http404:
            response = HttpResponse("التذكرة أو الصورة غير متاحة.", status=404)
        except ValidationError as error:
            response = HttpResponse(" ".join(error.messages), status=409 if isinstance(error, services.SupportConflict) else 400)
        except Exception as error:
            # Never log questions, filenames, images, POST bodies or exception text.
            _LOGGER.error("Support operation failed (%s)", type(error).__name__)
            response = HttpResponse("تعذر إتمام الطلب الآن. لم يُؤكد الحفظ؛ أعد المحاولة لاحقًا.", status=500)
        return private_response(response)

    def authorize_object(self, **kwargs):
        return None

    @property
    def is_staff_actor(self):
        return self.request.user.role in (Role.GENERAL_SUPERVISOR, Role.GROUP_SUPERVISOR, Role.LIMITED_SUPERVISOR)

    def context(self, **kwargs):
        from .views import build_navbar
        return {"page_title": "الدعم الفني", "navbar_items": build_navbar(self.request.user, "support"),
                "is_support_staff": self.is_staff_actor,
                "support_read_only": bool(getattr(self.request, "student_simulation", False)), **kwargs}

    def render(self, context, status=200):
        return render(self.request, self.template_name, context, status=status)


class SupportTicketListView(PrivateSupportView):
    http_method_names = ["get", "head", "options"]
    template_name = "participants/support/list.html"

    def get(self, request):
        rows = _ticket_rows(request.user)
        status = _single(request.GET, "status")
        group = _single(request.GET, "group")
        search = _single(request.GET, "q")
        page_number = _single(request.GET, "page", "1")
        if status and status not in SupportTicket.Status.values:
            raise ValidationError("حالة التصفية غير صالحة.")
        if len(search) > 100:
            raise ValidationError("البحث لا يتجاوز 100 حرف.")
        if not page_number.isascii() or not page_number.isdecimal() or len(page_number) > 10 or int(page_number) < 1:
            raise ValidationError("رقم الصفحة غير صالح.")
        groups = Group.objects.none()
        if self.is_staff_actor:
            groups = Group.objects.order_by("name", "pk").only("pk", "name")
            if request.user.role == Role.GROUP_SUPERVISOR:
                groups = groups.filter(supervisor__pk=request.user.pk)
            if group:
                group_id = services._positive_id(group)
                if not groups.filter(pk=group_id).exists():
                    raise Http404
                rows = rows.filter(participant__group_id=group_id)
        elif group:
            raise ValidationError("تصفية البيئات متاحة لفريق الدعم فقط.")
        if status:
            rows = rows.filter(status=status)
        if search:
            query = Q(subject__icontains=search)
            if self.is_staff_actor:
                query |= Q(participant__user__full_name__icontains=search)
            code = search.lstrip("#")
            if code.isascii() and code.isdecimal() and len(code) < 19:
                query |= Q(pk=int(code))
            rows = rows.filter(query)
        page = Paginator(rows, 20).get_page(page_number)
        params = request.GET.copy()
        params.pop("page", None)
        return self.render(self.context(tickets=page, groups=groups, status_choices=SupportTicket.Status.choices,
            filters={"status": status, "group": group, "q": search}, querystring=params.urlencode()))


class SupportTicketNewView(PrivateSupportView):
    student_only = True
    template_name = "participants/support/new.html"

    def get(self, request):
        return self.render(self.context(form=SupportTicketForm()))

    def post(self, request):
        form = SupportTicketForm(request.POST, request.FILES)
        try:
            ticket, created = services.create_ticket(request.user, request.POST, request.FILES, form=form)
        except services.SupportFormInvalid:
            return self.render(self.context(form=form), status=400)
        except ValidationError as error:
            form.add_error(None, error)
            return self.render(self.context(form=form), status=400)
        messages.success(request, "تم حفظ تذكرتك وإتاحتها للمشرف العام ومشرفي بيئتك الحالية." if created else "هذا الطلب محفوظ بالفعل؛ لم تُنشأ تذكرة أخرى.")
        return redirect("participants:support_detail", pk=ticket.pk)


class SupportTicketDetailView(PrivateSupportView):
    template_name = "participants/support/detail.html"

    def authorize_object(self, **kwargs):
        self.ticket = self.get_ticket(kwargs.get("pk"))

    def get_ticket(self, pk):
        ticket = _ticket_rows(self.request.user).filter(pk=services._positive_id(pk)).first()
        if ticket is None:
            raise Http404
        return ticket

    def detail_context(self, *, reply_form=None, status_form=None, error=""):
        # Reapply scope before rendering errors after a wait or failed mutation.
        ticket = self.get_ticket(self.ticket.pk)
        page_number = _single(self.request.GET, "page", "1")
        if not page_number.isascii() or not page_number.isdecimal() or len(page_number) > 10 or int(page_number) < 1:
            raise ValidationError("رقم صفحة المحادثة غير صالح.")
        thread = SupportMessage.objects.filter(ticket_id=ticket.pk,
            ticket__in=services.scoped_tickets(self.request.user)).select_related("author").only(*_MESSAGE_FIELDS).defer("image")
        page = Paginator(thread, 20).get_page(page_number)
        initial = {"version": ticket.version}
        reply_form = reply_form if reply_form is not None else SupportReplyForm(
            staff=self.is_staff_actor, initial=initial, auto_id="id_support_reply_%s")
        status_form = status_form if status_form is not None else SupportStatusForm(
            initial={**initial, "status": ticket.status}, auto_id="id_support_status_%s")
        return self.context(ticket=ticket, thread=page, reply_form=reply_form, status_form=status_form, error=error)

    def get(self, request, pk):
        return self.render(self.detail_context())

    def post(self, request, pk):
        # Scope was checked by authorize_object before inspecting actions/files.
        action = _single(request.POST, "action")
        if action == "status" and not self.is_staff_actor:
            raise PermissionDenied
        if action not in ("reply", "status"):
            raise ValidationError("الإجراء المطلوب غير صالح.")
        form = SupportStatusForm(request.POST, request.FILES, auto_id="id_support_status_%s") if action == "status" else SupportReplyForm(
            request.POST, request.FILES, staff=self.is_staff_actor, auto_id="id_support_reply_%s")
        form_kwargs = {"status_form" if action == "status" else "reply_form": form}
        try:
            ticket, message, created = services.mutate_ticket(request.user, pk, request.POST, request.FILES, form=form)
        except services.SupportFormInvalid:
            return self.render(self.detail_context(**form_kwargs), status=400)
        except ValidationError as error:
            form.add_error(None, error)
            return self.render(self.detail_context(**form_kwargs), status=409 if isinstance(error, services.SupportConflict) else 400)
        messages.success(request, "تم حفظ تحديث الحالة." if action == "status" and created else
                         "تم حفظ ردك." if created else "هذا الطلب محفوظ بالفعل؛ لم يتكرر الرد أو تحديث الحالة.")
        return redirect("participants:support_detail", pk=ticket.pk)


class SupportTicketImageView(PrivateSupportView):
    http_method_names = ["get", "head", "options"]

    def authorize_object(self, **kwargs):
        ticket_pk = services._positive_id(kwargs.get("ticket_pk"))
        message_pk = services._positive_id(kwargs.get("message_pk"))
        # Identity-only SELECT; denies IDOR before requesting BinaryField contents.
        self.message_pk = SupportMessage.objects.filter(pk=message_pk, ticket_id=ticket_pk,
            ticket__in=services.scoped_tickets(self.request.user), image_size__gt=0).values_list("pk", flat=True).first()
        if self.message_pk is None:
            raise Http404
        self.ticket_pk = ticket_pk

    def get(self, request, ticket_pk, message_pk):
        image = SupportMessage.objects.filter(pk=self.message_pk, ticket_id=self.ticket_pk,
            ticket__in=services.scoped_tickets(request.user), image_size__gt=0).values_list("image", flat=True).first()
        if not image:
            raise Http404
        response = HttpResponse(bytes(image), content_type="image/png")
        response["Content-Disposition"] = 'inline; filename="support-image.png"'
        response["X-Frame-Options"] = "SAMEORIGIN"
        response["Cross-Origin-Resource-Policy"] = "same-origin"
        return response
