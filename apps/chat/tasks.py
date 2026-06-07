# tasks.py (using Celery Beat)
from celery import shared_task
from django.utils import timezone
from .models import ChatMessage

@shared_task
def delete_expired_messages():
    expired = ChatMessage.objects.filter(
        expires_at__lte=timezone.now(),
        message_type__in=["image", "video", "voice"]
    )
    for msg in expired:
        msg.delete_media_files()
        msg.delete()
    
    return f"Deleted {expired.count()} expired messages"