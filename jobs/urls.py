from django.urls import path

from . import views

urlpatterns = [
    path('attachments/<int:pk>/export/', views.attachment_export, name='attachment-export'),
    path('queue/', views.queue, name='queue'),
    path('queue/release-next/', views.queue_release_next, name='queue-release-next'),
    path('review/', views.review, name='job-review'),
    path('review/<int:pk>/approve/', views.review_approve, name='job-review-approve'),
    path('review/<int:pk>/reject/', views.review_reject, name='job-review-reject'),
    path('review/<int:pk>/delete/', views.review_delete, name='job-review-delete'),
    path('review/<int:pk>/move/', views.review_move, name='job-review-move'),
    path('review/<int:pk>/picture/', views.job_picture, name='job-picture'),
    path('review/<int:pk>/retry-dispatch/', views.review_retry_dispatch, name='job-review-retry-dispatch'),
    path('printers/', views.printers, name='printers'),
    path('printers/<int:pk>/', views.printer_detail, name='printer-detail'),
    path('printers/<int:pk>/snapshot/', views.printer_snapshot, name='printer-snapshot'),
    path('printers/<int:pk>/plate-cleared/undo/', views.printer_plate_undo, name='printer-plate-undo'),
    path('printers/<int:pk>/snapshot/request/', views.printer_snapshot_request, name='printer-snapshot-request'),
    path('printers/tickets/<int:pk>/cancel/', views.printer_ticket_cancel, name='printer-ticket-cancel'),
    path('printers/templates/upload/', views.template_upload, name='template-upload'),
    path('printers/templates/<int:pk>/download/', views.template_download, name='template-download'),
    path('printers/templates/<int:pk>/delete/', views.template_delete, name='template-delete'),
]
