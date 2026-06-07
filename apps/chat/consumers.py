# consumers.py
import json
import redis
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from asgiref.sync import sync_to_async
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework_simplejwt.exceptions import TokenError
from django.contrib.auth import get_user_model
# from .models import Message, Conversation
from urllib.parse import parse_qs
from .models import ChatMessage,ChatBot,BotQuestion
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.generic.websocket import AsyncJsonWebsocketConsumer
import random
from apps.accounts.models import Block
from apps.accounts.email_utils import send_message_email
import asyncio
from apps.redis_client import r
from apps.accounts.notifications import send_expo_push_notification
import os
User = get_user_model()
import asyncio
from urllib.parse import parse_qs
import threading
from apps.accounts.notifications import send_expo_push_notification


# ------------------ Redis setup ------------------
# We use decode_responses=True so Redis returns strings

BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")



class ChatConsumer(AsyncWebsocketConsumer):

    async def connect(self):
        self.user = None
        self.authenticated = False
        self.room_group_name = None
        self.receiver = None

        try:
            self.other_user_id = int(self.scope["url_route"]["kwargs"]["user_id"])
        except (KeyError, ValueError):
            await self.close()
            return

        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, "user") and self.user:
            await asyncio.to_thread(r.delete, f"active_chat_room_{self.user.id}")

        if hasattr(self, "room_group_name") and self.room_group_name:
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    # ================================================================
    # RECEIVE
    # ================================================================
    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            await self.send_error("Invalid JSON")
            return

        event_type = data.get("type")

        # ----------------------------------------------------------------
        # AUTHENTICATE
        # ----------------------------------------------------------------
        if event_type == "authenticate":
            await self.handle_authenticate(data)
            return

        # ----------------------------------------------------------------
        # BLOCK UNAUTHENTICATED
        # ----------------------------------------------------------------
        if not self.authenticated:
            await self.send(text_data=json.dumps({
                "type": "auth_error",
                "message": "Not authenticated"
            }))
            await self.close()
            return

        # ----------------------------------------------------------------
        # BLOCK GUARD — check before every action if receiver blocked sender
        # ----------------------------------------------------------------
        if event_type in ("text_message", "media_message", "typing", "bot_question"):
            is_blocked = await self.check_if_blocked()
            if is_blocked:
                await self.send(text_data=json.dumps({
                    "type": "blocked",
                    "message": "You cannot send messages to this user."
                }))
                return

        # ----------------------------------------------------------------
        # ROUTE EVENTS
        # ----------------------------------------------------------------
        handlers = {
            "typing":         self.handle_typing,
            "read_messages":  self.handle_read_messages,
            "bot_question":   self.handle_bot_question,
            "media_message":  self.handle_media_message,
            "text_message":   self.handle_text_message,
            "delete_message": self.handle_delete_message,
        }

        handler = handlers.get(event_type)
        if handler:
            await handler(data)
        else:
            await self.send_error(f"Unknown event type: {event_type}")

    # ================================================================
    # HANDLERS
    # ================================================================

    async def handle_authenticate(self, data):
        token = data.get("token")

        if not token:
            await self.send(text_data=json.dumps({"type": "auth_error", "message": "Token missing"}))
            await self.close()
            return

        try:
            access = AccessToken(token)
            user_id = access["user_id"]
        except TokenError:
            await self.send(text_data=json.dumps({"type": "auth_error", "message": "Invalid token"}))
            await self.close()
            return

        try:
            self.user = await database_sync_to_async(User.objects.get)(id=user_id)
        except User.DoesNotExist:
            await self.send(text_data=json.dumps({"type": "auth_error", "message": "User not found"}))
            await self.close()
            return

        if self.other_user_id == self.user.id:
            await self.send(text_data=json.dumps({"type": "auth_error", "message": "Cannot chat with yourself"}))
            await self.close()
            return

        try:
            self.receiver = await database_sync_to_async(User.objects.get)(id=self.other_user_id)
        except User.DoesNotExist:
            await self.send(text_data=json.dumps({"type": "auth_error", "message": "Receiver not found"}))
            await self.close()
            return

        # ── Block check on connect ──
        is_blocked = await self.check_if_blocked()
        if is_blocked:
            await self.send(text_data=json.dumps({
                "type": "blocked",
                "message": "You cannot chat with this user."
            }))
            # We do NOT close the connection here. 
            # This allows the frontend to show the chat history but disable the input field.

        # Check friendship
        is_friend = await database_sync_to_async(
            lambda: self.receiver in self.user.friends.all()
        )()
        if not is_friend:
            await self.send(text_data=json.dumps({"type": "auth_error", "message": "You can only chat with friends"}))
            await self.close()
            return

        # Build room and join
        ids = sorted([str(self.user.id), str(self.other_user_id)])
        self.room_group_name = f"chat_{ids[0]}_{ids[1]}"
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)

        self.authenticated = True
        await self.send(text_data=json.dumps({"type": "auth_success"}))

        # ── Active Room Tracking ──
        # Mark this user as active in this specific room to suppress push notifications
        await asyncio.to_thread(r.set, f"active_chat_room_{self.user.id}", str(self.receiver.id), ex=3600)

        # Send unread message notifications
        unread_messages = await database_sync_to_async(
            lambda: list(ChatMessage.objects.filter(reciever=self.user, is_read=False).values("id"))
        )()
        for msg in unread_messages:
            await self.send(text_data=json.dumps({
                "type": "new_message",
                "message_id": msg["id"],
                "chat_id": None,
            }))

    # ----------------------------------------------------------------
    # TYPING
    # ----------------------------------------------------------------
    async def handle_typing(self, data):
        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "user_typing",
                "user_id": self.user.id,
                "username": self.user.username,
                "typing": data.get("typing", True),
            }
        )

    # ----------------------------------------------------------------
    # READ RECEIPTS
    # ----------------------------------------------------------------
    async def handle_read_messages(self, data):
        message_ids = data.get("message_ids", [])
        if not message_ids:
            return

        await database_sync_to_async(
            lambda: ChatMessage.objects.filter(
                id__in=message_ids,
                reciever=self.user
            ).update(is_read=True)
        )()

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "messages_read",
                "message_ids": message_ids,
                "reader_id": self.user.id,
            }
        )

        await self.channel_layer.group_send(
            f"inbox_{self.user.id}",
            {
                "type": "read_receipt",
                "message_ids": message_ids,
            }
        )

    # ----------------------------------------------------------------
    # BOT QUESTION
    # ----------------------------------------------------------------
    async def handle_bot_question(self, data):
        bot_id = data.get("bot_id")
        if not bot_id:
            await self.send_error("bot_id is required")
            return

        try:
            bot = await database_sync_to_async(ChatBot.objects.get)(id=bot_id)
        except ChatBot.DoesNotExist:
            await self.send_error("Bot not found")
            return

        questions = await database_sync_to_async(
            lambda: list(BotQuestion.objects.filter(bot=bot))
        )()

        if not questions:
            await self.send_error("Bot has no questions")
            return

        random_question = random.choice(questions)

        # ── KEY FIX: store user + reciever so this bot message is scoped
        #    to this specific chat pair. The fetch view uses these fields
        #    to filter bot messages per chat — without them every bot message
        #    from every chat leaks into every other chat.
        #    sender stays None (it's a bot), reciever = the other user.
        bot_message = await database_sync_to_async(ChatMessage.objects.create)(
            sender=None,
            reciever=self.receiver,      # ← scopes this to the chat pair
            user=self.user,              # ← who triggered the question
            message=random_question.question,
            message_type="bot",
            bot_name=bot.name,
            bot_question=random_question.question,
        )

        # Broadcast to both users in the room
        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "chat_message",
                "message": {
                    "id":             bot_message.id,
                    "message_type":   "bot",
                    "sender":         None,
                    "reciever":       None,
                    "user":           None,
                    "message":        random_question.question,
                    "bot_name":       bot.name,
                    "bot_question":   random_question.question,
                    "date":           str(bot_message.date),
                    "is_read":        True,
                    "media_url":      None,
                    "thumbnail_url":  None,
                    "media_duration": None,
                    "expires_at":     None,
                }
            }
        )

    # ----------------------------------------------------------------
    # MEDIA MESSAGE
    # ----------------------------------------------------------------
    async def handle_media_message(self, data):
        message_id = data.get("message_id")
        if not message_id:
            await self.send_error("message_id is required")
            return

        try:
            chat_message = await database_sync_to_async(
                ChatMessage.objects.select_related("sender", "reciever").get
            )(id=message_id, sender=self.user)
        except ChatMessage.DoesNotExist:
            await self.send_error("Message not found or does not belong to you")
            return

        if chat_message.expires_at and timezone.now() > chat_message.expires_at:
            await self.send_error("This media has expired")
            return

        serialized = await self.serialize_message(chat_message)

        # ── Push Notification (Trigger early) ──
        # SKIP if the receiver is currently in this same chat room
        active_room = await asyncio.to_thread(r.get, f"active_chat_room_{self.receiver.id}")
        if isinstance(active_room, bytes):
            active_room = active_room.decode()
            
        print(f"DEBUG: Push Check - Receiver: {self.receiver.id}, In Room: {active_room}, Sender: {self.user.id}")
            
        if self.receiver.expo_push_token and (active_room is None or str(active_room) != str(self.user.id)):
            loop = asyncio.get_event_loop()
            loop.run_in_executor(
                None,
                send_expo_push_notification,
                self.receiver.expo_push_token,
                f"New media from {self.user.username}",
                f"Sent a {chat_message.message_type}",
                {"type": "chat", "userId": str(self.user.id)}
            )

        # Broadcast to room
        await self.channel_layer.group_send(
            self.room_group_name,
            {"type": "chat_message", "message": serialized}
        )

        # Broadcast to receiver's inbox
        await self.channel_layer.group_send(
            f"inbox_{self.receiver.id}",
            {
                "type": "new_message",
                "message_id": chat_message.id,
                "chat_id": self.user.id,
                "sender_username": self.user.username,
                "preview": f"Sent a {chat_message.message_type}"
            }
        )

        # Broadcast to sender's own inbox
        await self.channel_layer.group_send(
            f"inbox_{self.user.id}",
            {
                "type": "new_message",
                "message_id": chat_message.id,
                "chat_id": self.receiver.id,
                "sender_username": self.receiver.username,
                "preview": f"Sent a {chat_message.message_type}"
            }
        )

    # ----------------------------------------------------------------
    # TEXT MESSAGE
    # ----------------------------------------------------------------
    async def handle_text_message(self, data):
        message = data.get("message", "").strip()
        client_id = data.get("client_id")
        if not message:
            await self.send_error("message cannot be empty")
            return

        chat_message = await database_sync_to_async(ChatMessage.objects.create)(
            sender=self.user,
            reciever=self.receiver,
            message=message,
            message_type="text",
            user=self.user,
        )

        # ── Push Notification (Trigger early for low latency) ──
        # Check receiver settings
        settings = await database_sync_to_async(lambda: getattr(self.receiver, 'notification_settings', None))()
        push_enabled = settings.message_push if settings else True

        # SKIP if the receiver is currently in this same chat room
        active_room = await asyncio.to_thread(r.get, f"active_chat_room_{self.receiver.id}")
        if isinstance(active_room, bytes):
            active_room = active_room.decode()
            
        print(f"DEBUG: Push Check - Receiver: {self.receiver.id}, In Room: {active_room}, Sender: {self.user.id}")
            
        if push_enabled and self.receiver.expo_push_token and (active_room is None or str(active_room) != str(self.user.id)):
            loop = asyncio.get_event_loop()
            loop.run_in_executor(
                None,
                send_expo_push_notification,
                self.receiver.expo_push_token,
                f"New message from {self.user.username}",
                message[:100],
                {"type": "chat", "userId": str(self.user.id)}
            )

        serialized = await self.serialize_message(chat_message)
        if client_id:
            serialized["client_id"] = client_id

        # Broadcast to the chat room
        await self.channel_layer.group_send(
            self.room_group_name,
            {"type": "chat_message", "message": serialized}
        )

        # Broadcast to the receiver's inbox
        await self.channel_layer.group_send(
            f"inbox_{self.receiver.id}",
            {
                "type": "new_message",
                "message_id": chat_message.id,
                "chat_id": self.user.id,
                "sender_username": self.user.username,
                "preview": message[:50]
            }
        )

        # Broadcast to the sender's own inbox
        await self.channel_layer.group_send(
            f"inbox_{self.user.id}",
            {
                "type": "new_message",
                "message_id": chat_message.id,
                "chat_id": self.receiver.id,
                "sender_username": self.receiver.username,
                "preview": message[:50]
            }
        )

        # Send email notification in background (non-blocking)
        loop = asyncio.get_event_loop()
        loop.run_in_executor(
            None,
            send_message_email,
            self.user,
            self.receiver
        )

    # ----------------------------------------------------------------
    # DELETE MESSAGE
    # ----------------------------------------------------------------
    async def handle_delete_message(self, data):
        message_id = data.get("message_id")
        if not message_id:
            await self.send_error("message_id is required")
            return

        try:
            chat_message = await database_sync_to_async(
                ChatMessage.objects.get
            )(id=message_id, sender=self.user)
        except ChatMessage.DoesNotExist:
            await self.send_error("Message not found or you are not the sender")
            return

        await database_sync_to_async(chat_message.delete_media_files)()
        await database_sync_to_async(chat_message.delete)()

        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "message_deleted",
                "message_id": message_id,
                "deleted_by": self.user.id,
            }
        )

    # ================================================================
    # BLOCK CHECK HELPER
    # ================================================================

    @database_sync_to_async
    def check_if_blocked(self):
        """
        Returns True if:
        - self.user has blocked self.receiver, OR
        - self.receiver has blocked self.user
        Either direction prevents chatting.
        """
        return Block.objects.filter(
            blocker=self.receiver,
            blocked=self.user
        ).exists() or Block.objects.filter(
            blocker=self.user,
            blocked=self.receiver
        ).exists()

    # ================================================================
    # SERIALIZE
    # ================================================================

    async def serialize_message(self, msg):
        has_media     = await database_sync_to_async(lambda: bool(msg.media_file))()
        has_thumbnail = await database_sync_to_async(lambda: bool(msg.media_thumbnail))()

        sender_data   = None
        reciever_data = None

        if msg.sender:
            sender_avatar = await database_sync_to_async(
                lambda: msg.sender.avatar.url if msg.sender.avatar else ""
            )()
            sender_data = {
                "id":       msg.sender.id,
                "username": msg.sender.username,
                "avatar":   f"{BACKEND_URL}{sender_avatar}" if sender_avatar else "",
            }

        if msg.reciever:
            reciever_avatar = await database_sync_to_async(
                lambda: msg.reciever.avatar.url if msg.reciever.avatar else ""
            )()
            reciever_data = {
                "id":       msg.reciever.id,
                "username": msg.reciever.username,
                "avatar":   f"{BACKEND_URL}{reciever_avatar}" if reciever_avatar else "",
            }

        media_url = None
        if has_media:
            relative  = await database_sync_to_async(lambda: msg.media_file.url)()
            media_url = f"{BACKEND_URL}{relative}"

        thumbnail_url = None
        if has_thumbnail:
            relative_thumb = await database_sync_to_async(lambda: msg.media_thumbnail.url)()
            thumbnail_url  = f"{BACKEND_URL}{relative_thumb}"

        return {
            "id":             msg.id,
            "message_type":   msg.message_type,
            "sender":         sender_data,
            "reciever":       reciever_data,
            "message":        msg.message,
            "media_url":      media_url,
            "thumbnail_url":  thumbnail_url,
            "media_duration": msg.media_duration,
            "expires_at":     str(msg.expires_at) if msg.expires_at else None,
            "bot_name":       msg.bot_name,
            "bot_question":   msg.bot_question,
            "date":           str(msg.date),
            "is_read":        msg.is_read,
        }

    async def send_error(self, message):
        await self.send(text_data=json.dumps({
            "type":    "error",
            "message": message,
        }))

    # ================================================================
    # GROUP EVENT HANDLERS
    # ================================================================

    async def chat_message(self, event):
        await self.send(text_data=json.dumps({
            "type":    "chat_message",
            "message": event["message"],
        }))

    async def user_typing(self, event):
        await self.send(text_data=json.dumps({
            "type": "typing",
            "typing": event.get("typing", True),
            "user": {
                "id":       event["user_id"],
                "username": event["username"],
            }
        }))

    async def messages_read(self, event):
        await self.send(text_data=json.dumps({
            "type":        "read_receipt",
            "message_ids": event["message_ids"],
            "reader_id":   event["reader_id"],
        }))

    async def message_deleted(self, event):
        await self.send(text_data=json.dumps({
            "type":       "message_deleted",
            "message_id": event["message_id"],
            "deleted_by": event["deleted_by"],
        }))

    async def new_message(self, event):
        await self.send(text_data=json.dumps({
            "type":       "new_message",
            "message_id": event["message_id"],
            "chat_id":    event.get("chat_id"),
        }))

    async def read_receipt(self, event):
        await self.send(text_data=json.dumps({
            "type":        "read_receipt",
            "message_ids": event["message_ids"],
        }))




