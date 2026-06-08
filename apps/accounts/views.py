from datetime import timezone
import random
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated,AllowAny
from rest_framework.response import Response
from rest_framework import status, permissions
from django.contrib.auth import get_user_model
from .serializers import RegisterSerializer, LoginSerializer, UserSerializer,UserListSerializer,FriendRequestSerializer,UserSearchSerializer,ContactMessageSerializer
from django.contrib.auth import get_user_model, authenticate
from rest_framework_simplejwt.tokens import RefreshToken
from apps.chat.consumers import PresenceConsumer
from django.shortcuts import get_object_or_404
from django.http import JsonResponse
from .models import FriendRequest,Block,NotificationSettings,ContactMessage
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.core.paginator import Paginator
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.utils.crypto import get_random_string
from django.db.models import Q
from apps.chat.models import ChatMessage
from .email_utils import send_friend_request_email,send_friend_accepted_email
from .notifications import send_expo_push_notification
import threading
from django.core.mail import send_mail
from django.conf import settings
from django_ratelimit.decorators import ratelimit
import os
import io
from PIL import Image
from django.core.files.uploadedfile import InMemoryUploadedFile
import logging
logger = logging.getLogger(__name__)


User = get_user_model()
import redis
ATTEMPT_CACHE_PREFIX = "password_reset_attempts_"
MAX_ATTEMPTS = 5
CACHE_TIMEOUT = 3600  # 1 hour lockout

ALLOWED_IMAGE_TYPES    = ["image/jpeg", "image/jpg", "image/png", "application/octet-stream"]
ALLOWED_EXTENSIONS     = [".jpg", ".jpeg", ".png"]
MAX_AVATAR_SIZE_BYTES  = 5 * 1024 * 1024  # 5 MB

def compress_avatar(image_file):
    """
    Resize to max 1200x1200, convert to JPEG at 85% quality.
    Returns a Django-compatible InMemoryUploadedFile.
    """
    img = Image.open(image_file)

    # Resize to max 1200x1200 (keeps aspect ratio)
    img.thumbnail((1200, 1200), Image.LANCZOS)

    # Convert to RGB — handles PNG transparency (RGBA/P modes)
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    output = io.BytesIO()
    img.save(output, format="JPEG", quality=85, optimize=True)
    output.seek(0)

    import uuid
    # Wrap in InMemoryUploadedFile so Django can save it like a normal upload
    return InMemoryUploadedFile(
        file=output,
        field_name="avatar",
        name=f"avatar_{uuid.uuid4().hex[:12]}.jpg",
        content_type="image/jpeg",
        size=output.getbuffer().nbytes,
        charset=None,
    )

from apps.redis_client import r

def get_blocked_ids(user):
    """
    Returns a set of user IDs that should be hidden from this user:
    - users this user has blocked
    - users who have blocked this user
    """
    i_blocked  = Block.objects.filter(blocker=user).values_list("blocked_id", flat=True)
    blocked_me = Block.objects.filter(blocked=user).values_list("blocker_id", flat=True)
    return set(list(i_blocked) + list(blocked_me))


def get_suggestion_cache_key(user_id, filter_type=None, filter_value=None):
    if filter_type and filter_value:
        return f"suggestions:{user_id}:{filter_type}:{filter_value.lower()}"
    return f"suggestions:{user_id}:all"

def notify_user(user_id, message):
    """Helper to send WebSocket notification to a specific user"""
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f"user_{user_id}",
        message
    )
    

def invalidate_suggestion_cache(user_id):
    """Call this when user sends a friend request — wipes all their suggestion cache."""
    from django.core.cache import cache
    # We use a pattern approach — store all active keys for this user
    keys_key = f"suggestions:{user_id}:keys"
    active_keys = cache.get(keys_key) or []
    if active_keys:
        cache.delete_many(active_keys)
    cache.delete(keys_key)
    print(f"🗑️ [SUGGESTIONS CACHE] Invalidated all suggestion keys for user_id={user_id}")


def track_suggestion_key(user_id, cache_key):
    """Track all active cache keys for a user so we can wipe them all at once."""
    keys_key = f"suggestions:{user_id}:keys"
    active_keys = cache.get(keys_key) or []
    if cache_key not in active_keys:
        active_keys.append(cache_key)
    cache.set(keys_key, active_keys, timeout=700) 

