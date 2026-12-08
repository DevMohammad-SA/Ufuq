"""Private support authorization and atomic append-only mutations.

A transfer immediately changes the environment supervisor audience: no group
snapshot, cached reverse relation or client environment. LIMITED support grants
are explicit and checked again in final content SQL and locked mutations.
Every mutation locks current User (NO KEY UPDATE), owner Participant, Ticket,
then the current assignment row before validating/decoding the request image.
"""
import hashlib
import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists
from django.http import Http404

from accounts.models import Role, User
from .models import Group, Participant, SupportMessage, SupportTicket, SupervisorCapability
from .support_forms import SupportReplyForm, SupportStatusForm, SupportTicketForm

ACTIVE_STATUSES = (SupportTicket.Status.OPEN, SupportTicket.Status.IN_PROGRESS)
ACTOR_FIELDS = ("pk", "role", "is_active", "is_staff", "is_superuser", "full_name")


class SupportConflict(ValidationError):
    """HTTP 409; entered text must remain visible and no mutation may occur."""


class SupportFormInvalid(ValidationError):
    def __init__(self, form):
        self.form = form
        super().__init__("تحقق من الحقول أدناه؛ لم يُحفظ الطلب.")


def _fresh_user(user, *, lock=False):
    if not getattr(user, "is_authenticated", False) or not getattr(user, "pk", None):
        return None
    rows = User.objects.only(*ACTOR_FIELDS)
    if lock:
        rows = rows.select_for_update(no_key=True, of=("self",))
    return rows.filter(pk=user.pk).first()


def _ordinary_student(actor):
    return bool(actor and actor.is_active and actor.role == Role.PARTICIPANT
                and not actor.is_staff and not actor.is_superuser)


def _has_support_grant(actor):
    return bool(actor and actor.is_active and actor.role == Role.LIMITED_SUPERVISOR
                and SupervisorCapability.objects.filter(
                    supervisor_id=actor.pk, manage_support_tickets=True).exists())


def _require_actor(actor, *, student=False):
    allowed = (_ordinary_student(actor) if student else bool(actor and actor.is_active and (
        _ordinary_student(actor) or actor.role in (Role.GENERAL_SUPERVISOR, Role.GROUP_SUPERVISOR)
        or _has_support_grant(actor))))
    if not allowed:
        raise PermissionDenied
    if actor.role == Role.PARTICIPANT and not Participant.objects.filter(user_id=actor.pk).exists():
        raise PermissionDenied
    return actor


def can_access_support(user):
    actor = _fresh_user(user)
    try:
        _require_actor(actor)
    except PermissionDenied:
        return False
    return True


def _scoped_tickets(actor):
    """Never consumes prefetched Group relations; scope is part of the SQL query.

    The actor EXISTS guard also detects revocation between a fresh actor lookup
    and query evaluation, including the final binary-image SELECT.
    """
    if not actor:
        return SupportTicket.objects.none()
    current = User.objects.filter(pk=actor.pk, is_active=True, role=actor.role)
    rows = SupportTicket.objects.filter(Exists(current))
    if _ordinary_student(actor):
        current = current.filter(is_staff=False, is_superuser=False)
        return rows.filter(Exists(current), participant__user_id=actor.pk)
    if actor.is_active and actor.role == Role.GENERAL_SUPERVISOR:
        return rows
    if actor.is_active and actor.role == Role.LIMITED_SUPERVISOR:
        return rows.filter(Exists(current.filter(limited_capabilities__manage_support_tickets=True)))
    if actor.is_active and actor.role == Role.GROUP_SUPERVISOR:
        return rows.filter(participant__group_id__in=Group.objects.filter(
            supervisor__pk=actor.pk).values("pk"))
    return rows.none()


def scoped_tickets(user):
    actor = _require_actor(_fresh_user(user))
    return _scoped_tickets(actor)


