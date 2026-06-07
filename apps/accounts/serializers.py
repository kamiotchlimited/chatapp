from rest_framework import serializers
from django.contrib.auth import get_user_model
from rest_framework_simplejwt.tokens import RefreshToken
from django.core.cache import cache
import redis
from .models import FriendRequest,ContactMessage
from django.utils import timezone
from datetime import timedelta
import re
import dns.resolver 
from .models import User  
from apps.redis_client import r

User = get_user_model()







class RegisterSerializer(serializers.ModelSerializer):
    password1 = serializers.CharField(write_only=True)
    password2 = serializers.CharField(write_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "gender",
            "area",
            "city",
            "state",
            "country",
            "age",
            "password1",
            "password2",
            "security_question",
            "security_answer",
        ]

    security_question = serializers.CharField(required=True)
    security_answer = serializers.CharField(required=True, write_only=True)

    # ── 1. username must be unique (case-insensitive) ─────────────────────────
    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError(
                "This username is already taken. Please choose another."
            )
        return value

    # ── 2. email must be unique + have a real, reachable domain ───────────────
    def validate_email(self, value):
        value = value.strip().lower()

        # ── 2a. basic format check ────────────────────────────────────────────
        pattern = r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$'
        if not re.match(pattern, value):
            raise serializers.ValidationError(
                "Please enter a valid email address."
            )

        # ── 2b. domain MX record check (does this domain accept email?) ───────
        domain = value.split("@")[1]
        try:
            dns.resolver.resolve(domain, "MX")
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            raise serializers.ValidationError(
                f'The email domain "{domain}" does not appear to exist. '
                "Please check your email address."
            )
        except (dns.resolver.Timeout, dns.exception.DNSException):
            # DNS timed out — don't block registration, just skip the check
            pass

        # ── 2c. duplicate check ───────────────────────────────────────────────
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(
                "An account with this email already exists. "
                "Try logging in instead."
            )

        return value

    # ── 3. passwords must match ───────────────────────────────────────────────
    def validate(self, data):
        if data["password1"] != data["password2"]:
            raise serializers.ValidationError({"password2": "Passwords do not match."})
        return data

    def create(self, validated_data):
        validated_data.pop("password2")
        password = validated_data.pop("password1")
        security_answer = validated_data.pop("security_answer")

        user = User.objects.create_user(
            username=validated_data["username"],
            email=validated_data["email"],
            password=password,
            **{
                k: v
                for k, v in validated_data.items()
                if k not in ["username", "email"]
            },
        )
        
        user.set_security_answer(security_answer)
        user.save()
        return user


class SecurityQuestionSerializer(serializers.ModelSerializer):
    security_answer = serializers.CharField(write_only=True, required=True)
    
    class Meta:
        model = User
        fields = ['security_question', 'security_answer']
    
    def validate_security_question(self, value):
        if not value or len(value.strip()) < 10:
            raise serializers.ValidationError("Security question must be at least 10 characters.")
        return value.strip()
    
    def validate_security_answer(self, value):
        if not value or len(value.strip()) < 3:
            raise serializers.ValidationError("Security answer must be at least 3 characters.")
        return value.strip()
    
    def update(self, instance, validated_data):
        instance.security_question = validated_data['security_question']
        instance.set_security_answer(validated_data['security_answer'])
        instance.save()
        return instance


class PasswordResetRequestSerializer(serializers.Serializer):
    username_or_email = serializers.CharField(required=True)
    
    def validate(self, data):
        username_or_email = data['username_or_email'].strip()
        
        try:
            if '@' in username_or_email:
                user = User.objects.get(email__iexact=username_or_email)
            else:
                user = User.objects.get(username__iexact=username_or_email)
        except User.DoesNotExist:
            raise serializers.ValidationError("User not found.")
        
        if not user.security_question:
            raise serializers.ValidationError("No security question set for this account.")
        
        if user.is_security_locked():
            raise serializers.ValidationError(
                "Account is temporarily locked due to too many failed attempts. "
                "Please try again after 24 hours or contact support."
            )
        
        data['user'] = user
        return data