class PresenceConsumer(AsyncWebsocketConsumer):
    """
    Handles global user presence.
    Every logged-in user connects here to broadcast their online/offline status.
    """

    async def connect(self):
    # ------------------ JWT Authentication ------------------
        query_string = self.scope["query_string"].decode()
        params = parse_qs(query_string)
        token = params.get("token", [None])[0]

        if not token:
            await self.close()
            return

        try:
            token_obj = AccessToken(token)
            user_id = token_obj["user_id"]
        except TokenError:
            await self.close()
            return

        # Get user object
        self.user = await database_sync_to_async(User.objects.get)(id=user_id)

        # ------------------ Global presence room ------------------
        self.room_group_name = "presence"

        # Join group
        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name
        )

        await self.accept()

        try:
            # Add user to Redis online set (store as STRING)
            await sync_to_async(r.sadd)("online_users", str(self.user.id))

            # 🔥 1️⃣ SEND ALL CURRENTLY ONLINE USERS TO THIS CLIENT
            online_users = await sync_to_async(r.smembers)("online_users")

            await self.send(text_data=json.dumps({
                "type": "initial_online_users",
                "users": [
                    uid.decode() if isinstance(uid, bytes) else uid
                    for uid in online_users
                ]
            }))

            # 🔥 2️⃣ BROADCAST THAT THIS USER IS ONLINE
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "user_status",
                    "user_id": str(self.user.id),  # ALWAYS STRING
                    "status": "online",
                }
            )
        except Exception as e:
            print(f"Redis Error in Presence (Old): {e}")
            await self.send(text_data=json.dumps({
                "type": "initial_online_users",
                "users": [str(self.user.id)]
            }))


    async def disconnect(self, close_code):
        if hasattr(self, "user") and self.user:
            # Remove from Redis online set
            await sync_to_async(r.srem)("online_users", str(self.user.id))

            # Leave group
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

            # Broadcast offline status
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    "type": "user_status",
                    "user_id": self.user.id,
                    "status": "offline",
                }
            )

    # ------------------ Send status events to clients ------------------
    async def user_status(self, event):
        await self.send(text_data=json.dumps({
            "type": "user_status",
            "user_id": event["user_id"],
            "status": event["status"]
        }))

    # ------------------ Helper to check if a user is online ------------------
    @staticmethod
    def is_user_online(user_id):
        return r.sismember("active_online_users", str(user_id))
    

