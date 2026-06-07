from rest_framework import serializers
from .models import ChatMessage, BotQuestion, ChatBot
from apps.accounts.models import Profile
from django.contrib.auth import get_user_model

User = get_user_model()

class UserSerializer(serializers.ModelSerializer):
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "avatar"]

    def get_avatar(self, obj):
        # safely get avatar from Profile, handle missing Profile or image
        profile = Profile.objects.filter(user=obj).first()
        return profile.avatar.url if profile and profile.avatar else None
    

class ChatBotSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChatBot
        fields = ["id", "name", "avatar"]

class BotQuestionSerializer(serializers.ModelSerializer):
    class Meta:
        model = BotQuestion
        fields = ["id", "bot", "question"]


class ChatMessageSerializer(serializers.ModelSerializer):
    sender = serializers.SerializerMethodField()
    reciever = serializers.SerializerMethodField()
    media_url = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()

    class Meta:
        model = ChatMessage
        fields = "__all__"
        read_only_fields = ["date", "id", "expires_at", "sender"]

    def get_sender(self, obj):
        if obj.sender:
            return UserSerializer(obj.sender).data
        return None

    def get_reciever(self, obj):
        if obj.reciever:
            return UserSerializer(obj.reciever).data
        return None

    def get_media_url(self, obj):
        request = self.context.get("request")
        if obj.media_file and request:
            return request.build_absolute_uri(obj.media_file.url)
        return None

    def get_is_expired(self, obj):
        if obj.expires_at:
            from django.utils import timezone
            return timezone.now() > obj.expires_at
        return False
