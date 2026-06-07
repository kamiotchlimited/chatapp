from django.contrib import admin
from .models import User, Profile,FriendRequest,Block,ContactMessage


admin.site.register(User)
admin.site.register(Profile)
admin.site.register(FriendRequest)
admin.site.register(Block)
admin.site.register(ContactMessage)

