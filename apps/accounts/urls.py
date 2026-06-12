from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView
from .views import register, login_view, user_list_view,user_profile,users_list
from . import views

urlpatterns = [
    path("api/token/refresh/", TokenRefreshView.as_view(), name="token-refresh"),
    path("register/", register, name="register"),
    path("login/", login_view, name="login"),
    path("users-list/", user_list_view, name="user-list"),
    path("api/user/<int:user_id>/", user_profile, name="user-profile"),
    path("api/users/", users_list, name="users-list"),
    path("api/users/<int:user_id>/", views.user_detail),
    path("api/user/update/", views.update_profile, name="update-profile"),
    path("api/user/push-token/", views.update_push_token, name="update-push-token"),
    path("api/user/push-token/clear/", views.clear_push_token, name="clear-push-token"),

    path("api/friends/request/", views.send_friend_request, name="send-friend-request"),
    path("api/friends/accept/", views.accept_friend_request, name="accept-friend-request"),
    path("api/friends/decline/", views.decline_friend_request, name="decline-friend-request"),
    path('api/friends/accepted-history/', views.accepted_requests_history),
    path("api/friends/", views.friend_list, name="friend-list"),
    path("api/auth/check-availability/", views.check_availability),

    path('api/auth/security-question/', views.setup_security_question, name='security-question'),
    path('api/auth/check-temp-password/', views.check_temporary_password, name='check-temp-password'),
    
    # Password reset
    path('api/auth/password-reset/request/', views.request_password_reset, name='password-reset-request'),
    path('api/auth/password-reset/verify/', views.verify_security_answer, name='password-reset-verify'),
    
    # Change password
    path('api/auth/change-password/', views.change_password, name='change-password'),

    path('api/auth/forgot-password/', views.forgot_password, name='forgot-password'),
    path('api/auth/verify-security-answer/', views.verify_security_answer, name='verify-security-answer'),
    path('api/auth/change-password/', views.change_password, name="change-password"),
    path("api/auth/delete-account/", views.delete_account),
    path("api/search-users/", views.search_users),
    path("api/suggested-users/", views.suggested_users),
    path("api/chat/clear/",         views.clear_conversation,  name="clear-conversation"),
    path("api/chat/blocked-users/", views.blocked_users_list,  name="blocked-users-list"),
    path("api/chat/block/",         views.block_user_view,     name="block-user"),
    path("api/chat/unblock/",       views.unblock_user_view,   name="unblock-user"),
    path("api/settings/notifications/",        views.get_notification_settings,    name="get-notification-settings"),
    path("api/settings/notifications/update/", views.update_notification_settings, name="update-notification-settings"),
    path("api/contact/", views.contact_submit, name="contact-submit"),


    

]
