from django.urls import path
from . import views

urlpatterns = [
    path('', views.document_list, name='document_list'),
    path('new/', views.document_create, name='document_create'),
    path('add-signee/', views.add_signee, name='add_signee'),
    path('sign/<str:token>/', views.sign_document, name='sign_document'),
    path('<int:pk>/', views.document_detail, name='document_detail'),
    path('<int:pk>/download/', views.download_document, name='download_document'),
    path('<int:pk>/signatures/<int:signature_pk>/download/', views.download_signature, name='download_signature'),
    path('<int:pk>/remind/', views.send_reminder, name='send_reminder'),
    path('<int:pk>/archive/', views.toggle_archive, name='toggle_archive'),
]
