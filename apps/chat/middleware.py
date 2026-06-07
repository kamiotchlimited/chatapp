import jwt
from urllib.parse import parse_qs
from django.conf import settings
from django.contrib.auth import get_user_model
from channels.middleware import BaseMiddleware
from channels.db import database_sync_to_async
from rest_framework_simplejwt.tokens import UntypedToken
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError

User = get_user_model()


@database_sync_to_async
def get_user(user_id):
    try:
        return User.objects.get(id=user_id)
    except User.DoesNotExist:
        return None


class JWTAuthMiddleware(BaseMiddleware):

    async def __call__(self, scope, receive, send):
        query_string = scope.get("query_string", b"").decode()
        query_params = parse_qs(query_string)
        token = query_params.get("token")

        if token:
            token = token[0]
            print(f"DEBUG: Found token in query string: {token[:20]}...")
            try:
                # Use AccessToken to validate and get user_id in one step
                from rest_framework_simplejwt.tokens import AccessToken
                access_token = AccessToken(token)
                user_id = access_token.get("user_id")
                print(f"DEBUG: Token valid, user_id: {user_id}")
                
                if user_id:
                    scope["user"] = await get_user(user_id)
                    print(f"DEBUG: User found: {scope['user']}")
                else:
                    print("DEBUG: No user_id in token")
                    scope["user"] = None
            except Exception as e:
                print(f"JWT Auth Error: {str(e)}")
                scope["user"] = None
        else:
            print("DEBUG: No token found in query string")
            scope["user"] = None

        return await super().__call__(scope, receive, send)
