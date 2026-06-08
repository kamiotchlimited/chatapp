from django.urls import path
from . import views

urlpatterns = [
    path("send/", views.send_message, name="send_message"),
    path("chat/<int:user_id>/", views.chat_detail, name="chat_detail"),
    path("inbox/", views.inbox, name="inbox"),
    path("mark-read/", views.mark_messages_read, name="mark-read"),
    path("app-version/", views.app_version, name="app-version"),

    path("bots/", views.bot_list, name="bot-list"),
    path("bots/<int:bot_id>/questions/", views.bot_questions, name="bot-questions"),
    path("bot-message/send/", views.send_bot_message, name="send-bot-message"),
    path("bot/swap/", views.swap_bot, name="swap-bot"),
    path("inbox/unread-count/", views.inbox_unread_count, name="inbox-unread-count"),
    path("bot-message/save-click/", views.save_bot_message_click, name="save_bot_message_click"),
    path("bot-packages/",          views.list_bot_packages,    name="list_bot_packages"),
    path("bot-packages/initiate/", views.initiate_bot_payment, name="initiate_bot_payment"),
    path("bot-packages/verify/",   views.verify_bot_payment,   name="verify_bot_payment"),


    path("admin/bots/", views.list_bots),
    path("bots/create/", views.create_bot),
    path("bots/<int:bot_id>/update/", views.update_bot),
    path("bots/<int:bot_id>/delete/", views.delete_bot),
    path("bots/questions/add/", views.bulk_add_questions),
    path("questions/<int:question_id>/delete/", views.delete_question),

]