def support_nav_state(user):
    """Two cheap current queries (+profile existence for ordinary students).

    Count denotes open/in-progress tickets, NOT unread messages or a push promise.
    """
    actor = _fresh_user(user)
    try:
        _require_actor(actor)
    except PermissionDenied:
        return {"enabled": False, "count": 0}
    return {"enabled": True, "count": _scoped_tickets(actor).filter(status__in=ACTIVE_STATUSES).count()}


def _positive_id(value):
    try:
        text = str(value)
        if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2**63:
            raise ValueError
        return int(text)
    except (TypeError, ValueError):
        raise Http404 from None


def _lock_owner_scope(actor, owner):
    if actor.role == Role.PARTICIPANT:
        if owner.user_id != actor.pk or not _ordinary_student(actor):
            raise Http404
    elif actor.role == Role.GROUP_SUPERVISOR:
        # Lock the EXISTING M2M assignment row: concurrent deletion/reassignment
        # must wait until this support transaction finishes. A missing row denies.
        assignments = Group.supervisor.through.objects.select_for_update(of=("self",)).filter(
            group_id=owner.group_id, user_id=actor.pk)
        if not list(assignments.values_list("pk", flat=True)):
            raise Http404
    elif actor.role == Role.LIMITED_SUPERVISOR:
        if not _has_support_grant(actor):
            raise PermissionDenied
    elif actor.role != Role.GENERAL_SUPERVISOR:
        raise PermissionDenied


def _locked_ticket(actor, pk):
    pk = _positive_id(pk)
    # Only a scoped identity lookup precedes locks; never load private bytes.
    owner_id = _scoped_tickets(actor).filter(pk=pk).values_list("participant_id", flat=True).first()
    if owner_id is None:
        raise Http404
    owner = Participant.objects.select_for_update(of=("self",)).filter(pk=owner_id).first()
    if owner is None:
        raise Http404
    ticket = SupportTicket.objects.select_for_update(of=("self",)).filter(pk=pk, participant_id=owner.pk).first()
    if ticket is None:
        raise Http404
    _lock_owner_scope(actor, owner)
    # Participant is locked, so transfer cannot change the group under our check.
    return ticket, owner


def _payload_hash(action, values, *, ticket_id=None):
    image = values.get("image")
    payload = {"action": action, "ticket_id": ticket_id,
               "subject": values.get("subject", ""), "body": values.get("body", ""),
               "status": values.get("status", ""),
               "image_sha256": image.source_sha256 if image else ""}
    # Version IS part of a request payload. Exact retries bypass a now-stale
    # version, but reusing the nonce with a changed expected version is tampering.
    if "version" in values:
        payload["version"] = values["version"]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _message_values(actor, values, *, ticket, payload_hash, status_from="", status_to="", status_only=False):
    image = values.get("image")
    return {"ticket": ticket, "author": actor,
            "author_kind": SupportMessage.AuthorKind.STUDENT if actor.role == Role.PARTICIPANT else SupportMessage.AuthorKind.STAFF,
            "author_name": actor.full_name[:100], "body": values.get("body", ""),
            "image": image.data if image else None, "image_size": len(image.data) if image else 0,
            "image_width": image.width if image else 0, "image_height": image.height if image else 0,
            "is_status_update": status_only, "status_from": status_from, "status_to": status_to,
            "request_nonce": values["request_nonce"], "payload_sha256": payload_hash}


def _validate(form):
    if not form.is_valid():
        raise SupportFormInvalid(form)
    return form.cleaned_data


def _check_ticket_duplicate(nonce, digest, actor, owner):
    previous = SupportTicket.objects.filter(request_nonce=nonce).only(
        "pk", "participant_id", "payload_sha256").first()
    if previous is None:
        return None
    if previous.participant_id != owner.pk or previous.payload_sha256 != digest:
        raise ValidationError("معرّف الطلب مستخدم لطلب آخر. افتح النموذج من جديد دون إعادة استخدام المعرّف.")
    # Current owner/scope has ALREADY been checked under locks.
    if not _scoped_tickets(actor).filter(pk=previous.pk).exists():
        raise Http404
    return SupportTicket.objects.get(pk=previous.pk)


