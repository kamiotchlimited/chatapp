from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated,AllowAny,IsAdminUser
from rest_framework.response import Response
from django.db.models import Q
from django.contrib.auth.models import User
from .models import ChatMessage,ChatBotSession,ChatBot,BotQuestion
from .models import BotPackage, UserBotAccess, BotPurchase
from .serializers import ChatMessageSerializer,BotQuestionSerializer,ChatBotSerializer
from django.contrib.auth import get_user_model
import random
from django.core.paginator import Paginator
from django.db.models import Q, Max, Count
from rest_framework.pagination import PageNumberPagination
from apps.accounts.models import Block
from django.utils import timezone
from django.core.cache import cache
import requests
import uuid
from django.utils import timezone
from decouple import config
from django.core.files.base import ContentFile
import os
import time
import subprocess
import tempfile

def transcode_to_aac(upload_file):
    """
    Converts any audio file (webm/opus, ogg, wav, mp3, mp4 with wrong codec)
    to AAC inside an mp4 container using ffmpeg.

    This guarantees every voice message stored on the server is playable on
    both iOS Safari (requires AAC) and Android Chrome (plays anything).

    Returns (ContentFile, "audio/mp4") on success, or the original file on failure.
    """
    original_suffix = os.path.splitext(upload_file.name)[-1] or ".audio"

    tmp_in_fd,  tmp_in_path  = tempfile.mkstemp(suffix=original_suffix)
    tmp_out_fd, tmp_out_path = tempfile.mkstemp(suffix=".mp4")
    os.close(tmp_in_fd)
    os.close(tmp_out_fd)

    try:
        # Write uploaded bytes to temp input file
        with open(tmp_in_path, "wb") as f:
            for chunk in upload_file.chunks():
                f.write(chunk)

        # Transcode to AAC/mp4
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",  tmp_in_path,
                "-vn",
                "-acodec", "aac",
                "-b:a", "64k",
                "-movflags", "faststart",
                tmp_out_path,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )

        out_filename = f"voice_{int(time.time())}.mp4"
        with open(tmp_out_path, "rb") as f:
            content = f.read()

        return ContentFile(content, name=out_filename), "audio/mp4"

    except FileNotFoundError:
        print("WARNING: ffmpeg not found. Voice messages will not be transcoded.")
        upload_file.seek(0)
        return upload_file, upload_file.content_type

    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode(errors="replace") if e.stderr else ""
        print(f"WARNING: ffmpeg transcoding failed.\nstderr: {stderr}")
        upload_file.seek(0)
        return upload_file, upload_file.content_type

    except subprocess.TimeoutExpired:
        print("WARNING: ffmpeg transcoding timed out.")
        upload_file.seek(0)
        return upload_file, upload_file.content_type

    except Exception as e:
        print(f"WARNING: Unexpected transcoding error: {e}")
        upload_file.seek(0)
        return upload_file, upload_file.content_type

    finally:
        for path in (tmp_in_path, tmp_out_path):
            try:
                os.unlink(path)
            except OSError:
                pass

User = get_user_model()  # <- ensures we use accounts.User

PAYSTACK_SECRET_KEY = config("PAYSTACK_SECRET_KEY", default="")
PAYSTACK_PUBLIC_KEY = config("PAYSTACK_PUBLIC_KEY", default="")
FRONTEND_URL        = "http://localhost:5173"

class BotPagination(PageNumberPagination):
    page_size = 5
    page_size_query_param = "page_size"
    max_page_size = 50