class SecurityAnswerSerializer(serializers.Serializer):
    username_or_email = serializers.CharField(required=True)
    answer = serializers.CharField(required=True)
    
    def validate(self, data):
        username_or_email = data['username_or_email'].strip()
        answer = data['answer']
        
        try:
            if '@' in username_or_email:
                user = User.objects.get(email__iexact=username_or_email)
            else:
                user = User.objects.get(username__iexact=username_or_email)
        except User.DoesNotExist:
            raise serializers.ValidationError("User not found.")
        
        # Check if locked
        if user.is_security_locked():
            raise serializers.ValidationError(
                "Account is temporarily locked due to too many failed attempts. "
                "Please try again after 24 hours or contact support."
            )
        
        # Check answer
        if not user.check_security_answer(answer):
            user.security_attempts += 1
            
            # Lock after 5 attempts
            if user.security_attempts >= 5:
                user.security_locked_until = timezone.now() + timedelta(hours=24)
                user.save()
                raise serializers.ValidationError(
                    "Too many failed attempts. Account locked for 24 hours. "
                    "Please contact support."
                )
            
            user.save()
            remaining = 5 - user.security_attempts
            raise serializers.ValidationError(
                f"Incorrect answer. {remaining} attempts remaining."
            )
        
        # Success - reset attempts
        user.reset_security_lock()
        
        # Generate temporary password
        import random
        import string
        temp_password = ''.join(random.choices(
            string.ascii_letters + string.digits + "!@#$%^&*", 
            k=10
        ))
        
        user.set_password(temp_password)
        user.is_temporary_password = True
        user.save()
        
        data['temp_password'] = temp_password
        data['user'] = user
        return data


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(required=True)
    new_password = serializers.CharField(required=True, min_length=8)
    confirm_password = serializers.CharField(required=True)
    
    def validate(self, data):
        if data['new_password'] != data['confirm_password']:
            raise serializers.ValidationError("New passwords do not match.")
        
        if data['old_password'] == data['new_password']:
            raise serializers.ValidationError(
                "New password must be different from old password."
            )
        
        return data
    
    def validate_new_password(self, value):
        # Check password complexity
        if not any(c.isupper() for c in value):
            raise serializers.ValidationError(
                "Password must contain at least one uppercase letter."
            )
        if not any(c.islower() for c in value):
            raise serializers.ValidationError(
                "Password must contain at least one lowercase letter."
            )
        if not any(c.isdigit() for c in value):
            raise serializers.ValidationError(
                "Password must contain at least one number."
            )
        return value


class UserSerializer(serializers.ModelSerializer):
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "email",'age', 'area','city','state','country',"gender", "avatar", "is_online", "last_seen"]

    def get_avatar(self, obj):
        request = self.context.get("request")
        if obj.avatar:
            if request:
                return request.build_absolute_uri(obj.avatar.url)
            return obj.avatar.url
        return None


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)

    def validate(self, data):
        from django.contrib.auth import authenticate

        username = data.get("username")
        password = data.get("password")

        # Handle QueryDict from form-encoded requests
        if isinstance(username, list):
            username = username[0]
        if isinstance(password, list):
            password = password[0]

        user = authenticate(username=username, password=password)
        if not user:
            raise serializers.ValidationError("Invalid username or password")

        refresh = RefreshToken.for_user(user)
        return {
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "gender": user.gender,
                "avatar": user.avatar.url if user.avatar else None,
                "is_online": user.is_online,
                "last_seen": user.last_seen,
            },
            "refresh": str(refresh),
            "access": str(refresh.access_token),
        }


class UserListSerializer(serializers.ModelSerializer):
    bio = serializers.CharField(source="profile.bio", read_only=True)
    is_online = serializers.SerializerMethodField()
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "bio",
            "age",
            "area",
            "city",
            "state",
            "country",
            "gender",
            "avatar",
            "is_online",
            "last_seen",
        ]

    def get_is_online(self, obj):
        return r.sismember("active_online_users", str(obj.id))

    def get_avatar(self, obj):
        request = self.context.get("request")
        if obj.avatar:
            if request:
                return request.build_absolute_uri(obj.avatar.url)
            return obj.avatar.url
        return None
    

class FriendRequestSerializer(serializers.ModelSerializer):
    sender = UserSerializer(read_only=True)
    receiver = UserSerializer(read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = FriendRequest
        fields = [
            "id",
            "sender",
            "receiver",
            "status",
            "status_display",
            "created_at",
        ]
        read_only_fields = ["status", "created_at"]


# serializers.py


class UserSearchSerializer(serializers.ModelSerializer):
    avatar = serializers.SerializerMethodField()
    gender = serializers.CharField(source="profile.gender", read_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "avatar", "gender"]

    def get_avatar(self, obj):
        if hasattr(obj, "profile") and obj.profile.avatar:
            request = self.context.get("request")
            if request:
                return request.build_absolute_uri(obj.profile.avatar.url)
            return obj.profile.avatar.url
        return None
    

class ContactMessageSerializer(serializers.ModelSerializer):

    class Meta:
        model  = ContactMessage
        fields = ["id", "name", "email", "topic", "message", "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_name(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError("Please enter your full name.")
        return value

    def validate_message(self, value):
        value = value.strip()
        if len(value) < 10:
            raise serializers.ValidationError("Message is too short. Please give us more detail.")
        return value

    def validate_topic(self, value):
        valid = [c[0] for c in ContactMessage.TOPIC_CHOICES]
        if value not in valid:
            raise serializers.ValidationError("Invalid topic selected.")
        return value