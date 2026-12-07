import logging

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db.models import Count
from django.utils.translation import gettext as _
from django.http import FileResponse
from .models import Document, Signee, Signature
from .forms import DocumentForm, SignatureUploadForm, SigneeForm
from .utils import send_next_invite, send_final_mail, slugify_filename

logger = logging.getLogger(__name__)


@login_required
def document_list(request):
    documents = Document.objects.all().order_by('-uploaded_at')
    return render(request, 'document_list.html', {'documents': documents})


@login_required
def document_create(request):
    signees = Signee.objects.annotate(num_signatures=Count('signature')).order_by('-num_signatures')

    if request.method == 'POST':
        form = DocumentForm(request.POST, request.FILES)
        if form.is_valid():
            document = form.save(commit=False)
            document.uploaded_by = request.user
            try:
                # All or nothing: if the first invite can't be sent, nothing is saved,
                # so resubmitting the form doesn't create a duplicate document.
                with transaction.atomic():
                    document.save()
                    included_pks = [int(key.split('_')[1]) for key in request.POST if key.startswith('include_') and request.POST[key] == 'on']
                    signees_by_pk = {s.pk: s for s in Signee.objects.filter(pk__in=included_pks)}
                    i = 1
                    for pk in included_pks:
                        already_signed = request.POST.get(f'signed_{pk}') == 'on'
                        position = int(request.POST.get(f'position_{pk}') or i)
                        Signature.objects.create(
                            document=document,
                            signee=signees_by_pk[pk],
                            position=position,
                            signed=already_signed,
                            signed_file=document.filename,
                        )
                        i += 1
                    send_next_invite(document)
            except Exception:
                logger.exception('Creating document %r failed', document.name)
                if document.filename.name:
                    document.filename.storage.delete(document.filename.name)
                form.add_error(None, _('The invitation e-mail could not be sent, so the document was not saved. Please try again.'))
            else:
                messages.success(request, _('Document has been saved and the first invite was sent.'))
                return redirect('document_list')
    else:
        form = DocumentForm()

    # Rows of the signee table, pre-filled with what was submitted so nothing is lost when validation fails.
    submitted = request.POST if request.method == 'POST' else {}
    signee_rows = [{
        'signee': signee,
        'include': submitted.get(f'include_{signee.pk}') == 'on',
        'signed': submitted.get(f'signed_{signee.pk}') == 'on',
        'position': submitted.get(f'position_{signee.pk}', ''),
    } for signee in signees]

    return render(request, 'document_form.html', {
        'form': form,
        'signee_rows': signee_rows,
    })


@login_required
def add_signee(request):
    if request.method == 'POST':
        form = SigneeForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, _('New signee added.'))
            return redirect('document_create')
    else:
        form = SigneeForm()
    return render(request, 'add_signee.html', {'form': form})


def sign_document(request, token):
    signature = get_object_or_404(Signature, token=token)
    if signature.signed:
        messages.info(request, _('You\'ve already signed this document.'))
        return redirect('home')

    if request.method == 'POST':
        form = SignatureUploadForm(request.POST, request.FILES)
        if form.is_valid():
            # Claim the signature with a single conditional UPDATE, so that double clicks or
            # parallel submissions can't sign twice and send duplicate invites.
            claimed = Signature.objects.filter(pk=signature.pk, signed=False).update(signed=True, signed_at=timezone.now())
            if not claimed:
                messages.info(request, _('You\'ve already signed this document.'))
                return redirect('home')

            previous_file = signature.signed_file.name
            try:
                with transaction.atomic():
                    signature.mark_signed(file=form.cleaned_data['signed_file'])
                    document = signature.document
                    if document.all_signed():
                        document.status = 'signed'
                        document.filename = signature.signed_file # type: ignore
                        document.save()
                        send_final_mail(document)
                    else:
                        send_next_invite(document)
            except Exception:
                # The e-mail (or saving) failed: undo the claim so the signee can simply try again
                # with the same link, instead of being stuck as 'signed' with nobody notified.
                logger.exception('Signing %r failed', signature)
                if signature.signed_file.name and signature.signed_file.name != previous_file:
                    signature.signed_file.storage.delete(signature.signed_file.name)
                Signature.objects.filter(pk=signature.pk).update(signed=False, signed_at=None)
                signature.refresh_from_db()
                messages.error(request, _('Your signature could not be saved because the notification e-mail could not be sent. Please try again in a moment.'))
            else:
                messages.success(request, _('Thank you for the signature.'))
                return redirect('home')
    else:
        form = SignatureUploadForm()
    return render(request, 'sign_document.html', {'form': form, 'sig': signature})

@login_required
def download_document(request, pk):
    document = get_object_or_404(Document, pk=pk)
    is_signed = document.status == 'signed'  # until everyone signs, this is still the original file
    response = FileResponse(document.filename, as_attachment=True, filename=slugify_filename(document.filename.name, document.name, signed=is_signed))
    return response
