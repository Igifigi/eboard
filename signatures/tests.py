import shutil
import tempfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Document, Signature, Signee


MEDIA_ROOT = tempfile.mkdtemp()


@override_settings(
    MEDIA_ROOT=MEDIA_ROOT,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    LANGUAGE_CODE='en-us',
)
class DocumentViewsTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.user = User.objects.create_user('board', password='pass')
        self.client.force_login(self.user)
        self.alice = Signee.objects.create(name='Alice Smith', email='alice@example.com')
        self.bob = Signee.objects.create(name='Bob Jones', email='bob@example.com')

    def make_document(self, name='Contract', signed_positions=()):
        document = Document(name=name, uploaded_by=self.user)
        document.filename.save('contract.pdf', ContentFile(b'original'), save=False)
        document.save()
        for position, signee in enumerate([self.alice, self.bob], start=1):
            signature = Signature.objects.create(
                document=document, signee=signee, position=position, signed_file=document.filename,
                last_invite_sent_at=timezone.now() if position == 1 else None,
            )
            if position in signed_positions:
                signature.mark_signed(file=ContentFile(f'signed by {position}'.encode(), name='s.pdf'))
        return document

    def test_list_shows_progress_and_current_signee(self):
        document = self.make_document(signed_positions=[1])
        response = self.client.get(reverse('document_list'))
        self.assertContains(response, reverse('document_detail', args=[document.pk]))
        self.assertContains(response, '1 / 2')
        self.assertContains(response, 'Bob Jones')

    def test_list_filters_by_status_and_search(self):
        self.make_document(name="Pending one")
        archived = self.make_document(name='Old one')
        archived.status = 'archived'
        archived.save()

        response = self.client.get(reverse('document_list'))
        self.assertContains(response, 'Pending one')
        self.assertNotContains(response, 'Old one')

        response = self.client.get(reverse('document_list'), {'status': 'archived'})
        self.assertNotContains(response, 'Pending one')
        self.assertContains(response, 'Old one')

        response = self.client.get(reverse('document_list'), {'q': 'alice'})
        self.assertContains(response, 'Pending one')
        response = self.client.get(reverse('document_list'), {'q': 'nothing like this'})
        self.assertNotContains(response, 'Pending one')
        self.assertEqual(response.context['counts']['active'], 0)

    def test_detail_shows_signee_states(self):
        document = self.make_document(signed_positions=[1])
        response = self.client.get(reverse('document_detail', args=[document.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['current'].signee, self.bob)
        self.assertContains(response, 'Awaiting signature')
        self.assertContains(response, reverse('sign_document', args=[response.context['current'].token]))
        self.assertContains(response, reverse('download_signature', args=[document.pk, document.signatures.get(position=1).pk]))

    def test_detail_requires_login(self):
        document = self.make_document()
        self.client.logout()
        response = self.client.get(reverse('document_detail', args=[document.pk]))
        self.assertEqual(response.status_code, 302)

    def test_download_returns_latest_version(self):
        document = self.make_document(signed_positions=[1])
        response = self.client.get(reverse('download_document', args=[document.pk]))
        self.assertEqual(b''.join(response.streaming_content), b'signed by 1')
        self.assertIn('contract_1-of-2.pdf', response['Content-Disposition'])

    def test_download_signature_of_unsigned_signee_is_404(self):
        document = self.make_document()
        signature = document.signatures.get(position=2)
        response = self.client.get(reverse('download_signature', args=[document.pk, signature.pk]))
        self.assertEqual(response.status_code, 404)

    def test_reminder_sends_invite_to_current_signee(self):
        document = self.make_document(signed_positions=[1])
        response = self.client.post(reverse('send_reminder', args=[document.pk]))
        self.assertRedirects(response, reverse('document_detail', args=[document.pk]))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['bob@example.com'])
        self.assertIsNotNone(document.signatures.get(position=2).last_invite_sent_at)

    def test_reminder_requires_post(self):
        document = self.make_document()
        response = self.client.get(reverse('send_reminder', args=[document.pk]))
        self.assertEqual(response.status_code, 405)

    def test_archive_blocks_signing_and_restore_brings_status_back(self):
        document = self.make_document()
        self.client.post(reverse('toggle_archive', args=[document.pk]))
        document.refresh_from_db()
        self.assertEqual(document.status, 'archived')

        token = document.signatures.get(position=1).token
        self.client.logout()
        response = self.client.get(reverse('sign_document', args=[token]))
        self.assertRedirects(response, reverse('home'))

        self.client.force_login(self.user)
        self.client.post(reverse('toggle_archive', args=[document.pk]))
        document.refresh_from_db()
        self.assertEqual(document.status, 'pending')

    def test_overdue_invite(self):
        document = self.make_document()
        signature = document.signatures.get(position=1)
        self.assertFalse(signature.is_overdue)
        signature.last_invite_sent_at = timezone.now() - timedelta(days=10)
        self.assertTrue(signature.is_overdue)

    def test_search_updates_tab_counts(self):
        self.make_document(name='Alpha')
        archived = self.make_document(name='Alpha old')
        archived.status = 'archived'
        archived.save()
        self.make_document(name='Beta')
        # 'alice' matches every document through the signee join: counts must not be duplicated.
        response = self.client.get(reverse('document_list'), {'q': 'alice'})
        self.assertEqual(response.context['counts'], {'active': 2, 'pending': 2, 'signed': 0, 'archived': 1})
        response = self.client.get(reverse('document_list'), {'q': 'alpha'})
        self.assertEqual(response.context['counts'], {'active': 1, 'pending': 1, 'signed': 0, 'archived': 1})
        self.assertEqual(len(response.context['documents']), 1)

    def test_latest_file_ignores_signee_marked_as_already_signed(self):
        document = self.make_document(signed_positions=[1])
        Signature.objects.filter(document=document, position=2).update(signed=True)  # 'already signed'
        response = self.client.get(reverse('download_document', args=[document.pk]))
        self.assertEqual(b''.join(response.streaming_content), b'signed by 1')

    def test_download_with_missing_file_redirects_with_error(self):
        import os
        document = self.make_document()
        os.remove(document.filename.path)
        response = self.client.get(reverse('download_document', args=[document.pk]))
        self.assertRedirects(response, reverse('document_detail', args=[document.pk]))