class PresenceNewConsumer(AsyncWebsocketConsumer):

    GROUP_NAME = "presence"

    async def connect(self):
        # ---------------- AUTH ----------------
        self.user = self.scope.get("user")

        if not self.user or self.user.is_anonymous:
            print("Presence: Rejecting anonymous user")
            await self.close()
            return

        # ---------------- JOIN GROUP ----------------
        await self.channel_layer.group_add(
            self.GROUP_NAME,
            self.channel_name
        )

        await self.accept()

        # ---------------- ADD USER TO ONLINE SET ----------------
        try:
            await asyncio.to_thread(r.sadd, "active_online_users", str(self.user.id))
            
            # Update database status
            await database_sync_to_async(
                lambda: User.objects.filter(id=self.user.id).update(is_online=True)
            )()

            # ---------------- GET FULL ONLINE LIST ----------------
            online_users = await asyncio.to_thread(r.smembers, "active_online_users")
            online_users = [int(uid) for uid in online_users]

            # ---------------- BROADCAST TO EVERYONE ----------------
            await self.channel_layer.group_send(
                self.GROUP_NAME,
                {
                    "type": "broadcast_online_users",
                    "users": online_users,
                }
            )
        except Exception as e:
            print(f"Redis Error in Presence: {e}")
            # Still send initial empty state so app doesn't hang
            await self.send(text_data=json.dumps({
                "type": "online_users",
                "users": [self.user.id] # Just themselves if Redis is down
            }))

    async def disconnect(self, close_code):
        if hasattr(self, "user"):
            try:
                # Remove user from Redis set
                await asyncio.to_thread(
                    r.srem,
                    "active_online_users",
                    str(self.user.id)
                )

                # Get updated online list
                online_users = await asyncio.to_thread(
                    r.smembers,
                    "active_online_users"
                )
                online_users = [int(uid) for uid in online_users]

                # Update last_seen in database
                await database_sync_to_async(
                    lambda: User.objects.filter(id=self.user.id).update(
                        last_seen=timezone.now(),
                        is_online=False
                    )
                )()

                # Broadcast updated list
                await self.channel_layer.group_send(
                    self.GROUP_NAME,
                    {
                        "type": "broadcast_online_users",
                        "users": online_users,
                    }
                )
            except Exception as e:
                print(f"Redis Disconnect Error: {e}")

            await self.channel_layer.group_discard(
                self.GROUP_NAME,
                self.channel_name
            )

    # ---------------- SEND TO FRONTEND ----------------
    async def broadcast_online_users(self, event):
        await self.send(text_data=json.dumps({
            "type": "online_users",
            "users": event["users"]
        }))

    async def avatar_updated(self, event):
        await self.send(text_data=json.dumps({
            "type": "avatar_update",
            "user_id": event["user_id"],
            "avatar": event["avatar"]
        }))

