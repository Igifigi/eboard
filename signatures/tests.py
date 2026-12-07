import os
import shutil
import smtplib
import tempfile
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Document, Signature, Signee

@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    EMAIL_ADMIN='admin@example.com',
    LANGUAGE_CODE='en',
)
class SigningFlowTests(TestCase):
    def setUp(self):
        # A fresh upload directory per test, so tests can inspect which files were left behind.
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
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

    def stored_files(self, folder):
        path = os.path.join(self.media_root, 'documents', folder)
        return sorted(os.listdir(path)) if os.path.isdir(path) else []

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

    # --- bug 3: invite attaches the latest signed version ---------------------

    def sign(self, signature, content):
        return self.client.post(reverse('sign_document', args=[signature.token]),
                                {'signed_file': SimpleUploadedFile('signed.pdf', content)})

    def test_invite_after_already_signed_middle_signee_carries_latest_signature(self):
        # A (1) signs, B (2) was marked as already signed, C (3) must get A's version.
        self.create_document({
            f'include_{self.a.pk}': 'on',
            f'include_{self.b.pk}': 'on', f'signed_{self.b.pk}': 'on',
            f'include_{self.c.pk}': 'on',
        })
        document = Document.objects.get()
        self.assertEqual(mail.outbox[0].attachments[0][1], b'ORIGINAL')
        mail.outbox.clear()

        self.sign(document.signatures.get(position=1), b'SIGNED-BY-A')

        self.assertEqual(mail.outbox[0].to, ['c@example.com'])
        self.assertEqual(mail.outbox[0].attachments[0][1], b'SIGNED-BY-A')

    def test_each_invite_carries_previous_signers_file(self):
        self.create_document({
            f'include_{self.a.pk}': 'on',
            f'include_{self.b.pk}': 'on',
            f'include_{self.c.pk}': 'on',
        })
        document = Document.objects.get()
        mail.outbox.clear()
        self.sign(document.signatures.get(position=1), b'V1')
        self.sign(document.signatures.get(position=2), b'V2')
        self.assertEqual([m.attachments[0][1] for m in mail.outbox], [b'V1', b'V2'])

    # --- bug 4: e-mail failures don't leave half-saved state ---------------

    def test_failed_first_invite_saves_nothing(self):
        with mock.patch('django.core.mail.EmailMessage.send', side_effect=smtplib.SMTPException):
            response = self.create_document({f'include_{self.a.pk}': 'on'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('The invitation e-mail could not be sent, so the document was not saved. Please try again.',
                      self.form_errors(response))
        self.assertFalse(Document.objects.exists())
        self.assertFalse(Signature.objects.exists())
        self.assertEqual(self.stored_files('originals'), [])

    def test_failed_invite_after_signing_lets_signee_retry(self):
        self.create_document({f'include_{self.a.pk}': 'on', f'include_{self.b.pk}': 'on'})
        first = Document.objects.get().signatures.get(position=1)
        mail.outbox.clear()

        with mock.patch('django.core.mail.EmailMessage.send', side_effect=smtplib.SMTPException):
            response = self.sign(first, b'SIGNED-A')
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        self.assertFalse(first.signed)
        self.assertIsNone(first.signed_at)
        self.assertEqual(self.stored_files('signatures'), [])

        response = self.sign(first, b'SIGNED-A')
        self.assertRedirects(response, reverse('home'))
        first.refresh_from_db()
        self.assertTrue(first.signed)
        self.assertEqual(mail.outbox[0].to, ['b@example.com'])
        self.assertEqual(mail.outbox[0].attachments[0][1], b'SIGNED-A')

    def test_failed_final_mail_keeps_document_pending(self):
        self.create_document({f'include_{self.a.pk}': 'on'})
        document = Document.objects.get()
        original = document.filename.name
        with mock.patch('django.core.mail.EmailMessage.send', side_effect=smtplib.SMTPException):
            self.sign(document.signatures.get(), b'SIGNED')
        document.refresh_from_db()
        self.assertEqual(document.status, 'pending')
        self.assertEqual(document.filename.name, original)
        self.assertFalse(document.signatures.get().signed)

    # --- bug 9: concurrent submissions sign only once -----------------------

    def test_concurrent_second_submission_is_ignored(self):
        self.create_document({f'include_{self.a.pk}': 'on', f'include_{self.b.pk}': 'on'})
        first = Document.objects.get().signatures.get(position=1)
        stale = Signature.objects.get(pk=first.pk)  # loaded before the other request committed
        self.sign(first, b'SIGNED-A')
        mail.outbox.clear()

        with mock.patch('signatures.views.get_object_or_404', return_value=stale):
            response = self.sign(stale, b'SIGNED-A-AGAIN')

        self.assertRedirects(response, reverse('home'))
        self.assertEqual(mail.outbox, [])
        first.refresh_from_db()
        with first.signed_file.open('rb') as f:
            self.assertEqual(f.read(), b'SIGNED-A')

    # --- bug 5: translations follow the active language ---------------------

    def test_status_and_labels_follow_active_language(self):
        from django.utils import translation
        from .forms import DocumentForm
        from .models import STATUS_CHOICES
        with translation.override('en'):
            self.assertEqual(str(dict(STATUS_CHOICES)['pending']), 'Pending')
            self.assertEqual(str(DocumentForm().fields['name'].label), 'Document name')
        with translation.override('pl'):
            self.assertEqual(str(dict(STATUS_CHOICES)['pending']), 'Oczekujący')
            self.assertEqual(str(DocumentForm().fields['name'].label), 'Nazwa dokumentu')

    # --- bugs 6 and 7: download file names ---------------------------------

    def download_name(self, document):
        response = self.client.get(reverse('download_document', args=[document.pk]))
        return response['Content-Disposition']

    def test_pending_document_is_not_downloaded_as_signed(self):
        self.create_document({f'include_{self.a.pk}': 'on'})
        document = Document.objects.get()
        self.assertEqual(self.download_name(document), 'attachment; filename="contract.pdf"')

        self.sign(document.signatures.get(), b'SIGNED')
        document.refresh_from_db()
        self.assertEqual(self.download_name(document), 'attachment; filename="contract_signed.pdf"')

    def test_slugify_filename_handles_polish_and_empty_names(self):
        from .utils import slugify_filename
        self.assertEqual(slugify_filename('x.pdf', 'Umowa Łódź'), 'umowa-lodz.pdf')
        self.assertEqual(slugify_filename('x.pdf', 'ŁŁŁ'), 'lll.pdf')
        self.assertEqual(slugify_filename('x.pdf', '!!!'), 'doc.pdf')
        self.assertEqual(slugify_filename('x.pdf', '!!!', signed=True), 'doc_signed.pdf')

    # --- bug 8: the form keeps what was entered after a validation error ----

    def test_invalid_form_keeps_entered_values_and_shows_field_errors(self):
        response = self.client.post(reverse('document_create'), {
            'name': 'X' * 300,
            'comment': 'Remember the stamp',
            f'include_{self.a.pk}': 'on',
            f'signed_{self.b.pk}': 'on',
            f'position_{self.a.pk}': '1',
        })
        html = response.content.decode()
        self.assertIn('value="' + 'X' * 300 + '"', html)
        self.assertIn('>Remember the stamp</textarea>', html)
        self.assertIn(f'name="include_{self.a.pk}" checked', html)
        self.assertIn(f'name="signed_{self.b.pk}" checked', html)
        self.assertNotIn(f'name="include_{self.b.pk}" checked', html)
        self.assertIn(f'name="position_{self.a.pk}" min="1" style="width:80px;" value="1"', html)
        self.assertIn('<strong>Document name</strong>', html)
        self.assertIn('<strong>File</strong>', html)

    def test_empty_form_has_nothing_preselected(self):
        html = self.client.get(reverse('document_create')).content.decode()
        self.assertNotIn('" checked>', html)
        self.assertIn('value=""', html)