def get_message_preview(msg):
    previews = {
        "image": "📷 Photo",
        "video": "🎬 Video",
        "voice": "🎤 Voice message",
        "bot":   "🤖 Bot question",
    }
    return previews.get(msg.message_type, msg.message or "")


  # if using Postgres

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def inbox(request):
    user     = request.user
    page     = max(1, int(request.query_params.get("page",      1)))
    page_size = min(50, int(request.query_params.get("page_size", 20)))

    # ── Step 1: Get the ID of the latest message per chat partner ─────────
    # We use a subquery to find the MAX id (not date — id is safer for ties)
    # for each unique pair involving this user.
    # We normalise the pair so (A,B) and (B,A) are the same conversation.

    latest_msg_ids = (
        ChatMessage.objects
        .filter(Q(sender=user) | Q(reciever=user))
        .exclude(message_type="bot")          # bots don't belong in inbox preview
        .values(
            # normalise pair: always smallest id first so A↔B = B↔A
            "sender", "reciever"
        )
        .annotate(latest_id=Max("id"))        # MAX(id) is faster than MAX(date)
        .values_list("latest_id", flat=True)
    )

    # ── Step 2: Fetch those messages with related objects in ONE query ─────
    last_messages = (
        ChatMessage.objects
        .filter(id__in=latest_msg_ids)
        .select_related("sender", "reciever")
        .order_by("-id")                      # newest first
    )

    # ── Step 3: Deduplicate by chat partner in Python (cheap, small set) ──
    # Because (A→B) and (B→A) both appear, keep only one per partner.
    seen_partners = set()
    deduped       = []

    for msg in last_messages:
        partner_id = msg.reciever_id if msg.sender_id == user.id else msg.sender_id
        if partner_id in seen_partners:
            continue
        seen_partners.add(partner_id)
        deduped.append((msg, partner_id))

    total = len(deduped)

    # ── Step 4: Paginate NOW before hitting DB again ───────────────────────
    start  = (page - 1) * page_size
    end    = start + page_size
    paged  = deduped[start:end]

    if not paged:
        return Response({
            "conversations": [],
            "page": page, "page_size": page_size,
            "total": total, "has_more": False,
        })

    # ── Step 5: Batch fetch unread counts — ONE query for all partners ─────
    partner_ids = [pid for _, pid in paged]

    unread_counts = (
        ChatMessage.objects
        .filter(sender_id__in=partner_ids, reciever=user, is_read=False)
        .values("sender_id")
        .annotate(count=Count("id"))
    )
    unread_map = {row["sender_id"]: row["count"] for row in unread_counts}

    # ── Step 6: Build response ─────────────────────────────────────────────
    conversations = []
    for msg, partner_id in paged:
        other = msg.reciever if msg.sender_id == user.id else msg.sender

        avatar_url = ""
        if other.avatar:
            try:    avatar_url = request.build_absolute_uri(other.avatar.url)
            except: pass

        media_url = thumbnail_url = None
        if msg.media_file:
            try:    media_url = request.build_absolute_uri(msg.media_file.url)
            except: pass
        if msg.media_thumbnail:
            try:    thumbnail_url = request.build_absolute_uri(msg.media_thumbnail.url)
            except: pass

        conversations.append({
            "id":           msg.id,
            "other_user": {
                "id":       other.id,
                "username": other.username,
                "avatar":   avatar_url,
            },
            "message":         msg.message,
            "message_type":    msg.message_type,
            "message_preview": get_message_preview(msg),
            "media_url":       media_url,
            "thumbnail_url":   thumbnail_url,
            "media_duration":  msg.media_duration,
            "expires_at":      str(msg.expires_at) if msg.expires_at else None,
            "date":            msg.date,
            "unread_count":    unread_map.get(partner_id, 0),
            "is_sender":       msg.sender_id == user.id,
            "is_read":         msg.is_read,
        })

    return Response({
        "conversations": conversations,
        "page":          page,
        "page_size":     page_size,
        "total":         total,
        "has_more":      end < total,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def inbox_unread_count(request):
    user      = request.user
    cache_key = f"unread_count_{user.id}"

    count = cache.get(cache_key)
    if count is None:
        count = ChatMessage.objects.filter(
            reciever=user,
            is_read=False
        ).count()
        cache.set(cache_key, count, timeout=10)  # cache for 10 seconds

    return Response({"unread_count": count})




@api_view(["POST"])
@permission_classes([IsAuthenticated])
def mark_messages_read(request):
    chat_partner_id = request.data.get("chat_partner_id")
    if not chat_partner_id:
        return Response({"error": "chat_partner_id required"}, status=400)

    updated_count = ChatMessage.objects.filter(
        sender_id=chat_partner_id,
        reciever=request.user,
        is_read=False
    ).update(is_read=True)

    # Invalidate the cached unread count so the navbar badge updates immediately
    if updated_count > 0:
        cache.delete(f"unread_count_{request.user.id}")

    return Response({"success": True, "updated_count": updated_count})




@api_view(["GET"])
@permission_classes([IsAuthenticated])
def chat_detail(request, user_id):
    before_id = request.GET.get("before_id", None)
    limit = int(request.GET.get("limit", 20))

    # ── Regular messages between the two users ──
    # ── Bot messages scoped to this chat pair using user + reciever fields ──
    #    After the consumer fix, bot messages now store:
    #      user     = whoever triggered the question
    #      reciever = the other person in the chat
    #    So we can safely filter them per chat pair.
    messages = ChatMessage.objects.filter(
        Q(sender=request.user, reciever_id=user_id) |
        Q(sender_id=user_id,   reciever=request.user) |
        Q(message_type="bot",  user=request.user, reciever_id=user_id) |
        Q(message_type="bot",  user_id=user_id,   reciever=request.user)
    ).select_related("sender", "reciever", "user")

    if before_id:
        messages = messages.filter(id__lt=before_id)

    messages = list(reversed(messages.order_by("-date")[:limit]))

    serialized = []
    for msg in messages:
        # Skip expired media messages
        if msg.expires_at and timezone.now() > msg.expires_at:
            continue

        # Guard against None sender/reciever (unsaved bot messages have these as None)
        sender_data = None
        if msg.sender:
            sender_data = {
                "id":       msg.sender.id,
                "username": msg.sender.username,
                "avatar":   msg.sender.avatar.url if msg.sender.avatar else ""
            }

        reciever_data = None
        if msg.reciever:
            reciever_data = {
                "id":       msg.reciever.id,
                "username": msg.reciever.username,
                "avatar":   msg.reciever.avatar.url if msg.reciever.avatar else ""
            }

        base = {
            "id":           msg.id,
            "message_type": msg.message_type,
            "sender":       sender_data,
            "reciever":     reciever_data,
            "message":      msg.message,
            "date":         msg.date,
            "is_read":      msg.is_read,
            "expires_at":   msg.expires_at,
            "bot_name":     msg.bot_name,
            "bot_question": msg.bot_question,
        }

        if msg.message_type in ["image", "video", "voice"]:
            base["media_url"]      = request.build_absolute_uri(msg.media_file.url) if msg.media_file else None
            base["media_duration"] = msg.media_duration
            base["thumbnail_url"]  = request.build_absolute_uri(msg.media_thumbnail.url) if msg.media_thumbnail else None

        serialized.append(base)

    return Response({
        "messages":  serialized,
        "has_more":  len(serialized) == limit
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def send_message(request):
    sender         = request.user
    reciever_id    = request.data.get("reciever_id")
    message        = request.data.get("message", "").strip()
    message_type   = request.data.get("message_type", "text")
    media_file     = request.FILES.get("media_file")
    media_duration = request.data.get("media_duration")

    # ── Validate reciever_id ──────────────────────────────────────────────────
    if not reciever_id:
        return Response({"error": "reciever_id is required"}, status=400)

    try:
        reciever_id = int(reciever_id)
    except (TypeError, ValueError):
        return Response({"error": "Invalid reciever_id"}, status=400)

    if sender.id == reciever_id:
        return Response({"error": "You cannot message yourself"}, status=400)

    try:
        reciever = User.objects.get(id=reciever_id)
    except User.DoesNotExist:
        return Response({"error": "User not found"}, status=404)

    # ── Block check ───────────────────────────────────────────────────────────
    is_blocked = (
        Block.objects.filter(blocker=sender,   blocked=reciever).exists() or
        Block.objects.filter(blocker=reciever, blocked=sender).exists()
    )
    if is_blocked:
        return Response({"error": "You cannot message this user"}, status=403)

    # ── Friend check ──────────────────────────────────────────────────────────
    friend_ids = sender.friends.values_list("id", flat=True)
    if reciever.id not in friend_ids:
        return Response({"error": "You can only message friends"}, status=403)

    # ── Type validation ───────────────────────────────────────────────────────
    if message_type == "text" and not message:
        return Response({"error": "Message is required for text type"}, status=400)

    if message_type in ["image", "video", "voice"] and not media_file:
        return Response(
            {"error": f"media_file is required for {message_type} messages"},
            status=400,
        )

    # ── File type validation ──────────────────────────────────────────────────
    #
    # Voice accepts webm/ogg even though we want mp4, because:
    #   - Chrome Android sends audio/webm even when asked for audio/mp4
    #   - transcode_to_aac() below converts everything to AAC/mp4 before saving
    #   - Without webm here, valid Android uploads get rejected before transcoding
    #
    ALLOWED_TYPES = {
        "image": ["image/jpeg", "image/png", "image/gif", "image/webp"],
        "video": ["video/mp4", "video/quicktime", "video/webm"],
        "voice": [
            "audio/mp4",
            "audio/x-m4a",
            "audio/mpeg",
            "audio/webm",
            "audio/webm;codecs=opus",
            "audio/ogg",
            "audio/ogg;codecs=opus",
            "audio/wav",
        ],
    }

    if message_type in ALLOWED_TYPES and media_file:
        # Strip codec suffix before comparing
        # e.g. "audio/webm;codecs=opus" → "audio/webm"
        content_type_base = media_file.content_type.split(";")[0].strip().lower()
        allowed_bases     = [t.split(";")[0].strip().lower() for t in ALLOWED_TYPES[message_type]]
        if content_type_base not in allowed_bases:
            return Response(
                {"error": f"Invalid file type for {message_type}. Received: {media_file.content_type}"},
                status=400,
            )

    # ── Transcode voice to AAC/mp4 ────────────────────────────────────────────
    #
    # Android Chrome records opus inside an mp4 or webm container.
    # iOS Safari cannot decode opus — it only plays AAC.
    # We transcode here so the stored file is ALWAYS AAC/mp4 regardless
    # of what the client sent. iOS can then play every voice message.
    #
    if message_type == "voice" and media_file:
        media_file, _ = transcode_to_aac(media_file)

    # ── Create message ────────────────────────────────────────────────────────
    chat = ChatMessage.objects.create(
        sender=sender,
        reciever=reciever,
        user=sender,
        message=message if message_type == "text" else "",
        message_type=message_type,
        media_file=media_file if media_file else None,
        media_duration=media_duration if media_duration else None,
    )

    serializer = ChatMessageSerializer(chat, context={"request": request})
    return Response(serializer.data, status=201)






@api_view(["GET"])
@permission_classes([IsAuthenticated])
def bot_list(request):
    access, _ = UserBotAccess.objects.get_or_create(user=request.user)
    bots      = access.get_accessible_bots()

    # ── optional search ──────────────────────────────────────
    search = request.GET.get("search", "").strip()
    if search:
        bots = bots.filter(name__icontains=search)

    # ── pagination ───────────────────────────────────────────
    try:
        page  = max(1, int(request.GET.get("page",  1)))
        limit = max(1, int(request.GET.get("limit", 10)))
    except (ValueError, TypeError):
        page, limit = 1, 10

    total  = bots.count()
    offset = (page - 1) * limit
    bots   = bots[offset : offset + limit]

    return Response({
        "count":   total,
        "page":    page,
        "limit":   limit,
        "results": [{"id": b.id, "name": b.name, "avatar": request.build_absolute_uri(b.avatar.url) if b.avatar else ""} for b in bots],
    })

# -------------------- List all questions for a bot --------------------
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def bot_questions(request, bot_id):
    questions = BotQuestion.objects.filter(bot_id=bot_id)
    serializer = BotQuestionSerializer(questions, many=True)
    return Response(serializer.data)

# -------------------- Create a bot message (Next / Shuffle) --------------------
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def send_bot_message(request):
    """
    Expects JSON:
    {
        "chat_room_id": "room1",
        "bot_id": 1
    }
    """
    chat_room_id = request.data.get("chat_room_id")
    bot_id = request.data.get("bot_id")
    
    if not chat_room_id or not bot_id:
        return Response({"error": "chat_room_id and bot_id are required"}, status=400)

    bot = ChatBot.objects.get(id=bot_id)

    # Get or create session for this chat room
    session, _ = ChatBotSession.objects.get_or_create(chat_room_id=chat_room_id, bot=bot)

    # Pick random question excluding history
    questions = BotQuestion.objects.filter(bot=bot).exclude(id__in=session.question_history)
    if not questions.exists():
        # Reset history if all questions exhausted
        session.question_history = []
        questions = BotQuestion.objects.filter(bot=bot)
    
    question = random.choice(questions)
    session.current_question_text = question.question
    session.question_history.append(question.id)
    session.save()

    # Create ChatMessage
    message = ChatMessage.objects.create(
        message_type="bot",
        bot_name=bot.name,
        bot_question=question.question
    )

    serializer = ChatMessageSerializer(message)
    return Response(serializer.data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def save_bot_message_click(request):
    """
    Called when a user clicks a bot message.
    Expects JSON:
    {
        "message_id": 123,
        "other_user_id": 5
    }
    """
    message_id = request.data.get("message_id")
    other_user_id = request.data.get("other_user_id")

    if not message_id or not other_user_id:
        return Response({"error": "message_id and other_user_id are required"}, status=400)

    try:
        message = ChatMessage.objects.get(id=message_id)
    except ChatMessage.DoesNotExist:
        return Response({"error": "Message not found"}, status=404)

    try:
        other_user = User.objects.get(id=other_user_id)
    except User.DoesNotExist:
        return Response({"error": "Other user not found"}, status=404)

    # Update message — note "reciever" matches your model typo
    message.user = request.user
    message.sender = request.user
    message.reciever = other_user
    message.is_read = True
    message.save()

    serializer = ChatMessageSerializer(message)
    return Response(serializer.data)

# -------------------- Swap bot --------------------
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def swap_bot(request):
    """
    Expects JSON:
    {
        "chat_room_id": "room1",
        "bot_id": 2
    }
    """
    chat_room_id = request.data.get("chat_room_id")
    bot_id = request.data.get("bot_id")
    
    if not chat_room_id or not bot_id:
        return Response({"error": "chat_room_id and bot_id are required"}, status=400)

    bot = ChatBot.objects.get(id=bot_id)
    session, _ = ChatBotSession.objects.get_or_create(chat_room_id=chat_room_id, bot=bot)
    session.bot = bot
    session.current_question_text = None
    session.question_history = []
    session.save()

    return Response({"message": f"Swapped to bot {bot.name}"})


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsAdminUser])
def list_bots(request):
    access, _ = UserBotAccess.objects.get_or_create(user=request.user)
    bots = access.get_accessible_bots()

    bots_data = [
        {"id": bot.id, "name": bot.name}
        for bot in bots
    ]

    return Response(bots_data)

@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def create_bot(request):
    name = request.data.get("name")
    avatar = request.FILES.get("avatar")

    if not name:
        return Response({"error": "Name required"}, status=400)

    bot = ChatBot.objects.create(
        name=name,
        avatar=avatar
    )

    return Response({
        "id": bot.id,
        "name": bot.name,
        "avatar": bot.avatar.url if bot.avatar else ""
    })

@api_view(["PUT"])
@permission_classes([IsAuthenticated, IsAdminUser])
def update_bot(request, bot_id):
    try:
        bot = ChatBot.objects.get(id=bot_id)
    except ChatBot.DoesNotExist:
        return Response({"error": "Bot not found"}, status=404)

    bot.name = request.data.get("name", bot.name)

    if request.FILES.get("avatar"):
        bot.avatar = request.FILES.get("avatar")

    bot.save()

    return Response({"message": "Bot updated"})


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def bulk_add_questions(request):
    bot_id = request.data.get("bot_id")
    questions = request.data.get("questions", [])

    try:
        bot = ChatBot.objects.get(id=bot_id)
    except ChatBot.DoesNotExist:
        return Response({"error": "Bot not found"}, status=404)

    objects = [
        BotQuestion(bot=bot, question=q)
        for q in questions
    ]

    BotQuestion.objects.bulk_create(objects)

    return Response({"message": "Questions added"})


@api_view(["DELETE"])
@permission_classes([IsAuthenticated, IsAdminUser])
def delete_question(request, question_id):
    try:
        question = BotQuestion.objects.get(id=question_id)
    except BotQuestion.DoesNotExist:
        return Response({"error": "Question not found"}, status=404)

    question.delete()
    return Response({"message": "Question deleted"})

@api_view(["DELETE"])
@permission_classes([IsAuthenticated, IsAdminUser])
def delete_bot(request, bot_id):
    try:
        bot = ChatBot.objects.get(id=bot_id)
    except ChatBot.DoesNotExist:
        return Response({"error": "Bot not found"}, status=404)

    bot.delete()
    return Response({"message": "Bot deleted"})



@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_bot_packages(request):
    packages = BotPackage.objects.prefetch_related("bots").all()

    # Get or create the user's bot access record
    access, _ = UserBotAccess.objects.get_or_create(user=request.user)

    result = []
    for pkg in packages:
        # Determine if user already purchased this package
        already_purchased = (
            (pkg.name == "starter" and access.has_starter) or
            (pkg.name == "total"   and access.has_total)
        )

        # Starter is also disabled if user already has total
        if pkg.name == "starter" and access.has_total:
            already_purchased = True

        result.append({
            "id":                pkg.id,
            "name":              pkg.name,
            "display_name":      pkg.display_name,
            "description":       pkg.description,
            "price_ngn":         pkg.price_ngn / 100,        # convert kobo → naira for display
            "price_ngn_kobo":    pkg.price_ngn,              # raw kobo for Paystack
            "includes_all":      pkg.includes_all,
            "bot_count":         pkg.bots.count() if not pkg.includes_all else "All",
            "already_purchased": already_purchased,
            "public_key":        PAYSTACK_PUBLIC_KEY,        # frontend needs this for Paystack JS
        })

    return Response({
        "packages":    result,
        "has_starter": access.has_starter,
        "has_total":   access.has_total,
    })


# ─── 2. INITIATE PAYMENT ──────────────────────────────────────────────────────
# POST /api/chat/bot-packages/initiate/
# Creates a Paystack transaction and returns the payment URL.
# Frontend redirects user to this URL to complete payment.

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def initiate_bot_payment(request):
    package_id = request.data.get("package_id")

    if not package_id:
        return Response({"error": "package_id is required"}, status=400)

    try:
        package = BotPackage.objects.get(id=package_id)
    except BotPackage.DoesNotExist:
        return Response({"error": "Package not found"}, status=404)

    # Check user access
    access, _ = UserBotAccess.objects.get_or_create(user=request.user)

    # Prevent double purchase
    if package.name == "starter" and access.has_starter:
        return Response({"error": "You already own the Starter Package"}, status=400)
    if package.name == "total" and access.has_total:
        return Response({"error": "You already own the Total Package"}, status=400)

    # Generate a unique reference for this transaction
    reference = f"BOT-{package.name.upper()}-{request.user.id}-{uuid.uuid4().hex[:10].upper()}"

    # Create a pending purchase record BEFORE calling Paystack
    # so we can track it even if the user closes the browser
    BotPurchase.objects.create(
        user=request.user,
        package=package,
        paystack_reference=reference,
        amount_paid=package.price_ngn,
        currency="NGN",
        status="pending",
    )

    # Call Paystack API to initialize transaction
    headers = {
        "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
        "Content-Type":  "application/json",
    }
    payload = {
        "email":        request.user.email,
        "amount":       package.price_ngn,                   # in kobo
        "reference":    reference,
        "currency":     "NGN",                               # Paystack handles conversion for other countries
        "callback_url": f"{FRONTEND_URL}/payment/verify?reference={reference}",
        "metadata": {
            "user_id":    request.user.id,
            "package_id": package.id,
            "package":    package.name,
            "custom_fields": [
                {
                    "display_name": "Package",
                    "variable_name": "package",
                    "value": package.display_name,
                },
                {
                    "display_name": "User",
                    "variable_name": "username",
                    "value": request.user.username,
                }
            ]
        }
    }

    try:
        response = requests.post(
            "https://api.paystack.co/transaction/initialize",
            json=payload,
            headers=headers,
            timeout=10,
        )
        response_data = response.json()
    except requests.RequestException as e:
        return Response({"error": f"Could not reach Paystack: {str(e)}"}, status=502)

    if not response_data.get("status"):
        return Response({
            "error": response_data.get("message", "Paystack initialization failed")
        }, status=400)

    return Response({
        "payment_url": response_data["data"]["authorization_url"],
        "reference":   reference,
        "amount":      package.price_ngn / 100,   # naira for display
        "currency":    "NGN",
    })


# ─── 3. VERIFY PAYMENT ────────────────────────────────────────────────────────
# POST /api/chat/bot-packages/verify/
# Called by frontend after Paystack redirects back with ?reference=...
# Verifies with Paystack API and unlocks the package for the user.

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def verify_bot_payment(request):
    reference = request.data.get("reference")

    if not reference:
        return Response({"error": "reference is required"}, status=400)

    # Find the pending purchase
    try:
        purchase = BotPurchase.objects.select_related("package", "user").get(
            paystack_reference=reference,
            user=request.user,
        )
    except BotPurchase.DoesNotExist:
        return Response({"error": "Purchase record not found"}, status=404)

    # Don't re-verify an already successful purchase
    if purchase.status == "success":
        return Response({
            "message":   "Payment already verified",
            "package":   purchase.package.name,
            "has_starter": purchase.user.bot_access.has_starter,
            "has_total":   purchase.user.bot_access.has_total,
        })

    # Verify with Paystack API
    headers = {
        "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
    }

    try:
        response = requests.get(
            f"https://api.paystack.co/transaction/verify/{reference}",
            headers=headers,
            timeout=10,
        )
        response_data = response.json()
    except requests.RequestException as e:
        return Response({"error": f"Could not reach Paystack: {str(e)}"}, status=502)

    if not response_data.get("status"):
        purchase.status = "failed"
        purchase.save()
        return Response({"error": "Payment verification failed"}, status=400)

    transaction = response_data.get("data", {})
    paystack_status = transaction.get("status")

    # Payment was not successful
    if paystack_status != "success":
        purchase.status = "failed"
        purchase.save()
        return Response({
            "error":  f"Payment not successful. Status: {paystack_status}"
        }, status=400)

    # ── Payment confirmed — unlock the package for the user ──
    purchase.status      = "success"
    purchase.amount_paid = transaction.get("amount", purchase.amount_paid)
    purchase.currency    = transaction.get("currency", "NGN")
    purchase.verified_at = timezone.now()
    purchase.save()

    # Update user's bot access
    access, _ = UserBotAccess.objects.get_or_create(user=request.user)

    if purchase.package.name == "starter":
        access.has_starter = True
    elif purchase.package.name == "total":
        access.has_total = True

    access.save()

    # Return updated bot list so frontend can refresh immediately
    accessible_bots = access.get_accessible_bots()
    bots_data = [
        {"id": bot.id, "name": bot.name}
        for bot in accessible_bots
    ]

    return Response({
        "message":     "Payment successful! Your bots have been unlocked.",
        "package":     purchase.package.display_name,
        "has_starter": access.has_starter,
        "has_total":   access.has_total,
        "bots":        bots_data,
    })


# ─── 4. GET USER BOTS (updated to respect access) ─────────────────────────────
# GET /api/chat/bots/
# Replace your existing bots view with this one.
# Now returns only bots the user has access to.

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_user_bots(request):
    access, _ = UserBotAccess.objects.get_or_create(user=request.user)
    bots = access.get_accessible_bots()

    bots_data = [
        {"id": bot.id, "name": bot.name}
        for bot in bots
    ]

    return Response(bots_data)


@api_view(["GET"])
@permission_classes([AllowAny])
def app_version(request):
    """
    Returns app updates configuration, including the latest native APK version,
    download URL, and whether a major reinstall is required.
    """
    return Response({
        "version": "1.0.0",
        "apk_url": "https://expo.dev/accounts/adeshinasmart/projects/chatapp-mobile/builds/898e4b07-a9e7-4562-8fb3-8d5b89fc030f",
        "required": False
    })