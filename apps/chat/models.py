from django.db import models
from django.conf import settings
from apps.accounts.models import Profile
from django.utils import timezone
from datetime import timedelta
import os
from django.db.models.signals import post_save
from django.dispatch import receiver

User = settings.AUTH_USER_MODEL

def message_media_upload_path(instance, filename):
    return f"chat/{instance.message_type}/{instance.sender.id if instance.sender else 'unknown'}/{filename}"

class ChatBot(models.Model):
    name = models.CharField(max_length=50)
    avatar = models.ImageField(upload_to="bot_avatars/", null=True, blank=True)
    is_free = models.BooleanField(default=False)  

    def __str__(self):
        return self.name

class BotQuestion(models.Model):
    bot = models.ForeignKey(ChatBot, related_name="questions", on_delete=models.CASCADE)
    question = models.TextField()

    def __str__(self):
        return f"{self.bot.name}: {self.question}"
    

class BotPackage(models.Model):
    """
    Defines the purchasable bot packages.
    Populate via Django admin or a data migration:
      - starter: 5 extra bots, 1000 NGN / 1500 other
      - total:   all bots forever, 5000 NGN / 5000 other
    """
    PACKAGE_CHOICES = [
        ("starter", "Starter Package"),
        ("total",   "Total Package"),
    ]

    name         = models.CharField(max_length=20, choices=PACKAGE_CHOICES, unique=True)
    display_name = models.CharField(max_length=100)           # e.g. "Starter Package"
    description  = models.TextField(blank=True)               # shown on the purchase page
    price_ngn    = models.PositiveIntegerField()              # in KOBO (Paystack uses kobo, so 1000 NGN = 100000)
    price_usd    = models.PositiveIntegerField()              # in CENTS  (1500 NGN equiv → set as needed)
    bots         = models.ManyToManyField(                    # specific bots for starter package
        "ChatBot",
        blank=True,
        related_name="packages",
        help_text="Only used for the starter package. Leave empty for total package."
    )
    includes_all = models.BooleanField(                       # True = total package (all bots including future)
        default=False,
        help_text="If True, user gets access to ALL bots including ones added in future."
    )

    def __str__(self):
        return self.display_name

    class Meta:
        ordering = ["price_ngn"]


class UserBotAccess(models.Model):
    """
    Tracks which bots and packages each user has access to.
    Created automatically when a user registers (via signal below).
    """
    user        = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="bot_access"
    )
    has_starter = models.BooleanField(default=False)   # paid for starter package
    has_total   = models.BooleanField(default=False)   # paid for total package

    def __str__(self):
        return f"{self.user.username} — starter={self.has_starter}, total={self.has_total}"

    def get_accessible_bots(self):
        """
        Returns a queryset of all bots this user can access.
        Logic:
          - total package  → all bots
          - starter package → free bots + starter package bots
          - no package     → free bots only
        """
        if self.has_total:
            return ChatBot.objects.all()

        free_bots = ChatBot.objects.filter(is_free=True)

        if self.has_starter:
            try:
                starter_package = BotPackage.objects.prefetch_related("bots").get(name="starter")
                starter_bots    = starter_package.bots.all()
                return (free_bots | starter_bots).distinct()
            except BotPackage.DoesNotExist:
                return free_bots

        return free_bots

    class Meta:
        verbose_name        = "User Bot Access"
        verbose_name_plural = "User Bot Accesses"


class BotPurchase(models.Model):
    """
    Records every successful payment transaction.
    Used for receipts, audit trail, and preventing double-purchase.
    """
    STATUS_CHOICES = [
        ("pending",  "Pending"),
        ("success",  "Success"),
        ("failed",   "Failed"),
    ]

    user              = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="bot_purchases"
    )
    package           = models.ForeignKey(
        BotPackage,
        on_delete=models.PROTECT,
        related_name="purchases"
    )
    paystack_reference = models.CharField(max_length=200, unique=True)
    amount_paid        = models.PositiveIntegerField(help_text="Amount in kobo or cents")
    currency           = models.CharField(max_length=10, default="NGN")
    status             = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    purchased_at       = models.DateTimeField(auto_now_add=True)
    verified_at        = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.user.username} → {self.package.display_name} [{self.status}]"

    class Meta:
        ordering = ["-purchased_at"]




@receiver(post_save, sender="accounts.User")
def create_user_bot_access(sender, instance, created, **kwargs):
    if created:
        UserBotAccess.objects.get_or_create(user=instance)
    


class ChatBotSession(models.Model):
    chat_room_id = models.CharField(max_length=50)  # Or FK to your ChatRoom
    bot = models.ForeignKey(ChatBot, on_delete=models.CASCADE)
    question_history = models.JSONField(default=list)  # IDs of questions already sent
    current_question_text = models.TextField(null=True, blank=True)

    def __str__(self):
        return f"{self.bot.name} session for room {self.chat_room_id}"




class ChatMessage(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="chat_user_set")
    sender = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="chat_sender_set")
    reciever = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="chat_reciever_setr")

    message = models.TextField(blank=True)

    # ✅ media fields (were missing)
    media_file = models.FileField(upload_to=message_media_upload_path, null=True, blank=True)
    media_thumbnail = models.ImageField(upload_to="chat/thumbnails/", null=True, blank=True)
    media_duration = models.PositiveIntegerField(null=True, blank=True)

    is_read = models.BooleanField(default=False)
    date = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    MESSAGE_TYPE_CHOICES = [
        ("text", "Text"),
        ("image", "Image"),
        ("video", "Video"),
        ("voice", "Voice"),
        ("bot", "Bot"),
    ]
    message_type = models.CharField(max_length=10, choices=MESSAGE_TYPE_CHOICES, default="text")

    bot_name = models.CharField(max_length=50, null=True, blank=True)
    bot_question = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ["-date"]
        indexes = [
            models.Index(fields=["sender", "reciever", "date"]),
            models.Index(fields=["reciever", "is_read"]),
            models.Index(fields=["sender", "reciever", "-id"]),
            models.Index(fields=["sender", "reciever", "is_read"]),
            models.Index(fields=["expires_at"]),
        ]

    def save(self, *args, **kwargs):
        if self.message_type in ["image", "video", "voice"] and not self.expires_at:
            self.expires_at = timezone.now() + timedelta(hours=24)
        super().save(*args, **kwargs)

    def delete_media_files(self):
        if self.media_file:
            if os.path.isfile(self.media_file.path):
                os.remove(self.media_file.path)
        if self.media_thumbnail:
            if os.path.isfile(self.media_thumbnail.path):
                os.remove(self.media_thumbnail.path)

    def __str__(self):
        return f"{self.sender} - {self.reciever}"

    