def create_ticket(user, data, files=None, *, form=None):
    """Return (ticket, created); authorization/owner lock precede image decoding."""
    with transaction.atomic():
        actor = _require_actor(_fresh_user(user, lock=True), student=True)
        owner = Participant.objects.select_for_update(of=("self",)).filter(user_id=actor.pk).first()
        if owner is None:
            raise PermissionDenied
        _lock_owner_scope(actor, owner)
        form = form if form is not None else SupportTicketForm(data, files)
        values = _validate(form)
        digest = _payload_hash("create", values)
        previous = _check_ticket_duplicate(values["request_nonce"], digest, actor, owner)
        if previous:
            return previous, False
        try:
            # Savepoint permits a generic safe collision response without leaving
            # the outer transaction broken. Initial question and ticket are atomic.
            with transaction.atomic():
                ticket = SupportTicket.objects.create(participant=owner, subject=values["subject"],
                    request_nonce=values["request_nonce"], payload_sha256=digest)
                SupportMessage.objects.create(**_message_values(actor, values, ticket=ticket, payload_hash=digest))
        except IntegrityError:
            previous = _check_ticket_duplicate(values["request_nonce"], digest, actor, owner)
            if previous is not None:
                return previous, False
            raise ValidationError("تعذر حفظ معرّف الطلب؛ افتح النموذج من جديد.") from None
        return ticket, True


def mutate_ticket(user, pk, data, files=None, *, form=None):
    """Return (ticket, message, created) for a reply or explicit staff status audit."""
    with transaction.atomic():
        actor = _require_actor(_fresh_user(user, lock=True))
        ticket, owner = _locked_ticket(actor, pk)
        actions = data.getlist("action") if hasattr(data, "getlist") else [data.get("action")]
        if len(actions) != 1 or actions[0] not in ("reply", "status"):
            raise ValidationError("الإجراء المطلوب غير صالح.")
        action = actions[0]
        staff = actor.role != Role.PARTICIPANT
        if action == "status" and not staff:
            raise PermissionDenied
        if form is None:
            form = SupportStatusForm(data, files) if action == "status" else SupportReplyForm(data, files, staff=staff)
        values = _validate(form)
        digest = _payload_hash(action, values, ticket_id=ticket.pk)
        # Global nonce lookup loads identity/hash ONLY. Never disclose another
        # ticket or author, and never check stale version before an exact retry.
        previous = SupportMessage.objects.filter(request_nonce=values["request_nonce"]).only(
            "pk", "ticket_id", "author_id", "payload_sha256").first()
        if previous is not None:
            if previous.ticket_id != ticket.pk or previous.author_id != actor.pk or previous.payload_sha256 != digest:
                raise ValidationError("معرّف الطلب مستخدم لطلب آخر. افتح النموذج من جديد دون إعادة استخدام المعرّف.")
            return ticket, previous, False
        if values["version"] != ticket.version:
            raise SupportConflict("وصل رد أو تغيّرت الحالة منذ فتح النموذج. راجع المحادثة وحدّث الصفحة قبل إعادة إرسال نصك.")
        old_status = ticket.status
        new_status = values.get("status") or old_status
        if not staff and old_status == SupportTicket.Status.CLOSED:
            new_status = SupportTicket.Status.OPEN
        try:
            with transaction.atomic():
                message = SupportMessage.objects.create(**_message_values(actor, values, ticket=ticket,
                    payload_hash=digest, status_from=old_status if new_status != old_status or action == "status" else "",
                    status_to=new_status if new_status != old_status or action == "status" else "", status_only=action == "status"))
                ticket.status = new_status
                ticket.version += 1
                ticket.save(update_fields=["status", "version", "updated_at"])
        except IntegrityError:
            raise ValidationError("معرّف الطلب مستخدم لطلب آخر؛ لم يُحفظ هذا الرد.") from None
        return ticket, message, True
