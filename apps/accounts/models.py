from django.contrib.auth.models import AbstractUser
from django.db import models
from django.core.exceptions import ValidationError
from django.utils import timezone


class User(AbstractUser):

    GENDER_CHOICES = (
        ("male", "Male"),
        ("female", "Female"),
        ("other", "Other"),
    )

    email = models.EmailField(unique=True)
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES)
    full_name = models.CharField(max_length=1000)
    avatar = models.ImageField(upload_to="avatars/", null=True, blank=True)

    # ✅ New Fields
    area = models.CharField(max_length=255, blank=True, null=True)  # optional
    city = models.CharField(max_length=255, blank=True, null=True)  # required
    state = models.CharField(max_length=255, blank=True, null=True)  # required
    country = models.CharField(max_length=255, blank=True, null=True)  # required
    age = models.IntegerField(null=True, blank=True)

    is_online = models.BooleanField(default=False)
    last_seen = models.DateTimeField(default=timezone.now, null=True, blank=True)
    expo_push_token = models.CharField(max_length=255, blank=True, null=True)
    friends = models.ManyToManyField("self", symmetrical=True, blank=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["username"]
    
    # Security question fields
    security_question = models.CharField(max_length=255, blank=True, null=True)
    security_answer = models.CharField(max_length=255, blank=True, null=True)  # Hashed
    security_attempts = models.PositiveIntegerField(default=0)
    security_locked_until = models.DateTimeField(null=True, blank=True)
    
    # Temporary password flag
    is_temporary_password = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=["gender"]),
            models.Index(fields=["age"]),
            models.Index(fields=["country"]),
            models.Index(fields=["city"]),
            models.Index(fields=["state"]),
        ]

    def set_security_answer(self, answer):
        from django.contrib.auth.hashers import make_password
        self.security_answer = make_password(answer)

    def check_security_answer(self, answer):
        from django.contrib.auth.hashers import check_password
        return check_password(answer, self.security_answer)

    def is_security_locked(self):
        if self.security_locked_until and self.security_locked_until > timezone.now():
            return True
        return False

    def reset_security_lock(self):
        self.security_attempts = 0
        self.security_locked_until = None
        self.save()

    def __str__(self):
        return self.username


class Profile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    bio = models.TextField(blank=True, null=True)
    avatar = models.ImageField(upload_to="profile_avatars/", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username}'s Profile"


class FriendRequest(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('declined', 'Declined'),
    )
    sender = models.ForeignKey(User, related_name='sent_requests', on_delete=models.CASCADE)
    receiver = models.ForeignKey(User, related_name='received_requests', on_delete=models.CASCADE)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.sender.username} -> {self.receiver.username} ({self.status})"


class Block(models.Model):
    blocker = models.ForeignKey(User, related_name='blocked_users_set', on_delete=models.CASCADE)
    blocked = models.ForeignKey(User, related_name='blocked_by_set', on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('blocker', 'blocked')


class NotificationSettings(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='notification_settings')
    
    # Email settings
    message_email = models.BooleanField(default=True)
    friend_request_email = models.BooleanField(default=True)
    friend_accepted_email = models.BooleanField(default=True)
    
    # Push settings
    message_push = models.BooleanField(default=True)
    friend_request_push = models.BooleanField(default=True)
    friend_accepted_push = models.BooleanField(default=True)

    def __str__(self):
        return f"Settings for {self.user.username}"


class ContactMessage(models.Model):
    TOPIC_CHOICES = (
        ('general', 'General Inquiry'),
        ('support', 'Technical Support'),
        ('feedback', 'Feedback'),
        ('other', 'Other'),
    )
    name = models.CharField(max_length=100)
    email = models.EmailField()
    topic = models.CharField(max_length=20, choices=TOPIC_CHOICES)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Message from {self.name} - {self.topic}"