class InboxConsumer(AsyncWebsocketConsumer):

    async def connect(self):
        query_string = self.scope["query_string"].decode()
        token = parse_qs(query_string).get("token", [None])[0]

        if not token:
            await self.close()
            return

        try:
            access = AccessToken(token)
            user_id = access["user_id"]
        except TokenError:
            await self.close()
            return

        try:
            self.user = await database_sync_to_async(User.objects.get)(id=user_id)
        except User.DoesNotExist:
            await self.close()
            return

        self.inbox_group_name = f"inbox_{self.user.id}"

        await self.channel_layer.group_add(
            self.inbox_group_name,
            self.channel_name
        )

        await self.accept()

        unread_count = await self.get_unread_count()
        await self.send(text_data=json.dumps({
            "type": "unread_count",
            "count": unread_count
        }))

    async def disconnect(self, close_code):
        if hasattr(self, "inbox_group_name"):
            await self.channel_layer.group_discard(
                self.inbox_group_name,
                self.channel_name
            )

    async def receive(self, text_data):
        data = json.loads(text_data)
        action = data.get("action")

        # =========================
        # GET UNREAD COUNT
        # =========================
        if action == "get_unread_count":
            count = await self.get_unread_count()
            await self.send(text_data=json.dumps({
                "type": "unread_count",
                "count": count
            }))

        # =========================
        # BLOCK USER
        # =========================
        elif action == "block_user":
            user_id = data.get("user_id")
            result = await self.block_user_logic(user_id)

            # Send confirmation back to the blocker
            await self.send(text_data=json.dumps(result))

            # If block succeeded, notify the blocked user's inbox socket in real time
            # so they get removed from each other's friend list immediately
            if result["type"] == "block_success":
                await self.channel_layer.group_send(
                    f"inbox_{user_id}",
                    {
                        "type": "blocked_notification",
                        "by_user_id": self.user.id
                    }
                )

        # =========================
        # UNBLOCK USER
        # =========================
        elif action == "unblock_user":
            user_id = data.get("user_id")
            result = await self.unblock_user_logic(user_id)

            await self.send(text_data=json.dumps(result))

    # =====================================================
    # EVENTS FROM OTHER CONSUMERS
    # =====================================================

    async def new_message(self, event):
        unread_count = await self.get_unread_count()
        await self.send(text_data=json.dumps({
            "type": "inbox_update",
            "message_id": event.get("message_id"),
            "chat_id": event.get("chat_id"),
            "sender_username": event.get("sender_username"),
            "preview": event.get("preview"),
            "unread_count": unread_count
        }))

    async def read_receipt(self, event):
        unread_count = await self.get_unread_count()
        await self.send(text_data=json.dumps({
            "type": "read_receipt",
            "message_ids": event.get("message_ids"),
            "unread_count": unread_count
        }))

    async def blocked_notification(self, event):
        """
        Fired on the BLOCKED user's socket.
        Tells their frontend to remove the blocker from their conversation list.
        """
        await self.send(text_data=json.dumps({
            "type": "blocked",
            "by_user_id": event.get("by_user_id")
        }))

    # =====================================================
    # DATABASE LOGIC
    # =====================================================

    @database_sync_to_async
    def get_unread_count(self):
        return ChatMessage.objects.filter(
            reciever=self.user,
            is_read=False
        ).count()

    @database_sync_to_async
    def block_user_logic(self, user_id):
        try:
            target = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return {"type": "error", "message": "User not found"}

        if target == self.user:
            return {"type": "error", "message": "You cannot block yourself"}

        # Create block record (blocker -> target)
        Block.objects.get_or_create(blocker=self.user, blocked=target)

        # Delete all messages between both users in both directions
        ChatMessage.objects.filter(
            sender__in=[self.user, target],
            reciever__in=[self.user, target]
        ).delete()

        # Remove friend request / friendship in both directions
        FriendRequest.objects.filter(
            sender__in=[self.user, target],
            receiver__in=[self.user, target]
        ).delete()

        return {
            "type": "block_success",
            "blocked_user_id": target.id
        }

    @database_sync_to_async
    def unblock_user_logic(self, user_id):
        Block.objects.filter(
            blocker=self.user,
            blocked_id=user_id
        ).delete()

        return {
            "type": "unblock_success",
            "unblocked_user_id": int(user_id)
        }

        

class NotificationConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        token = self.scope['query_string'].decode().split("token=")[-1]
        try:
            access_token = AccessToken(token)
            self.user = await database_sync_to_async(User.objects.get)(id=access_token["user_id"])
        except (TokenError, User.DoesNotExist):
            await self.close()
            return

        self.group_name = f"notifications_{self.user.id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data):
        # Optional: send notification from frontend
        pass

    async def send_notification(self, event):
        await self.send(text_data=json.dumps({
            "title": event["title"],
            "body": event["body"],
        }))


# ----------------- Typing Consumer -----------------
class TypingConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.room_name = self.scope['url_route']['kwargs']['room_name']
        self.room_group_name = f"typing_{self.room_name}"

        token = self.scope['query_string'].decode().split("token=")[-1]
        try:
            access_token = AccessToken(token)
            self.user = await database_sync_to_async(User.objects.get)(id=access_token["user_id"])
        except (TokenError, User.DoesNotExist):
            await self.close()
            return

        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    async def receive(self, text_data):
        data = json.loads(text_data)
        typing = data.get("typing", False)
        await self.channel_layer.group_send(
            self.room_group_name,
            {
                "type": "typing.message",
                "username": self.user.username,
                "typing": typing,
            }
        )

    async def typing_message(self, event):
        await self.send(text_data=json.dumps({
            "username": event["username"],
            "typing": event["typing"],
        }))