@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def register(request):
    """Register new user"""
    from .serializers import RegisterSerializer
    
    serializer = RegisterSerializer(data=request.data)
    if serializer.is_valid():
        user = serializer.save()
        return Response({
            "message": "Registration successful",
            "user_id": user.id,
            "username": user.username
        }, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

# GET /api/auth/check-availability/?username=johndoe
# GET /api/auth/check-availability/?email=john@example.com
# returns: { "available": true } or { "available": false }

@api_view(['GET'])
def check_availability(request):
    username = request.GET.get('username')
    email    = request.GET.get('email')
    if username:
        exists = User.objects.filter(username__iexact=username).exists()
    elif email:
        exists = User.objects.filter(email__iexact=email).exists()
    else:
        return Response({'error': 'No field provided'}, status=400)
    return Response({'available': not exists})


@api_view(['POST', 'GET'])
@permission_classes([IsAuthenticated])
def setup_security_question(request):
    """Setup security question after registration"""
    from .serializers import SecurityQuestionSerializer
    
    user = request.user
    
    # Check if already set
    if request.method == 'GET':
        return Response({
            "has_security_question": bool(user.security_question),
            "security_question": user.security_question if user.security_question else None
        })
    
    # POST - Setup question
    if user.security_question:
        return Response(
            {"error": "Security question already set."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    serializer = SecurityQuestionSerializer(user, data=request.data)
    if serializer.is_valid():
        serializer.save()
        return Response({
            "message": "Security question set successfully."
        })
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def request_password_reset(request):
    """Request password reset - returns security question"""
    from .serializers import PasswordResetRequestSerializer
    
    serializer = PasswordResetRequestSerializer(data=request.data)
    if serializer.is_valid():
        user = serializer.validated_data['user']
        return Response({
            "security_question": user.security_question,
            "username": user.username
        })
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def verify_security_answer(request):
    """Verify security answer and return temporary password"""
    from .serializers import SecurityAnswerSerializer
    
    serializer = SecurityAnswerSerializer(data=request.data)
    if serializer.is_valid():
        return Response({
            "message": "Security answer verified.",
            "temporary_password": serializer.validated_data['temp_password'],
            "note": "Please login with this temporary password and change it immediately."
        })
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def change_password(request):
    """Change password (for users with temporary password or regular users)"""
    from .serializers import ChangePasswordSerializer
    
    user = request.user
    serializer = ChangePasswordSerializer(data=request.data)
    
    if serializer.is_valid():
        old_password = serializer.validated_data['old_password']
        new_password = serializer.validated_data['new_password']
        
        # Verify old password
        if not user.check_password(old_password):
            return Response(
                {"error": "Current password is incorrect."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Set new password
        user.set_password(new_password)
        user.is_temporary_password = False
        user.save()
        
        return Response({
            "message": "Password changed successfully. Please login again."
        })
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def check_temporary_password(request):
    """Check if user is using temporary password"""
    return Response({
        "is_temporary_password": request.user.is_temporary_password
    })




@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@ratelimit(key='ip', rate='5/m', block=True)
def login_view(request):
    email = request.data.get("email")
    password = request.data.get("password")

    if not email or not password:
        return Response({"error": "Email and password required"}, status=400)

    # Authenticate (make sure your backend supports email)
    user = authenticate(email=email, password=password)
    if not user:
        return Response({"error": "Invalid email or password"}, status=400)

    # Update online status if needed
    user.is_online = True
    user.save(update_fields=["is_online"])

    # Generate JWT
    refresh = RefreshToken.for_user(user)

    return Response({
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "gender": getattr(user, "gender", None),
            "is_online": user.is_online,
            "last_seen": getattr(user, "last_seen", None),
            "avatar": request.build_absolute_uri(user.avatar.url) if user.avatar else "",
            "is_staff": user.is_staff,          
            "is_superuser": user.is_superuser
        },
        "refresh": str(refresh),
        "access": str(refresh.access_token)
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def user_list_view(request):
    users = User.objects.exclude(id=request.user.id)
    serializer = UserSerializer(users, many=True, context={"request": request})
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def user_profile(request, user_id):
    """
    Returns user profile data along with online status.
    """
    user = get_object_or_404(User, id=user_id)

    is_online = PresenceConsumer.is_user_online(user.id)

    # Build full avatar URL
    avatar_url = None
    if user.avatar:
        avatar_url = request.build_absolute_uri(user.avatar.url)


    data = {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "gender": getattr(user, "gender", None),
        "is_online": is_online,
        "age": user.age,
        "area": user.area,
        "city": user.city,
        "state": user.state,
        "country": user.country,
        "avatar": avatar_url  # Full URL
    }

    return JsonResponse(data)





@api_view(["POST"])
@permission_classes([IsAuthenticated])
def update_push_token(request):
    token = request.data.get("token")
    if not token:
        return Response({"error": "Token is required"}, status=400)
    
    request.user.expo_push_token = token
    request.user.save(update_fields=["expo_push_token"])
    return Response({"message": "Push token updated successfully"})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def clear_push_token(request):
    request.user.expo_push_token = None
    request.user.save(update_fields=["expo_push_token"])
    return Response({"message": "Push token cleared successfully"})


@api_view(["PUT", "PATCH"])
@permission_classes([IsAuthenticated])
def update_profile(request):
    user = request.user

    # 1. Update fields
    allowed_fields = ["username", "email", "gender", "age", "area", "city", "state", "country"]
    for field in allowed_fields:
        if field in request.data:
            # Handle empty strings or None for numeric/choice fields if needed
            val = request.data[field]
            if field == "age" and (val == "" or val is None):
                val = None
            setattr(user, field, val)

    # 2. Handle avatar upload
    if "avatar" in request.FILES:
        new_avatar = request.FILES["avatar"]

        # 2a. Validate content-type
        if new_avatar.content_type not in ALLOWED_IMAGE_TYPES:
            return Response(
                {"error": "Invalid file type. Only JPG and PNG images are allowed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2b. Validate file extension
        ext = os.path.splitext(new_avatar.name)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            return Response(
                {"error": "Invalid file extension. Allowed: .jpg, .jpeg, .png"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2c. Validate file size
        if new_avatar.size > MAX_AVATAR_SIZE_BYTES:
            return Response(
                {"error": "Image is too large. Maximum allowed size is 5 MB."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2d. Delete old avatar from disk if one exists
        if user.avatar:
            old_path = user.avatar.path
            if os.path.isfile(old_path):
                try:
                    os.remove(old_path)
                except OSError:
                    pass

        # 2e. Compress then assign
        user.avatar = compress_avatar(new_avatar)

    # 3. Save
    user.save()

    # 3b. Broadcast avatar update to presence channel
    if "avatar" in request.FILES:
        try:
            channel_layer = get_channel_layer()
            async_to_sync(channel_layer.group_send)(
                "presence",
                {
                    "type": "avatar_updated",
                    "user_id": user.id,
                    "avatar": request.build_absolute_uri(user.avatar.url) if user.avatar else "",
                }
            )
        except Exception as e:
            logger.error(f"Error broadcasting avatar update: {e}")
    
    # 4. Return updated profile using Serializer for full data consistency
    from .serializers import UserSerializer
    serializer = UserSerializer(user, context={"request": request})
    
    return Response({
        **serializer.data,
        "message": "Profile updated successfully",
    })





@api_view(["GET"])
@permission_classes([IsAuthenticated])
def users_list(request):
    user        = request.user
    blocked_ids = get_blocked_ids(user)

    # ── Exclude already-friends ───────────────────────────────────────────
    # Assumes your Friendship model has sender/receiver or from_user/to_user
    # Adjust the field names to match your actual Friendship model
    friend_ids = FriendRequest.objects.filter(
    Q(sender=user) | Q(receiver=user),
    status="accepted"
    ).values_list("sender_id", "receiver_id")
    # flatten both columns into a single set
    excluded_friend_ids = set()
    for receiver_id, sender_id in friend_ids:
        excluded_friend_ids.add(receiver_id)
        excluded_friend_ids.add(sender_id)
    excluded_friend_ids.discard(user.id)    # make sure we don't exclude ourselves accidentally

    # ── Base queryset ─────────────────────────────────────────────────────
    users = (
        User.objects
        .exclude(id=user.id)
        .exclude(id__in=blocked_ids)
        .exclude(id__in=excluded_friend_ids)
    )

    # ── Filters ───────────────────────────────────────────────────────────
    age     = request.query_params.get("age")
    gender  = request.query_params.get("gender")
    area    = request.query_params.get("area")
    city    = request.query_params.get("city")
    state   = request.query_params.get("state")
    country = request.query_params.get("country")

    if age:
        try:
            users = users.filter(age=int(age))
        except ValueError:
            return Response({"error": "age must be a number"}, status=400)

    if gender:
        users = users.filter(gender__iexact=gender)

    # use iexact for exact location matches (faster than icontains)
    # if you need partial search keep icontains but add db_index=True on those fields
    if area:
        users = users.filter(area__icontains=area)
    if city:
        users = users.filter(city__icontains=city)
    if state:
        users = users.filter(state__icontains=state)
    if country:
        users = users.filter(country__icontains=country)

    # ── Pagination — with guards ──────────────────────────────────────────
    try:
        page      = max(1, int(request.query_params.get("page",      1)))
        page_size = max(1, min(50, int(request.query_params.get("page_size", 20))))
    except (ValueError, TypeError):
        return Response({"error": "page and page_size must be numbers"}, status=400)

    start = (page - 1) * page_size
    end   = start + page_size

    total_count     = users.count()
    paginated_users = users[start:end]

    serializer = UserListSerializer(
        paginated_users, many=True, context={"request": request}
    )

    return Response({
        "users":       serializer.data,
        "page":        page,
        "page_size":   page_size,
        "total_count": total_count,
        "has_more":    end < total_count,
        "total_pages": (total_count + page_size - 1) // page_size,
    })


# @api_view(["POST"])
# @permission_classes([IsAuthenticated])
# def send_friend_request(request):
#     receiver_id = request.data.get("receiver_id")
#     receiver = get_object_or_404(User, id=receiver_id)

#     if receiver == request.user:
#         return Response({"error": "You cannot send request to yourself"}, status=400)

#     if receiver in request.user.friends.all():
#         return Response({"error": "Already friends"}, status=400)

#     friend_request, created = FriendRequest.objects.get_or_create(
#         sender=request.user,
#         receiver=receiver,
#         defaults={"status": "pending"}
#     )

#     if not created:
#         return Response({"error": "Request already sent"}, status=400)

#     # 🔥 WebSocket notify receiver
#     channel_layer = get_channel_layer()
#     async_to_sync(channel_layer.group_send)(
#         f"user_{receiver.id}",
#         {
#             "type": "friend_request_event",
#             "sender_id": request.user.id,
#             "username": request.user.username,
#         }
#     )

#     return Response({"message": "Friend request sent"})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def send_friend_request(request):
    """Send a friend request via HTTP + WebSocket notification"""
    sender = request.user
    receiver_id = request.data.get('receiver_id')
    
    if not receiver_id:
        return Response({'error': 'receiver_id required'}, status=400)
    
    try:
        receiver = User.objects.get(id=receiver_id)
    except User.DoesNotExist:
        return Response({'error': 'User not found'}, status=404)
    
    if receiver == sender:
        return Response({'error': 'Cannot send request to yourself'}, status=400)
    
    if receiver in sender.friends.all():
        return Response({'error': 'Already friends'}, status=400)
    
    is_blocked = Block.objects.filter(
    blocker=request.user,
    blocked=receiver
    ).exists() or Block.objects.filter(
        blocker=receiver,
        blocked=request.user
    ).exists()

    if is_blocked:
        return Response({"error": "Cannot send friend request"}, status=403)

    
    
    # Check if request already exists
    existing = FriendRequest.objects.filter(
        sender=sender,
        receiver=receiver,
        status='pending'
    ).first()
    
    if existing:
        return Response({'error': 'Request already sent'}, status=400)
    
    # Check if there's a request from them to us (auto-accept or handle)
    reverse = FriendRequest.objects.filter(
        sender=receiver,
        receiver=sender,
        status='pending'
    ).first()
    
    if reverse:
        return Response({
            'error': 'They already sent you a request. Check your incoming requests.'
        }, status=400)

    
    
    # Create the request
    friend_request = FriendRequest.objects.create(
        sender=sender,
        receiver=receiver,
        status='pending'
    )
    invalidate_suggestion_cache(request.user.id)


    threading.Thread(
    target=send_friend_request_email,
    args=(sender, receiver),
    daemon=True
    ).start()
    
    # Notify receiver via WebSocket
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f"user_{receiver.id}",
        {
            "type": "friend_request_received_event",
            "request_id": friend_request.id,
            "sender_id": sender.id,
            "sender_username": sender.username,
            "sender_avatar": sender.avatar.url if sender.avatar else None,
        }
    )
    
    # Notify receiver via Push
    notif_settings = getattr(receiver, 'notification_settings', None)
    push_enabled = notif_settings.friend_request_push if notif_settings else True

    if push_enabled and receiver.expo_push_token:
        threading.Thread(
            target=send_expo_push_notification,
            args=(
                receiver.expo_push_token,
                "New Friend Request",
                f"{sender.username} sent you a friend request!",
                {"type": "friend_request"}
            ),
            daemon=True
        ).start()
    
    return Response({
        'success': True,
        'request_id': friend_request.id,
        'message': 'Friend request sent'
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def accept_friend_request(request):
    """Accept a friend request via HTTP + WebSocket notification"""
    receiver = request.user
    request_id = request.data.get('request_id')
    
    if not request_id:
        # Try sender_id for backward compatibility
        sender_id = request.data.get('sender_id')
        if sender_id:
            try:
                friend_request = FriendRequest.objects.get(
                    sender_id=sender_id,
                    receiver=receiver,
                    status='pending'
                )
            except FriendRequest.DoesNotExist:
                return Response({'error': 'Request not found'}, status=404)
        else:
            return Response({'error': 'request_id or sender_id required'}, status=400)
    else:
        try:
            friend_request = FriendRequest.objects.get(
                id=request_id,
                receiver=receiver,
                status='pending'
            )
        except FriendRequest.DoesNotExist:
            return Response({'error': 'Request not found'}, status=404)
    
    sender = friend_request.sender
    
    # Update request status
    friend_request.status = 'accepted'
    friend_request.save()
    
    # Add to friends (both ways)
    receiver.friends.add(sender)
    sender.friends.add(receiver)

    threading.Thread(
    target=send_friend_accepted_email,
    args=(sender, receiver),   # sender=original requester, receiver=acceptor
    daemon=True
    ).start()
    
    # Notify sender via WebSocket that their request was accepted
    notify_user(sender.id, {
        'type': 'friend_request_accepted_event',
        'user_id': receiver.id,
        'username': receiver.username,
        'avatar': receiver.avatar.url if receiver.avatar else None,
    })

    # Notify sender via Push
    notif_settings = getattr(sender, 'notification_settings', None)
    push_enabled = notif_settings.friend_accepted_push if notif_settings else True

    if push_enabled and sender.expo_push_token:
        threading.Thread(
            target=send_expo_push_notification,
            args=(
                sender.expo_push_token,
                "Friend Request Accepted",
                f"{receiver.username} accepted your friend request!",
                {"type": "friend_accepted"}
            ),
            daemon=True
        ).start()
    
    return Response({
        'success': True,
        'message': 'Friend request accepted',
        'friend': {
            'id': sender.id,
            'username': sender.username
        }
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def decline_friend_request(request):
    """Decline a friend request via HTTP + WebSocket notification"""
    receiver = request.user
    request_id = request.data.get('request_id')
    
    if not request_id:
        sender_id = request.data.get('sender_id')
        if sender_id:
            try:
                friend_request = FriendRequest.objects.get(
                    sender_id=sender_id,
                    receiver=receiver,
                    status='pending'
                )
            except FriendRequest.DoesNotExist:
                return Response({'error': 'Request not found'}, status=404)
        else:
            return Response({'error': 'request_id or sender_id required'}, status=400)
    else:
        try:
            friend_request = FriendRequest.objects.get(
                id=request_id,
                receiver=receiver,
                status='pending'
            )
        except FriendRequest.DoesNotExist:
            return Response({'error': 'Request not found'}, status=404)
    
    sender = friend_request.sender
    
    # Update request status
    friend_request.status = 'declined'
    friend_request.save()
    
    # Notify sender via WebSocket that their request was declined
    notify_user(sender.id, {
        'type': 'friend_request_declined_event',
        'user_id': receiver.id,
        'username': receiver.username,
    })
    
    return Response({
        'success': True,
        'message': 'Friend request declined'
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def friend_list(request):
    user = request.user

    # ── Input validation ──────────────────────────────────────────────────
    try:
        friends_page       = max(1, int(request.query_params.get("friends_page",       1)))
        friends_page_size  = max(1, min(50, int(request.query_params.get("friends_page_size",  20))))
        requests_page      = max(1, int(request.query_params.get("requests_page",      1)))
        requests_page_size = max(1, min(50, int(request.query_params.get("requests_page_size", 20))))
        sent_page          = max(1, int(request.query_params.get("sent_page",          1)))
        sent_page_size     = max(1, min(50, int(request.query_params.get("sent_page_size",     20))))
    except (ValueError, TypeError):
        return Response({"error": "page parameters must be valid numbers"}, status=400)

    # ── Blocked IDs — single query, both directions ───────────────────────
    raw_blocks   = Block.objects.filter(Q(blocker=user) | Q(blocked=user)).values_list("blocker_id", "blocked_id")
    excluded_ids = {uid for pair in raw_blocks for uid in pair} - {user.id}

    # ── Friends — query FriendRequest directly, no M2M join ──────────────
    accepted_friends = (
        FriendRequest.objects
        .filter(
            Q(sender=user) | Q(receiver=user),
            status="accepted"
        )
        .exclude(Q(sender_id__in=excluded_ids) | Q(receiver_id__in=excluded_ids))
        .select_related("sender", "receiver")
        .only(
            "id",
            "sender__id",   "sender__username",   "sender__avatar",
            "receiver__id", "receiver__username", "receiver__avatar",
        )
        .order_by("sender__username")
    )
    friends_paginator = Paginator(accepted_friends, friends_page_size)
    friends_page_obj  = friends_paginator.get_page(friends_page)

    # ── Received requests ─────────────────────────────────────────────────
    all_received = (
        FriendRequest.objects
        .filter(receiver=user, status="pending")
        .exclude(sender_id__in=excluded_ids)
        .select_related("sender")
        .only(
            "id",
            "sender__id", "sender__username", "sender__avatar",
        )
        .order_by("-created_at")
    )
    received_paginator = Paginator(all_received, requests_page_size)
    received_page_obj  = received_paginator.get_page(requests_page)

    # ── Sent requests ─────────────────────────────────────────────────────
    all_sent = (
        FriendRequest.objects
        .filter(sender=user, status="pending")
        .exclude(receiver_id__in=excluded_ids)
        .select_related("receiver")
        .only(
            "id",
            "receiver__id", "receiver__username", "receiver__avatar",
        )
        .order_by("-created_at")
    )
    sent_paginator = Paginator(all_sent, sent_page_size)
    sent_page_obj  = sent_paginator.get_page(sent_page)

    # ── Avatar helper ─────────────────────────────────────────────────────
    def get_avatar_url(user_obj):
        if user_obj.avatar:
            try:
                return request.build_absolute_uri(user_obj.avatar.url)
            except Exception:
                return None
        return None

    return Response({
        # ── friends ───────────────────────────────────────────────────────
        "friends": [
            {
                "id":       other.id,
                "username": other.username,
                "avatar":   get_avatar_url(other),
                "age":      other.age,
                "gender":   other.gender,
                "area":     other.area,
                "city":     other.city,
                "state":    other.state,
                "country":  other.country,
            }
            for req in friends_page_obj
            for other in [req.receiver if req.sender_id == user.id else req.sender]
        ],
        "friends_page":      friends_page,
        "friends_page_size": friends_page_size,
        "friends_total":     friends_paginator.count,
        "friends_has_more":  friends_page_obj.has_next(),

        # ── received requests ─────────────────────────────────────────────
        "received_requests": [
            {
                "id":              req.id,
                "sender_id":       req.sender.id,
                "sender_username": req.sender.username,
                "sender_avatar":   get_avatar_url(req.sender),
                "sender_age":      req.sender.age,
                "sender_gender":   req.sender.gender,
                "sender_area":     req.sender.area,
                "sender_city":     req.sender.city,
                "sender_state":    req.sender.state,
                "sender_country":  req.sender.country,
            }
            for req in received_page_obj
        ],
        "requests_page":      requests_page,
        "requests_page_size": requests_page_size,
        "requests_total":     received_paginator.count,
        "requests_has_more":  received_page_obj.has_next(),

        # ── sent requests ─────────────────────────────────────────────────
        "sent_requests": [
            {
                "id":                req.id,
                "receiver_id":       req.receiver.id,
                "receiver_username": req.receiver.username,
                "receiver_avatar":   get_avatar_url(req.receiver),
                "receiver_age":      req.receiver.age,
                "receiver_gender":   req.receiver.gender,
                "receiver_area":     req.receiver.area,
                "receiver_city":     req.receiver.city,
                "receiver_state":    req.receiver.state,
                "receiver_country":  req.receiver.country,
            }
            for req in sent_page_obj
        ],
        "sent_page":      sent_page,
        "sent_page_size": sent_page_size,
        "sent_total":     sent_paginator.count,
        "sent_has_more":  sent_page_obj.has_next(),
    })

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def accepted_requests_history(request):
    limit = int(request.GET.get("limit", 20))
    offset = int(request.GET.get("offset", 0))

    accepted = FriendRequest.objects.filter(
        sender=request.user,
        status="accepted"
    ).select_related("receiver").order_by("-accepted_at", "-created_at")

    total = accepted.count()
    page_items = accepted[offset:offset + limit]

    data = [
        {
            "id": req.id,
            "user_id": req.receiver.id,
            "username": req.receiver.username,
            "avatar": request.build_absolute_uri(req.receiver.avatar.url) if req.receiver.avatar else None,
            "accepted_at": req.accepted_at or req.created_at,
        }
        for req in page_items
    ]

    return Response({
        "results": data,
        "total": total,
        "has_more": (offset + limit) < total,
        "next_offset": offset + limit,
    })

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def user_detail(request, user_id):
    user = get_object_or_404(User, id=user_id)
    serializer = UserSerializer(user)
    return Response(serializer.data)




@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def forgot_password(request):
    """Step 1: Find user by username or email and return security question"""
    identifier = request.data.get('identifier', '').strip()
    
    if not identifier:
        return Response(
            {"error": "Please provide username or email."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Find user by username or email
    try:
        if '@' in identifier:
            user = User.objects.get(email__iexact=identifier)
        else:
            user = User.objects.get(username__iexact=identifier)
    except User.DoesNotExist:
        # Return generic error to prevent user enumeration
        return Response(
            {"error": "Account not found."},
            status=status.HTTP_404_NOT_FOUND
        )
    
    # Check if user has security question set
    if not user.security_question:
        return Response(
            {"error": "Security question not set for this account. Please contact support."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Check if user is locked out
    cache_key = f"{ATTEMPT_CACHE_PREFIX}{user.id}"
    attempts = cache.get(cache_key, 0)
    
    if attempts >= MAX_ATTEMPTS:
        return Response(
            {"error": "Too many failed attempts. Please try again after 1 hour."},
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )
    
    return Response({
        "security_question": user.security_question,
        "attempts_left": MAX_ATTEMPTS - attempts
    })


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def verify_security_answer(request):
    """Step 2: Verify security answer and reset password"""
    identifier = request.data.get('identifier', '').strip()
    answer = request.data.get('security_answer', '').strip()
    
    if not identifier or not answer:
        return Response(
            {"error": "Identifier and answer are required."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Find user
    try:
        if '@' in identifier:
            user = User.objects.get(email__iexact=identifier)
        else:
            user = User.objects.get(username__iexact=identifier)
    except User.DoesNotExist:
        return Response(
            {"error": "Invalid request."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Check if locked out
    if user.security_locked_until and user.security_locked_until > timezone.now():
        return Response(
            {"error": "Account locked. Please try again later.", "attempts_left": 0},
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )
    
    # Check attempts (using model field or cache)
    if user.security_attempts >= MAX_ATTEMPTS:
        return Response(
            {"error": "Too many failed attempts.", "attempts_left": 0},
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )
    
    # Verify answer using the model's method (handles hashing!)
    is_correct = user.check_security_answer(answer)
    
    if not is_correct:
        # Increment attempts
        user.security_attempts += 1
        
        # Lock account if max attempts reached
        if user.security_attempts >= MAX_ATTEMPTS:
            user.security_locked_until = timezone.now() + timezone.timedelta(hours=1)
        
        user.save(update_fields=['security_attempts', 'security_locked_until'])
        
        remaining = MAX_ATTEMPTS - user.security_attempts
        
        return Response({
            "error": "Incorrect answer.",
            "attempts_left": max(0, remaining)
        }, status=status.HTTP_400_BAD_REQUEST)
    
    # Success - reset attempts and generate new password
    user.security_attempts = 0
    user.security_locked_until = None
    
    # Generate new password
    new_password = get_random_string(length=12)
    user.password = make_password(new_password)
    user.is_temporary_password = True  # Flag so you can force change on login
    user.save(update_fields=['security_attempts', 'security_locked_until', 'password', 'is_temporary_password'])
    
    return Response({
        "message": "Password reset successful.",
        "new_password": new_password
    })

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def change_password(request):
    """Change user password"""
    user = request.user
    current_password = request.data.get('current_password')
    new_password = request.data.get('new_password')
    
    if not user.check_password(current_password):
        return Response({"error": "Current password is incorrect"}, status=400)
    
    user.set_password(new_password)
    user.save()
    
    return Response({"message": "Password changed successfully"})

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def delete_account(request):
    """Delete user account permanently"""
    user = request.user
    password = request.data.get('password')
    confirmation = request.data.get('confirmation')
    
    if confirmation != "DELETE MY ACCOUNT":
        return Response({"error": "Invalid confirmation"}, status=400)
    
    if not user.check_password(password):
        return Response({"error": "Password is incorrect"}, status=400)
    
    # 1. Clean up user's avatar file from disk
    if user.avatar:
        try:
            if os.path.isfile(user.avatar.path):
                os.remove(user.avatar.path)
        except Exception:
            pass

    # 2. Clean up profile's avatar file from disk
    try:
        if hasattr(user, 'profile') and user.profile.avatar:
            if os.path.isfile(user.profile.avatar.path):
                os.remove(user.profile.avatar.path)
    except Exception:
        pass

    # 3. Delete all chat messages involving this user (and their media files from disk)
    from apps.chat.models import ChatMessage
    messages = ChatMessage.objects.filter(Q(sender=user) | Q(reciever=user))
    for msg in messages:
        try:
            msg.delete_media_files()
        except Exception:
            pass
    messages.delete()
    
    # 4. Permanently delete the user (cascades Profiles, FriendRequests, Blocks, etc.)
    user.delete()
    return Response({"message": "Account deleted successfully"})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def search_users(request):
    query = request.GET.get("q", "").strip()
    user  = request.user

    if not query:
        return Response([])

    blocked_ids = get_blocked_ids(user)

    users = (
        User.objects
        .filter(Q(username__icontains=query))
        .exclude(id=user.id)
        .exclude(id__in=blocked_ids)   # ← exclude blocked in both directions
    )

    friend_ids  = set(user.friends.values_list("id", flat=True))
    pending_ids = set(
        FriendRequest.objects
        .filter(sender=user, status="pending")
        .values_list("receiver_id", flat=True)
    )

    response_data = []
    for u in users:
        response_data.append({
            "id":           u.id,
            "username":     u.username,
            "avatar":       request.build_absolute_uri(u.profile.avatar.url)
                            if hasattr(u, "profile") and u.profile.avatar else None,
            "gender":       u.gender,
            "is_friend":    u.id in friend_ids,
            "pending_sent": u.id in pending_ids,
        })

    return Response(response_data)




@api_view(["GET"])
@permission_classes([IsAuthenticated])
def suggested_users(request):
    user = request.user

    # ── Input validation ──────────────────────────────────────────────────
    try:
        batch = max(1, int(request.GET.get("batch", 1)))
    except (ValueError, TypeError):
        return Response({"error": "batch must be a number"}, status=400)

    if not user.gender:
        return Response({"results": [], "has_more": False, "batch": batch})

    # ── Filters ───────────────────────────────────────────────────────────
    filter_city    = request.GET.get("city",    "").strip()
    filter_state   = request.GET.get("state",   "").strip()
    filter_country = request.GET.get("country", "").strip()

    if filter_city:
        filter_type, filter_value = "city",    filter_city
    elif filter_state:
        filter_type, filter_value = "state",   filter_state
    elif filter_country:
        filter_type, filter_value = "country", filter_country
    else:
        filter_type, filter_value = None, None

    opposite_gender = "female" if user.gender == "male" else "male"
    BATCH_SIZE      = 50
    TTL             = 600
    cache_key       = get_suggestion_cache_key(user.id, filter_type, filter_value)

    # ── Try cache first ───────────────────────────────────────────────────
    cached_pool = cache.get(cache_key)

    if cached_pool is None:
        logger.info("suggestions cache miss | user_id=%s key=%s", user.id, cache_key)

        # single call — reuse across all excludes below
        blocked_ids = get_blocked_ids(user)

        # accepted friends via FriendRequest — no M2M join
        friend_ids = FriendRequest.objects.filter(
            Q(sender=user) | Q(receiver=user),
            status="accepted"
        ).values_list("sender_id", "receiver_id")
        excluded_friend_ids = {uid for pair in friend_ids for uid in pair} - {user.id}

        # pending sent requests
        pending_sent_ids = FriendRequest.objects.filter(
            sender=user, status="pending"
        ).values_list("receiver_id", flat=True)

        users = (
            User.objects
            .filter(gender=opposite_gender)
            .exclude(id=user.id)
            .exclude(id__in=blocked_ids)
            .exclude(id__in=excluded_friend_ids)
            .exclude(id__in=pending_sent_ids)
            .only("id", "username", "avatar", "gender", "city", "state", "country")
        )

        if filter_type == "city":
            users = users.filter(city__iexact=filter_value)
        elif filter_type == "state":
            users = users.filter(state__iexact=filter_value)
        elif filter_type == "country":
            users = users.filter(country__iexact=filter_value)

        # build absolute uri prefix once — not inside the loop
        base_url = request.build_absolute_uri("/")

        def build_avatar_url(avatar):
            if not avatar:
                return None
            url = avatar.url
            # if already absolute just return it
            if url.startswith("http"):
                return url
            return base_url.rstrip("/") + url

        user_list = [
            {
                "id":           u.id,
                "username":     u.username,
                "avatar":       build_avatar_url(u.avatar),
                "gender":       u.gender,
                "city":         u.city    or "",
                "state":        u.state   or "",
                "country":      u.country or "",
                "is_friend":    False,
                "pending_sent": False,
            }
            for u in users.iterator()   # stream rows instead of loading all into RAM
        ]

        random.shuffle(user_list)
        cache.set(cache_key, user_list, timeout=TTL)
        track_suggestion_key(user.id, cache_key)
        cached_pool = user_list

        logger.info(
            "suggestions cache set | user_id=%s | count=%d | ttl=%ds",
            user.id, len(user_list), TTL
        )

    else:
        logger.info(
            "suggestions cache hit | user_id=%s | key=%s | pool_size=%d",
            user.id, cache_key, len(cached_pool)
        )
        # filter out anyone blocked since the cache was built
        # one call here — not two like before
        blocked_ids = get_blocked_ids(user)
        if blocked_ids:
            cached_pool = [u for u in cached_pool if u["id"] not in blocked_ids]

    # ── Paginate from cache ───────────────────────────────────────────────
    total      = len(cached_pool)
    start      = (batch - 1) * BATCH_SIZE
    end        = start + BATCH_SIZE
    page_items = cached_pool[start:end]
    has_more   = end < total

    # reshuffle when pool is exhausted so infinite scroll keeps working
    if not has_more and total > 0:
        logger.info("suggestions pool exhausted, reshuffling | user_id=%s", user.id)
        reshuffled = cached_pool.copy()
        random.shuffle(reshuffled)
        cache.set(cache_key, reshuffled, timeout=TTL)

    return Response({
        "results":       page_items,
        "has_more":      has_more,
        "batch":         batch,
        "total_pool":    total,
        "active_filter": filter_type,
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def block_user(request):
    user = request.user
    user_id_to_block = request.data.get("user_id")

    if not user_id_to_block:
        return Response({"error": "User ID required"}, status=400)

    try:
        user_to_block = User.objects.get(id=user_id_to_block)
    except User.DoesNotExist:
        return Response({"error": "User not found"}, status=404)

    if user == user_to_block:
        return Response({"error": "You cannot block yourself"}, status=400)

    # Create block
    Block.objects.get_or_create(
        blocker=user,
        blocked=user_to_block
    )

    # Delete conversation between both users
    ChatMessage.objects.filter(
        sender__in=[user, user_to_block],
        reciever__in=[user, user_to_block]
    ).delete()

    # Remove friend relationship
    FriendRequest.objects.filter(
        sender__in=[user, user_to_block],
        receiver__in=[user, user_to_block],
        status="accepted"
    ).delete()

    # Remove pending requests
    FriendRequest.objects.filter(
        sender__in=[user, user_to_block],
        receiver__in=[user, user_to_block]
    ).delete()

    return Response({"message": "User blocked successfully"})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def unblock_user(request):
    user = request.user
    user_id = request.data.get("user_id")

    Block.objects.filter(
        blocker=user,
        blocked_id=user_id
    ).delete()

    return Response({"message": "User unblocked"})



@api_view(["POST"])
@permission_classes([IsAuthenticated])
def clear_conversation(request):
    user = request.user
    other_user_id = request.data.get("user_id")

    if not other_user_id:
        return Response({"error": "user_id is required"}, status=400)

    try:
        other_user = User.objects.get(id=other_user_id)
    except User.DoesNotExist:
        return Response({"error": "User not found"}, status=404)

    from django.db.models import Q
    messages = ChatMessage.objects.filter(
        Q(sender__in=[user, other_user], reciever__in=[user, other_user]) |
        Q(user__in=[user, other_user], reciever__in=[user, other_user], message_type="bot")
    )
    for msg in messages:
        msg.delete_media_files()

    deleted_count, _ = messages.delete()

    return Response({
        "success": True,
        "deleted_count": deleted_count,
        "message": "Conversation cleared successfully"
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def blocked_users_list(request):
    user = request.user

    blocks = (
        Block.objects
        .filter(blocker=user)
        .select_related("blocked")
        .order_by("-created_at")
    )

    data = []
    for block in blocks:
        blocked_user = block.blocked
        avatar = None
        if hasattr(blocked_user, "avatar") and blocked_user.avatar:
            avatar = request.build_absolute_uri(blocked_user.avatar.url)

        data.append({
            "block_id":      block.id,
            "user_id":       blocked_user.id,
            "username":      blocked_user.username,
            "avatar":        avatar,
            "blocked_since": block.created_at.isoformat(),
        })

    return Response({
        "blocked_users": data,
        "total": len(data),
    })

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def block_user_view(request):
    user = request.user
    user_id_to_block = request.data.get("user_id")

    if not user_id_to_block:
        return Response({"error": "user_id is required"}, status=400)

    try:
        user_to_block = User.objects.get(id=user_id_to_block)
    except User.DoesNotExist:
        return Response({"error": "User not found"}, status=404)

    if user.id == user_to_block.id:
        return Response({"error": "You cannot block yourself"}, status=400)

    # 1. Create Block record
    Block.objects.get_or_create(blocker=user, blocked=user_to_block)

    return Response({
        "success": True,
        "message": "User blocked successfully",
        "blocked_user_id": int(user_id_to_block),
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def unblock_user_view(request):
    user = request.user
    user_id_to_unblock = request.data.get("user_id")

    if not user_id_to_unblock:
        return Response({"error": "user_id is required"}, status=400)

    deleted_count, _ = Block.objects.filter(
        blocker=user,
        blocked_id=user_id_to_unblock
    ).delete()

    if deleted_count == 0:
        return Response({"error": "This user is not blocked"}, status=404)

    return Response({
        "success": True,
        "message": "User unblocked successfully",
        "unblocked_user_id": int(user_id_to_unblock),
    })





@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_notification_settings(request):
    settings_obj, _ = NotificationSettings.objects.get_or_create(
        user=request.user
    )
    return Response({
        "friend_request_email":  settings_obj.friend_request_email,
        "friend_accepted_email": settings_obj.friend_accepted_email,
        "message_email":         settings_obj.message_email,
        "friend_request_push":   settings_obj.friend_request_push,
        "friend_accepted_push":  settings_obj.friend_accepted_push,
        "message_push":          settings_obj.message_push,
    })


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_notification_settings(request):
    settings_obj, _ = NotificationSettings.objects.get_or_create(
        user=request.user
    )

    fields = [
        "friend_request_email", "friend_accepted_email", "message_email",
        "friend_request_push", "friend_accepted_push", "message_push"
    ]
    for field in fields:
        if field in request.data:
            setattr(settings_obj, field, bool(request.data[field]))

    settings_obj.save()

    return Response({
        "success": True,
        "friend_request_email":  settings_obj.friend_request_email,
        "friend_accepted_email": settings_obj.friend_accepted_email,
        "message_email":         settings_obj.message_email,
        "friend_request_push":   settings_obj.friend_request_push,
        "friend_accepted_push":  settings_obj.friend_accepted_push,
        "message_push":          settings_obj.message_push,
    })

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def logout_view(request):
    # ← add these two lines before your existing logout logic
    request.user.is_online = False
    request.user.last_seen = timezone.now()
    request.user.save(update_fields=["is_online", "last_seen"])

    # ... rest of your existing logout code (token blacklist etc)


@api_view(["POST"])
@permission_classes([AllowAny])
def contact_submit(request):
    """
    POST /api/contact/
    Body: { name, email, topic, message }
    """
    serializer = ContactMessageSerializer(data=request.data)

    if not serializer.is_valid():
        return Response(
            {"errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # ── save to database ──────────────────────────────────────────────────────
    contact = serializer.save()

    # ── optional: send notification email to yourself ─────────────────────────
    # Remove the try/except block entirely if you don't need email notifications
    try:
        send_mail(
            subject=f"[MyHoodMeet Contact] [{contact.topic.upper()}] from {contact.name}",
            message=(
                f"Name:    {contact.name}\n"
                f"Email:   {contact.email}\n"
                f"Topic:   {contact.get_topic_display()}\n"
                f"Date:    {contact.created_at:%Y-%m-%d %H:%M}\n\n"
                f"Message:\n{contact.message}"
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[settings.CONTACT_NOTIFICATION_EMAIL],  # set this in settings.py
            fail_silently=True,  # won't crash if email isn't configured
        )
    except Exception:
        pass  # email is optional — form still saves fine without it

    return Response(
        {"message": "Thank you! We've received your message and will reply soon."},
        status=status.HTTP_201_CREATED,
    )


