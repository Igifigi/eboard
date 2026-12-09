from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy
from datetime import timedelta
import uuid
from .utils import slugify_filename

STATUS_CHOICES = [
    ('pending', gettext_lazy('Pending')),
    ('signed', gettext_lazy('Signed')),
    ('archived', gettext_lazy('Archived'))
]

# After this many days without a signature the current signee is highlighted as overdue.
REMINDER_AFTER_DAYS = 7

def make_token():
    return uuid.uuid4().hex


class Document(models.Model):
    name = models.CharField(max_length=250)
    comment = models.CharField(max_length=500, blank=True)
    filename = models.FileField(upload_to='documents/originals')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='uploaded_documents')
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return _('Document no. {number} - {name}').format(number=self.pk, name=self.name)

    def all_signed(self):
        return not self.signatures.filter(signed=False).exists() # type: ignore

    # The helpers below iterate over self.signatures.all(), so they reuse
    # prefetch_related('signatures') when the caller has set it up.

    @property
    def signee_count(self):
        return len(self.signatures.all()) # type: ignore

    @property
    def signed_count(self):
        return sum(1 for sig in self.signatures.all() if sig.signed) # type: ignore

    @property
    def progress_percent(self):
        total = self.signee_count
        return round(100 * self.signed_count / total) if total else 0

    def current_signature(self):
        '''The signature whose signee is expected to sign now (None unless the document is pending).'''
        if self.status != 'pending':
            return None
        return next((sig for sig in self.signatures.all() if not sig.signed), None) # type: ignore

    def latest_file(self):
        '''The most recent version of the file: the last uploaded signature, or the original.'''
        # Signees marked as 'already signed' have no signed_at and only hold the original file,
        # so they are skipped even when they come later in the order.
        uploaded = [sig for sig in self.signatures.all() if sig.signed_at and sig.signed_file] # type: ignore
        if not uploaded:
            return self.filename
        return max(uploaded, key=lambda sig: sig.signed_at).signed_file

    def last_signed_at(self):
        dates = [sig.signed_at for sig in self.signatures.all() if sig.signed_at] # type: ignore
        return max(dates) if dates else None


class Signee(models.Model):
    name = models.CharField(max_length=250)
    email = models.EmailField(unique=True)

    def __str__(self):
        return f'{self.name} <{self.email}>'


class Signature(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='signatures')
    signee = models.ForeignKey(Signee, on_delete=models.CASCADE)
    position = models.PositiveIntegerField()
    signed = models.BooleanField(default=False)
    signed_at = models.DateTimeField(null=True, blank=True)
    token = models.CharField(max_length=64, unique=True, default=make_token)
    signed_file = models.FileField(upload_to='documents/signatures', null=True, blank=True)
    last_invite_sent_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['position']
        unique_together = ('document', 'position')

    def __str__(self):
        return _('{document}: {signee} (pos {position})').format(document=self.document, signee=self.signee, position=self.position)

    @property
    def signed_before_upload(self):
        '''Marked as \'already signed\' when the document was added.'''
        return self.signed and self.signed_at is None

    @property
    def is_overdue(self):
        if self.signed or not self.last_invite_sent_at:
            return False
        return timezone.now() - self.last_invite_sent_at > timedelta(days=REMINDER_AFTER_DAYS)

    def mark_signed(self, file=None):
        self.signed = True
        self.signed_at = timezone.now()
        if file:
            self.signed_file.save(f'doc{self.document.pk}_signee{self.signee.pk}_{slugify_filename(file.name, self.document.name)}', file)
        self.save()
