"""Memory-only regressions for bounded PDF parsing and context-local limits.

The hand-written PDF 1.5 fixture has a real xref stream and one unused compressed
object. Strict pypdf parsing proves the rejected inputs are valid PDFs, rather
than corrupt files which happen to raise the same public ValidationError.
"""
import io
import struct
import zlib
from contextvars import copy_context
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from pypdf import PdfReader, apply_configuration, get_configuration
from pypdf.generic import ArrayObject, IndirectObject

from . import elite_trip_attachments as attachments


def scalar_array(count):
    return b"[" + b"0 " * count + b"]"


def compressed_object_pdf(value, *, decoded_stream_length=None):
    """Build a one-page PDF with object 5 compressed inside object stream 4.

    The object-stream index is exactly ``5 0 `` (N=1, First=4). Object 5 is
    deliberately unreachable from the catalog, but authoritative in the xref.
    Optional trailing whitespace grows the decoded stream without corrupting
    either the contained object or its index.
    """
    decoded = b"5 0 " + value
    if decoded_stream_length is not None:
        if decoded_stream_length < len(decoded):
            raise ValueError("Decoded stream length is smaller than its object")
        decoded = decoded.ljust(decoded_stream_length, b" ")
    encoded = zlib.compress(decoded)
    body = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}

    def add_object(number, contents):
        offsets[number] = len(body)
        body.extend(f"{number} 0 obj\n".encode("ascii"))
        body.extend(contents)
        body.extend(b"\nendobj\n")

    add_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    add_object(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    add_object(3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400] >>")
    add_object(4, (
        b"<< /Type /ObjStm /N 1 /First 4 /Filter /FlateDecode /Length "
        + str(len(encoded)).encode("ascii") + b" >>\nstream\n"
        + encoded + b"\nendstream"
    ))

    xref_offset = len(body)
    entries = [struct.pack(">BIH", 0, 0, 65535)]
    entries.extend(struct.pack(">BIH", 1, offsets[number], 0) for number in range(1, 5))
    entries.append(struct.pack(">BIH", 2, 4, 0))
    entries.append(struct.pack(">BIH", 1, xref_offset, 0))
    xref = zlib.compress(b"".join(entries))
    add_object(6, (
        b"<< /Type /XRef /Size 7 /Root 1 0 R /W [1 4 2] /Index [0 7] "
        b"/Filter /FlateDecode /Length " + str(len(xref)).encode("ascii")
        + b" >>\nstream\n" + xref + b"\nendstream"
    ))
    body.extend(b"startxref\n" + str(xref_offset).encode("ascii") + b"\n%%EOF\n")
    return bytes(body)


class EliteTripPDFLimitsTests(SimpleTestCase):
    def assert_valid_compressed_pdf(self, body, *, decoded_stream_length=None):
        self.assertLess(len(body), attachments.MAX_OUTPUT_BYTES)
        with self.assertNoLogs("pypdf", level="WARNING"):
            reader = PdfReader(io.BytesIO(body), strict=True)
            self.assertFalse(reader.is_encrypted)
            self.assertEqual(reader.xref_objStm, {5: (4, 0)})
            self.assertEqual(reader.trailer["/Root"]["/Type"], "/Catalog")
            self.assertEqual(len(reader.pages), 1)
            self.assertEqual(tuple(reader.pages[0].mediabox), (0, 0, 300, 400))
            stream = reader.get_object(IndirectObject(4, 0, reader))
            self.assertEqual((stream["/N"], stream["/First"]), (1, 4))
            if decoded_stream_length is not None:
                self.assertEqual(len(stream.get_data()), decoded_stream_length)
            value = reader.get_object(IndirectObject(5, 0, reader))
            self.assertIsInstance(value, ArrayObject)
        return value

    def assert_rejected_by_both_entry_points(self, body):
        reviewed = attachments.attachment_data_url(body, "application/pdf")
        for name, operation, value in (
            ("upload", attachments.normalize_attachment, body),
            ("reviewed", attachments.decode_attachment_data, reviewed),
        ):
            with self.subTest(entry_point=name):
                with self.assertRaises(ValidationError):
                    operation(value)

    def test_small_valid_unused_compressed_array_preserves_exact_pdf(self):
        body = compressed_object_pdf(scalar_array(10))
        value = self.assert_valid_compressed_pdf(body)
        self.assertEqual(list(value), [0] * 10)
        for normalized in (
            attachments.normalize_attachment(body),
            attachments.decode_attachment_data(
                attachments.attachment_data_url(body, "application/pdf")
            ),
        ):
            self.assertEqual(normalized.body, body)
            self.assertEqual(normalized.mime, "application/pdf")

    def test_valid_unused_compressed_array_with_25000_scalars_is_rejected(self):
        body = compressed_object_pdf(scalar_array(25_000))
        value = self.assert_valid_compressed_pdf(body)
        self.assertEqual(len(value), 25_000)
        self.assertTrue(all(item == 0 for item in value))
        self.assert_rejected_by_both_entry_points(body)

    def test_valid_compressed_stream_over_eight_mib_is_rejected(self):
        decoded_length = attachments.MAX_PDF_DECODED_BYTES + 1
        body = compressed_object_pdf(scalar_array(10), decoded_stream_length=decoded_length)
        value = self.assert_valid_compressed_pdf(body, decoded_stream_length=decoded_length)
        self.assertEqual(list(value), [0] * 10)
        self.assert_rejected_by_both_entry_points(body)

    def test_many_small_arrays_exceed_aggregate_node_budget(self):
        # Every individual array is below 20k; together they contain 25k scalars
        # plus 26 arrays, below the parser's 40k work limit but over the walk's
        # 20k node budget. Counting only containers would wrongly accept this.
        body = compressed_object_pdf(b"[" + (scalar_array(1000) + b" ") * 25 + b"]")
        with apply_configuration(
            array_maximum_element_count=attachments.MAX_PDF_OBJECTS,
            stream_parsing_work_maximum_count=2 * attachments.MAX_PDF_OBJECTS,
        ):
            value = self.assert_valid_compressed_pdf(body)
        self.assertEqual(len(value), 25)
        self.assertTrue(all(isinstance(child, ArrayObject) and len(child) == 1000 for child in value))
        self.assertGreater(1 + len(value) + sum(map(len, value)), attachments.MAX_PDF_OBJECTS)
        self.assert_rejected_by_both_entry_points(body)

    def test_configuration_restored_after_success(self):
        previous = get_configuration()
        with apply_configuration(
            array_maximum_element_count=31_337,
            stream_filters_maximum_length=7,
            zlib_maximum_output_length=9 * 1024 * 1024,
        ) as caller_configuration:
            body = compressed_object_pdf(scalar_array(10))
            self.assertEqual(attachments.normalize_attachment(body).body, body)
            self.assertIs(get_configuration(), caller_configuration)
        self.assertIs(get_configuration(), previous)

    def test_configuration_restored_after_rejection(self):
        previous = get_configuration()
        with apply_configuration(
            array_maximum_element_count=31_337,
            stream_filters_maximum_length=7,
            zlib_maximum_output_length=9 * 1024 * 1024,
        ) as caller_configuration:
            for body in (
                compressed_object_pdf(scalar_array(25_000)),
                compressed_object_pdf(
                    scalar_array(10),
                    decoded_stream_length=attachments.MAX_PDF_DECODED_BYTES + 1,
                ),
            ):
                with self.subTest(compressed_size=len(body)):
                    self.assert_rejected_by_both_entry_points(body)
                    self.assertIs(get_configuration(), caller_configuration)
                    # The caller can still read the same valid fixture under
                    # its own looser limits after the normalizer rejects it.
                    self.assert_valid_compressed_pdf(body)
        self.assertIs(get_configuration(), previous)

    def test_limits_active_before_reader_creation_and_not_process_global(self):
        benign = compressed_object_pdf(scalar_array(10))
        oversized_array = compressed_object_pdf(scalar_array(25_000))
        previous = get_configuration()
        observations = []
        with apply_configuration(array_maximum_element_count=31_337) as caller_configuration:
            independent_context = copy_context()

            def observe_and_read(*args, **kwargs):
                current = get_configuration()
                observations.append(current)
                expected = {
                    "maximum_declared_stream_length": attachments.MAX_PDF_DECODED_BYTES,
                    "array_based_stream_maximum_output_length": attachments.MAX_PDF_DECODED_BYTES,
                    "array_maximum_element_count": attachments.MAX_PDF_OBJECTS,
                    "dictionary_maximum_element_count": attachments.MAX_PDF_OBJECTS,
                    "zlib_maximum_output_length": attachments.MAX_PDF_DECODED_BYTES,
                    "lzw_maximum_output_length": attachments.MAX_PDF_DECODED_BYTES,
                    "run_length_maximum_output_length": attachments.MAX_PDF_DECODED_BYTES,
                    "brotli_maximum_output_length": attachments.MAX_PDF_DECODED_BYTES,
                    "jbig2_maximum_output_length": attachments.MAX_PDF_DECODED_BYTES,
                    "image_maximum_buffer_size": attachments.MAX_PDF_DECODED_BYTES,
                    "stream_decoding_work_maximum_length": 2 * attachments.MAX_PDF_DECODED_BYTES,
                    "stream_parsing_work_maximum_count": 2 * attachments.MAX_PDF_OBJECTS,
                    "stream_filters_maximum_length": 4,
                    "page_tree_maximum_entries": attachments.MAX_PDF_OBJECTS,
                    "page_tree_maximum_depth": attachments.MAX_PDF_DEPTH,
                    "page_tree_maximum_page_entries": attachments.MAX_PDF_OBJECTS,
                }
                self.assertIsNot(current, caller_configuration)
                for name, value in expected.items():
                    self.assertEqual(getattr(current, name), value, name)
                self.assertIs(independent_context.run(get_configuration), caller_configuration)
                # While validation limits are active here, another context can
                # still parse an array which those limits deliberately reject.
                external = independent_context.run(self.assert_valid_compressed_pdf, oversized_array)
                self.assertEqual(len(external), 25_000)
                return PdfReader(*args, **kwargs)

            # Observe construction only; parsing and validation use the real
            # reader, real compressed bytes, and the real configuration API.
            with mock.patch.object(attachments, "PdfReader", side_effect=observe_and_read):
                self.assertEqual(attachments.normalize_attachment(benign).body, benign)
            self.assertEqual(len(observations), 1)
            self.assertIs(get_configuration(), caller_configuration)
        self.assertIs(get_configuration(), previous)
