import io
import unittest
import zipfile
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

from voxdesk import knowledge
from voxdesk.database import open_database

DOCX_XML = (b'<?xml version="1.0"?>'
            b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            b'<w:body><w:p><w:r><w:t>Teeth cleaning costs 1500 rupees.</w:t></w:r></w:p>'
            b'<w:p><w:r><w:t>Please arrive ten minutes early.</w:t></w:r></w:p></w:body></w:document>')


def make_docx() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('word/document.xml', DOCX_XML)
    return buffer.getvalue()


def make_pdf() -> bytes:
    stream = zlib.compress(b'BT /F1 12 Tf (Dental checkup costs 500 rupees.) Tj '
                           b'[(Emergency cases) ( go to the hospital.)] TJ ET')
    return (b'%PDF-1.4\n1 0 obj\n<< /Length ' + str(len(stream)).encode() +
            b' /Filter /FlateDecode >>\nstream\n' + stream + b'\nendstream\nendobj\ntrailer\n%%EOF\n')


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'clinic.sqlite3'
        self.connection = self.enterContext(open_database(self.path, initialize=True))

    def test_three_formats_index_and_answer_queries_with_sources(self):
        demo = Path(__file__).resolve().parents[1] / 'demo' / 'clinic-info.txt'
        hindi = '\u0939\u092e \u0938\u094b\u092e\u0935\u093e\u0930 \u0938\u0947 \u0936\u0928\u093f\u0935\u093e\u0930 \u0916\u0941\u0932\u0947 \u0939\u0948\u0902\u0964 \u0930\u0935\u093f\u0935\u093e\u0930 \u0915\u094b \u092c\u0902\u0926\u0964'
        knowledge.add_document(self.connection, 'clinic-info.txt', demo.read_bytes())
        knowledge.add_document(self.connection, 'hindi-hours.txt', hindi.encode('utf-8'))
        knowledge.add_document(self.connection, 'prices.docx', make_docx())
        knowledge.add_document(self.connection, 'treatments.pdf', make_pdf())
        self.assertEqual(len(knowledge.list_documents(self.connection)), 4)
        hours = knowledge.search(self.connection, 'What are your business hours?')
        self.assertEqual({row['document'] for row in hours}, {'clinic-info.txt'})
        self.assertTrue(any('Monday to Saturday' in row['content'] for row in hours))
        self.assertIn('1500', knowledge.search(self.connection, 'teeth cleaning price')[0]['content'])
        self.assertIn('500', knowledge.search(self.connection, 'dental checkup cost')[0]['content'])
        devanagari = knowledge.search(self.connection, '\u0930\u0935\u093f\u0935\u093e\u0930')
        self.assertEqual(devanagari[0]['document'], 'hindi-hours.txt')
        self.assertEqual(knowledge.search(self.connection, 'quantum blockchain parking'), [])

    def test_replace_delete_and_reindex_keep_the_index_consistent(self):
        knowledge.add_document(self.connection, 'policy.txt', b'Cancellation is free up to 4 hours before.')
        knowledge.add_document(self.connection, 'policy.txt', b'Cancellation now needs 24 hours notice.')
        self.assertEqual(len(knowledge.list_documents(self.connection)), 1)
        self.assertIn('24 hours', knowledge.search(self.connection, 'cancellation notice')[0]['content'])
        result = knowledge.reindex(self.connection)
        self.assertEqual(result['documents'], 1)
        self.assertIn('24 hours', knowledge.search(self.connection, 'cancellation notice')[0]['content'])
        knowledge.remove_document(self.connection, 'policy.txt')
        self.assertEqual(knowledge.search(self.connection, 'cancellation'), [])
        with self.assertRaisesRegex(knowledge.KnowledgeError, 'No document'):
            knowledge.remove_document(self.connection, 'policy.txt')

    def test_rejects_bad_names_sizes_encodings_and_scanned_pdfs(self):
        cases = [
            ('../escape.txt', b'text', 'safe characters'),
            ('note.exe', b'text', 'safe characters'),
            ('empty.txt', b'', '1 byte'),
            ('huge.txt', b'a' * 2_000_001, '2 MB'),
            ('binary.txt', b'\xff\xfe\x00bad', 'UTF-8'),
            ('scan.pdf', b'%PDF-1.4\nstream\n\xde\xad\xbe\xef\nendstream\n', 'No extractable text'),
            ('broken.docx', b'not a zip at all', 'DOCX'),
        ]
        for name, data, message in cases:
            with self.subTest(name=name), self.assertRaisesRegex(knowledge.KnowledgeError, message):
                knowledge.add_document(self.connection, name, data)
        self.assertEqual(knowledge.list_documents(self.connection), [])
