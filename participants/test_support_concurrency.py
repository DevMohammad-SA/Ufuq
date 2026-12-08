"""Private support row-lock tests, local synthetic PostgreSQL only."""
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Barrier, Event
from unittest import skipUnless

from django.db import close_old_connections, connection, transaction
from django.http import Http404
from django.test import TransactionTestCase

from .models import Participant, SupportMessage, SupportTicket
from .support import SupportConflict, create_ticket, mutate_ticket
from .test_elite_trip_consents import EliteTripFixtureMixin


@skipUnless(connection.vendor == "postgresql", "Requires real PostgreSQL row locks")
class SupportConcurrencyTests(EliteTripFixtureMixin, TransactionTestCase):
    def setUp(self):
        self.seed(roster_size=1)
        self.initial_balances = list(Participant.objects.order_by("pk").values_list(
            "pk", "points", "miles", "purchase_points"))

    def worker(self, operation):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '4s'")
                cursor.execute("SET statement_timeout = '12s'")
            return operation()
        finally:
            connection.close()

    def question(self):
        return {"subject": "سؤال تزامن مصطنع", "body": "نص مصطنع",
                "request_nonce": str(uuid.uuid4())}

    def reply(self, ticket):
        return {"action": "reply", "body": "رد تزامن مصطنع", "version": str(ticket.version),
                "request_nonce": str(uuid.uuid4())}

    def balances_unchanged(self):
        self.assertEqual(list(Participant.objects.order_by("pk").values_list(
            "pk", "points", "miles", "purchase_points")), self.initial_balances)

    def test_identical_parallel_create_has_one_question_and_ticket(self):
        both = Barrier(2)
        data = self.question()

        def send():
            both.wait(timeout=8)
            ticket, created = create_ticket(self.a[0].user, data.copy())
            return ticket.pk, created

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.worker, send) for _ in range(2)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(len({pk for pk, _ in results}), 1)
        self.assertEqual(sorted(created for _, created in results), [False, True])
        self.assertEqual(SupportTicket.objects.count(), 1)
        self.assertEqual(SupportMessage.objects.count(), 1)
        self.balances_unchanged()

    def test_parallel_distinct_replies_to_one_version_save_only_one(self):
        ticket, _ = create_ticket(self.a[0].user, self.question())
        both = Barrier(2)

        def send(actor, data):
            both.wait(timeout=8)
            try:
                mutate_ticket(actor, ticket.pk, data)
                return "saved"
            except SupportConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.worker, lambda actor=actor, data=self.reply(ticket): send(actor, data))
                       for actor in (self.general, self.general2)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(results), ["conflict", "saved"])
        ticket.refresh_from_db()
        self.assertEqual(ticket.version, 2)
        self.assertEqual(ticket.messages.count(), 2)
        self.balances_unchanged()

    def test_transfer_committed_while_reply_waits_denies_old_environment(self):
        ticket, _ = create_ticket(self.a[0].user, self.question())
        attempting_owner_lock = Event()

        def mark(execute, sql, params, many, context):
            if '"participants_participant"' in sql and "FOR UPDATE" in sql:
                attempting_owner_lock.set()
            return execute(sql, params, many, context)

        def send():
            with connection.execute_wrapper(mark):
                try:
                    mutate_ticket(self.group_supervisor, ticket.pk, self.reply(ticket))
                    return "saved"
                except Http404:
                    return "denied"

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                owner = Participant.objects.select_for_update().get(pk=self.a[0].pk)
                future = pool.submit(self.worker, send)
                self.assertTrue(attempting_owner_lock.wait(timeout=8))
                with self.assertRaises(TimeoutError):
                    future.result(timeout=0.2)
                owner.group = self.group_b
                owner.save(update_fields=["group"])
            self.assertEqual(future.result(timeout=20), "denied")
        ticket.refresh_from_db()
        self.assertEqual(ticket.version, 1)
        self.assertEqual(ticket.messages.count(), 1)
        self.balances_unchanged()
