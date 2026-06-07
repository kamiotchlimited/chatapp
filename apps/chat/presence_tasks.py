import asyncio
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from .utils.redis import r

CHECK_INTERVAL = 5  # seconds

async def presence_watcher():
    channel_layer = get_channel_layer()

    previous_online = set()

    while True:
        keys = await sync_to_async(r.keys)("user_online:*")
        current_online = set(k.split(":")[1] for k in keys)

        # Users who went offline
        offline_users = previous_online - current_online

        for user_id in offline_users:
            await channel_layer.group_send(
                "presence",
                {
                    "type": "broadcast_status",
                    "user_id": int(user_id),
                    "status": "offline",
                }
            )

        previous_online = current_online
        await asyncio.sleep(CHECK_INTERVAL)
