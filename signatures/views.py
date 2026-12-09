from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db.models import Count, Q
from django.urls import reverse
from django.conf import settings
from django.utils.translation import gettext as _
from django.http import FileResponse, Http404
from django.views.decorators.http import require_POST
from .models import Document, Signee, Signature
from .forms import DocumentForm, SignatureUploadForm, SigneeForm
from .utils import send_next_invite, send_final_mail, slugify_filename


STATUS_FILTERS = {
    'active': Q(status__in=['pending', 'signed']),
    'pending': Q(status='pending'),
    'signed': Q(status='signed'),
    'archived': Q(status='archived'),
}


@login_required
def document_list(request):
    status = request.GET.get('status', 'active')
    if status not in STATUS_FILTERS:
        status = 'active'
    query = request.GET.get('q', '').strip()

    matching = Document.objects.all()
    if query:
        # Filter by a subquery of ids: joining signees directly would duplicate rows and inflate the counts.
        matching = Document.objects.filter(pk__in=Document.objects.filter(
            Q(name__icontains=query)
            | Q(comment__icontains=query)
            | Q(signatures__signee__name__icontains=query)
            | Q(signatures__signee__email__icontains=query)
        ).values('pk'))
    # Tab counts follow the search, so they match what the tabs show.
    counts = matching.aggregate(**{key: Count('pk', filter=condition) for key, condition in STATUS_FILTERS.items()})

    documents = (matching.filter(STATUS_FILTERS[status])
                 .select_related('uploaded_by')
                 .prefetch_related('signatures__signee')
                 .order_by('-uploaded_at'))

    return render(request, 'document_list.html', {
        'documents': documents,
        'status': status,
        'query': query,
        'counts': counts,
    })


@login_required
def document_detail(request, pk):
    document = get_object_or_404(
        Document.objects.select_related('uploaded_by').prefetch_related('signatures__signee'),
        pk=pk,
    )
    current = document.current_signature()
    return render(request, 'document_detail.html', {
        'doc': document,
        'signatures': document.signatures.all(), # type: ignore
        'current': current,
        'sign_link': settings.SITE_URL + reverse('sign_document', args=[current.token]) if current else None,
    })


@login_required
@require_POST
def send_reminder(request, pk):
    document = get_object_or_404(Document, pk=pk)
    current = document.current_signature()
    if current is None:
        messages.warning(request, _('Nobody is waiting to sign this document.'))
    else:
        try:
            send_next_invite(document)
        except Exception as error:
            messages.error(request, _('Could not send the e-mail: {error}').format(error=error))
        else:
            messages.success(request, _('The invite was sent again to {name}.').format(name=current.signee.name))
    return redirect('document_detail', pk=pk)


@login_required
@require_POST
def toggle_archive(request, pk):
    document = get_object_or_404(Document, pk=pk)
    if document.status == 'archived':
        document.status = 'signed' if document.all_signed() else 'pending'
        messages.success(request, _('The document was restored from the archive.'))
    else:
        document.status = 'archived'
        messages.success(request, _('The document was archived.'))
    document.save(update_fields=['status'])
    return redirect('document_detail', pk=pk)


@login_required
def document_create(request):
    signees = Signee.objects.annotate(num_signatures=Count('signature')).order_by('-num_signatures')

    if request.method == 'POST':
        form = DocumentForm(request.POST, request.FILES)
        if form.is_valid():
            document = form.save(commit=False)
            document.uploaded_by = request.user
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
            messages.success(request, _('Document has been saved and the first invite was sent.'))
            return redirect('document_list')
    else:
        form = DocumentForm()

    return render(request, 'document_form.html', {
        'form': form,
        'signees': signees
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
    if signature.document.status == 'archived':
        messages.info(request, _('This document has been withdrawn and no longer needs to be signed.'))
        return redirect('home')

    if request.method == 'POST':
        form = SignatureUploadForm(request.POST, request.FILES)
        if form.is_valid():
            signature.mark_signed(file=form.cleaned_data['signed_file'])
            if signature.document.all_signed():
                signature.document.status = 'signed'
                signature.document.filename = signature.signed_file # type: ignore
                signature.document.save()
                send_final_mail(signature.document)
            else:
                send_next_invite(signature.document)
            messages.success(request, _('Thank you for the signature.'))
            return redirect('home')
    else:
        form = SignatureUploadForm()
    return render(request, 'sign_document.html', {'form': form, 'sig': signature})

@login_required
def download_document(request, pk):
    '''Downloads the most recent version of the document.'''
    document = get_object_or_404(Document.objects.prefetch_related('signatures'), pk=pk)
    file = document.latest_file()
    if document.all_signed():
        filename = slugify_filename(file.name, document.name, signed=True)
    else:
        filename = slugify_filename(file.name, document.name, suffix=f'{document.signed_count}-of-{document.signee_count}')
    return file_response(request, file, filename, document.pk)


@login_required
def download_signature(request, pk, signature_pk):
    '''Downloads the version of the document uploaded by one signee.'''
    signature = get_object_or_404(Signature.objects.select_related('document'), pk=signature_pk, document_id=pk)
    if not signature.signed or not signature.signed_file:
        raise Http404
    filename = slugify_filename(signature.signed_file.name, signature.document.name, suffix=f'{signature.position}-{signature.signee.name}')
    return file_response(request, signature.signed_file, filename, pk)


def file_response(request, file, filename, document_pk):
    try:
        handle = file.open('rb')
    except FileNotFoundError:
        messages.error(request, _('The file is missing on the server. Contact the administrator.'))
        return redirect('document_detail', pk=document_pk)
    return FileResponse(handle, as_attachment=True, filename=filename)
