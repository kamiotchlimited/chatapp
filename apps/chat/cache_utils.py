# cache_utils.py
from django.core.cache import cache

def invalidate_friend_cache(user_id):
    """
    Delete all cached friend list pages for a user.
    Call this whenever their friend data changes.
    """
    # We use a pattern to delete all pages for this user
    # pages 1-20 covers any realistic pagination scenario
    keys = []
    for fp in range(1, 20):
        for rp in range(1, 20):
            keys.append(f"friend_list:{user_id}:fp{fp}:rp{rp}")
    cache.delete_many(keys)
    print(f"🗑️  [CACHE INVALIDATED] friend_list cache cleared for user_id={user_id} | {len(keys)} keys deleted")