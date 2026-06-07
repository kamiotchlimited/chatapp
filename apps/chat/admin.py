from django.contrib import admin
from .models import ChatMessage, BotQuestion, ChatBot,ChatBotSession,BotPackage,BotPurchase,UserBotAccess



class ChatMessageAdmin(admin.ModelAdmin):
    list_editable = ['is_read', 'message']
    list_display = ['user','sender', 'reciever', 'is_read', 'message']


admin.site.register( ChatMessage,ChatMessageAdmin)
admin.site.register(ChatBot)
admin.site.register(ChatBotSession)
admin.site.register(BotQuestion)
admin.site.register(BotPurchase)
admin.site.register(BotPackage)
admin.site.register(UserBotAccess)