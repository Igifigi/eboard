import shutil
import tempfile

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Document, Signee

MEDIA_ROOT = tempfile.mkdtemp()


@override_settings(
    MEDIA_ROOT=MEDIA_ROOT,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_ADMIN='admin@example.com',
    LANGUAGE_CODE='en',
)
class SigningFlowTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.user = User.objects.create_user('uploader', password='pass')
        self.client.force_login(self.user)
        self.a = Signee.objects.create(name='A', email='a@example.com')
        self.b = Signee.objects.create(name='B', email='b@example.com')
        self.c = Signee.objects.create(name='C', email='c@example.com')

    def create_document(self, extra):
        data = {
            'name': 'Contract',
            'comment': '',
            'filename': SimpleUploadedFile('contract.pdf', b'ORIGINAL'),
        }
        data.update(extra)
        return self.client.post(reverse('document_create'), data)

    def form_errors(self, response):
        return [str(e) for e in response.context['form'].non_field_errors()]

    # --- bug 1: manual positions -------------------------------------------

    def test_manual_positions_are_accepted_and_used(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on', f'position_{self.a.pk}': '2',
            f'include_{self.b.pk}': 'on', f'position_{self.b.pk}': '1',
        })
        self.assertRedirects(response, reverse('document_list'))
        document = Document.objects.get()
        order = list(document.signatures.order_by('position').values_list('signee__email', flat=True))
        self.assertEqual(order, ['b@example.com', 'a@example.com'])
        self.assertEqual(mail.outbox[0].to, ['b@example.com'])

    def test_positions_left_empty_use_form_order(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on',
            f'include_{self.b.pk}': 'on',
        })
        self.assertRedirects(response, reverse('document_list'))
        self.assertEqual(Document.objects.get().signatures.count(), 2)

    def test_position_on_not_included_row_is_ignored(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on', f'position_{self.a.pk}': '1',
            f'position_{self.b.pk}': '5',
        })
        self.assertRedirects(response, reverse('document_list'))

    def test_duplicate_positions_are_rejected(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on', f'position_{self.a.pk}': '1',
            f'include_{self.b.pk}': 'on', f'position_{self.b.pk}': '1',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('Positions must be consecutive from 1 to 2.', self.form_errors(response))
        self.assertFalse(Document.objects.exists())

    def test_gap_in_positions_is_rejected(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on', f'position_{self.a.pk}': '1',
            f'include_{self.b.pk}': 'on', f'position_{self.b.pk}': '3',
        })
        self.assertIn('Positions must be consecutive from 1 to 2.', self.form_errors(response))
        self.assertFalse(Document.objects.exists())

    def test_partially_specified_positions_are_rejected(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on', f'position_{self.a.pk}': '1',
            f'include_{self.b.pk}': 'on',
        })
        self.assertIn('Positions must be spcified for all or for none.', self.form_errors(response))
        self.assertFalse(Document.objects.exists())

    def test_non_numeric_position_is_rejected_without_crashing(self):
        response = self.create_document({
            f'include_{self.a.pk}': 'on', f'position_{self.a.pk}': 'abc',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('Positions must be consecutive from 1 to 1.', self.form_errors(response))

    # --- bug 2: final e-mail -----------------------------------------------

    def test_final_mail_uses_all_signed_template_and_attaches_signed_file(self):
        self.create_document({
            f'include_{self.a.pk}': 'on',
            f'include_{self.b.pk}': 'on',
        })
        document = Document.objects.get()
        first, second = document.signatures.order_by('position')

        self.client.post(reverse('sign_document', args=[first.token]),
                         {'signed_file': SimpleUploadedFile('a.pdf', b'SIGNED-A')})
        mail.outbox.clear()
        self.client.post(reverse('sign_document', args=[second.token]),
                         {'signed_file': SimpleUploadedFile('b.pdf', b'SIGNED-A-B')})

        self.assertEqual(len(mail.outbox), 1)
        final = mail.outbox[0]
        self.assertEqual(final.to, ['admin@example.com'])
        self.assertIn('The document has been signed by all parties.', final.body)
        self.assertNotIn("You're asked to sign this document.", final.body)
        self.assertEqual(len(final.attachments), 1)
        self.assertEqual(final.attachments[0][1], b'SIGNED-A-B')
        document.refresh_from_db()
        self.assertEqual(document.status, 'signed')
