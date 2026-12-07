
from django.urls import reverse
from django.template.loader import render_to_string
from django.core.mail import EmailMessage
from django.conf import settings
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
import os


def latest_version_path(document):
    '''
    Path of the most recent version of the document: the file uploaded by whoever signed last.
    Signees marked as 'already signed' when the document was created have no upload
    (signed_at is empty), so they are skipped and the original file is used until someone signs.
    '''
    last_signed = (document.signatures
                   .filter(signed=True, signed_at__isnull=False)
                   .exclude(signed_file='')
                   .order_by('-signed_at')
                   .first())
    if last_signed:
        return last_signed.signed_file.path
    return document.filename.path


def send_next_invite(document):
    signature = document.signatures.filter(signed=False).order_by('position').first() # gets the first to sign
    if not signature:
        return
    link = settings.SITE_URL + reverse('sign_document', args=[signature.token])

    context = {
        'name': document.name,
        'comment': document.comment or _('none'),
        'sign_link': link,
        'number': document.pk,
        'uploaded_by': document.uploaded_by,
    }
    message = render_to_string('emails/invitation.html', context)

    email = EmailMessage(
        subject=_('Request to sign the document {name}').format(name=document.name),
        body=message,
        from_email=settings.EMAIL_HOST_USER,
        to=[signature.signee.email],
    )
    email.content_subtype = 'html'

    email.attach_file(latest_version_path(document))

    email.send()

    signature.last_invite_sent_at = timezone.now()
    signature.save()


def send_final_mail(document):
    context = {
        'name': document.name,
        'comment': document.comment or _('none'),
        'number': document.pk,
        'uploaded_by': document.uploaded_by,
    }
    message = render_to_string('emails/all_signed.html', context)
    email = EmailMessage(
        subject=_('Document {name} was signed').format(name=document.name),
        body=message,
        from_email=settings.EMAIL_HOST_USER,
        to=[settings.EMAIL_ADMIN],
    )
    email.content_subtype = 'html'
    email.attach_file(document.filename.path)  # the fully signed version
    email.send()

# slugify() drops characters that don't decompose to ASCII; 'ł' is the only such Polish letter.
_TRANSLITERATION = str.maketrans({'ł': 'l', 'Ł': 'L'})


def slugify_filename(filename: str, document_name: str, signed=False) -> str:
    extension = os.path.splitext(filename)[1]
    base = slugify(document_name.translate(_TRANSLITERATION)) or 'doc'
    if signed:
        base = f'{base}_signed'
    return f'{base}{extension}'
