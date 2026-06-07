import requests
import json
import logging

logger = logging.getLogger(__name__)

def send_expo_push_notification(token, title, body, data=None):
    """
    Sends a push notification to a specific Expo push token.
    """
    if not token or not token.startswith('ExponentPushToken'):
        return False

    url = "https://exp.host/--/api/v2/push/send"
    payload = {
        "to": token,
        "title": title,
        "body": body,
        "sound": "default",
        "priority": "high",
        "channelId": "chat_messages_v1",  # ← Fresh channel for high priority
        "data": data or {},
    }

    try:
        response = requests.post(
            url,
            headers={
                "Accept": "application/json",
                "Accept-encoding": "gzip, deflate",
                "Content-Type": "application/json",
            },
            data=json.dumps(payload),
            timeout=(3, 5) # (connect, read) - faster timeout to avoid hanging
        )
        response_data = response.json()
        print(f"DEBUG: Expo Response ({response.status_code}): {response_data}")
        
        if response.status_code != 200:
            logger.error(f"Expo Push Error: {response_data}")
            return False
            
        return True
    except Exception as e:
        print(f"DEBUG: Failed to send Expo Push: {e}")
        logger.error(f"Failed to send Expo Push: {e}")
        return False