from apps.accounts.models import User, FriendRequest

class FriendConsumer(AsyncJsonWebsocketConsumer):

    async def connect(self):
        query_string = self.scope["query_string"].decode()
        params = parse_qs(query_string)
        token = params.get("token", [None])[0]

        if not token:
            await self.close()
            return

        try:
            access = AccessToken(token)
            user_id = access["user_id"]
        except Exception:
            await self.close()
            return

        try:
            self.user = await self.get_user(user_id)
        except User.DoesNotExist:
            await self.close()
            return

        self.group_name = f"user_{self.user.id}"

        await self.channel_layer.group_add(
            self.group_name,
            self.channel_name
        )

        await self.accept()
        print(f"User {self.user.username} connected to {self.group_name}")

    async def disconnect(self, close_code):
        if hasattr(self, "group_name"):
            await self.channel_layer.group_discard(
                self.group_name,
                self.channel_name
            )
            print(f"User disconnected from {self.group_name}")

    async def receive_json(self, content):
        action = content.get("action")
        print(f"Received action: {action} from {self.user.username}")

        if action == "send_request":
            await self.handle_send_request(content)
        elif action == "accept_request":
            await self.handle_accept_request(content)
        elif action == "decline_request":
            await self.handle_decline_request(content)
        else:
            await self.send_json({"type": "error", "error": "Invalid action"})

    async def handle_send_request(self, content):
        receiver_id = content.get("receiver_id")
        
        if not receiver_id:
            await self.send_json({"type": "error", "error": "receiver_id required"})
            return

        try:
            receiver = await self.get_user(receiver_id)
        except User.DoesNotExist:
            await self.send_json({"type": "error", "error": "User not found"})
            return

        if receiver == self.user:
            await self.send_json({"type": "error", "error": "Cannot send request to yourself"})
            return

        already_friends = await database_sync_to_async(
            lambda: receiver in self.user.friends.all()
        )()

        if already_friends:
            await self.send_json({"type": "error", "error": "Already friends"})
            return

        # Check existing request
        existing = await database_sync_to_async(
            FriendRequest.objects.filter(
                sender=self.user,
                receiver=receiver,
                status='pending'
            ).first
        )()

        if existing:
            await self.send_json({"type": "error", "error": "Request already sent"})
            return

        # Create request
        friend_request = await database_sync_to_async(
            FriendRequest.objects.create
        )(
            sender=self.user,
            receiver=receiver,
            status='pending'
        )

        # Notify receiver via WebSocket
        await self.channel_layer.group_send(
            f"user_{receiver.id}",
            {
                "type": "friend_request_received_event",
                "request_id": friend_request.id,
                "sender_id": self.user.id,
                "sender_username": self.user.username,
                "sender_avatar": self.user.avatar.url if self.user.avatar else None,
            }
        )

        # Notify receiver via Push
        settings = await database_sync_to_async(lambda: getattr(receiver, 'notification_settings', None))()
        push_enabled = settings.friend_request_push if settings else True

        if push_enabled and receiver.expo_push_token:
            loop = asyncio.get_event_loop()
            loop.run_in_executor(
                None,
                send_expo_push_notification,
                receiver.expo_push_token,
                "New Friend Request",
                f"{self.user.username} sent you a friend request!",
                {"type": "friend_request"}
            )

        await self.send_json({
            "type": "request_sent_confirmation",
            "request_id": friend_request.id
        })

    async def handle_accept_request(self, content):
        request_id = content.get("request_id")

        if not request_id:
            await self.send_json({"type": "error", "error": "request_id required"})
            return

        try:
            friend_request = await database_sync_to_async(
                lambda: FriendRequest.objects.select_related('sender').get(
                    id=request_id,
                    receiver=self.user,
                    status="pending"
                )
            )()
        except FriendRequest.DoesNotExist:
            await self.send_json({"type": "error", "error": "Request not found"})
            return

        sender = friend_request.sender
        
        # Update status
        friend_request.status = "accepted"
        friend_request.accepted_at = timezone.now()
        await database_sync_to_async(friend_request.save)()

        # Add friends both ways
        await database_sync_to_async(self.user.friends.add)(sender)
        await database_sync_to_async(sender.friends.add)(self.user)

        # Notify sender via WebSocket
        await self.channel_layer.group_send(
            f"user_{sender.id}",
            {
                "type": "friend_request_accepted_event",
                "user_id": self.user.id,
                "username": self.user.username,
                "avatar": self.user.avatar.url if self.user.avatar else None,
            }
        )

        # Notify sender via Push
        settings = await database_sync_to_async(lambda: getattr(sender, 'notification_settings', None))()
        push_enabled = settings.friend_accepted_push if settings else True

        if push_enabled and sender.expo_push_token:
            loop = asyncio.get_event_loop()
            loop.run_in_executor(
                None,
                send_expo_push_notification,
                sender.expo_push_token,
                "Friend Request Accepted",
                f"{self.user.username} accepted your friend request!",
                {"type": "friend_accepted"}
            )

        await self.send_json({
            "type": "request_accepted_confirmation",
            "request_id": request_id,
            "user_id": sender.id
        })

    async def handle_decline_request(self, content):
        request_id = content.get("request_id")

        if not request_id:
            await self.send_json({"type": "error", "error": "request_id required"})
            return

        try:
            friend_request = await database_sync_to_async(
                lambda: FriendRequest.objects.select_related('sender').get(
                    id=request_id,
                    receiver=self.user,
                    status="pending"
                )
            )()
        except FriendRequest.DoesNotExist:
            await self.send_json({"type": "error", "error": "Request not found"})
            return

        sender = friend_request.sender
        
        friend_request.status = "declined"
        await database_sync_to_async(friend_request.save)()

        await self.channel_layer.group_send(
            f"user_{sender.id}",
            {
                "type": "friend_request_declined_event",
                "user_id": self.user.id,
                "username": self.user.username,
            }
        )

        await self.send_json({
            "type": "request_declined_confirmation",
            "request_id": request_id
        })

    # Event handlers
    async def friend_request_received_event(self, event):
        await self.send_json({
            "type": "friend_request_received",
            "request_id": event["request_id"],
            "sender_id": event["sender_id"],
            "sender_username": event["sender_username"],
            "sender_avatar": event.get("sender_avatar"),
        })

    async def friend_request_accepted_event(self, event):
        await self.send_json({
            "type": "friend_request_accepted",
            "user_id": event["user_id"],
            "username": event["username"],
            "avatar": event.get("avatar"),
        })

    async def friend_request_declined_event(self, event):
        await self.send_json({
            "type": "friend_request_declined",
            "user_id": event["user_id"],
            "username": event["username"],
        })

    @database_sync_to_async
    def get_user(self, user_id):
        return User.objects.get(id=user_id)
