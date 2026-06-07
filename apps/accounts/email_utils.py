import redis
from django.core.mail import EmailMultiAlternatives
from django.conf import settings
from apps.accounts.models import NotificationSettings

# ── Redis ─────────────────────────────────────────────────────────────────────
from apps.redis_client import r


def is_user_offline(user):
    return not r.sismember("active_online_users", str(user.id))


def _get_prefs(user):
    try:
        return NotificationSettings.objects.get(user=user)
    except NotificationSettings.DoesNotExist:
        prefs, _ = NotificationSettings.objects.get_or_create(user=user)
        return prefs


# ── HTML builder ──────────────────────────────────────────────────────────────
def _build_email_html(preheader, headline, body_lines, btn_text, btn_url):
    body_html = "".join(
        f'<p style="margin:0 0 12px 0;font-size:15px;line-height:1.7;color:#a0a8b8;">{line}</p>'
        for line in body_lines
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <title>MyHoodMeet</title>
</head>
<body style="margin:0;padding:0;background-color:#0a0b0d;
             font-family:'Segoe UI',Helvetica,Arial,sans-serif;">

  <span style="display:none;max-height:0;overflow:hidden;">{preheader}</span>

  <table width="100%" cellpadding="0" cellspacing="0" border="0"
         style="background-color:#0a0b0d;padding:48px 16px;">
    <tr>
      <td align="center">

        <!-- CARD -->
        <table width="100%" cellpadding="0" cellspacing="0" border="0"
               style="max-width:540px;background-color:#111316;
                      border-radius:20px;border:1px solid #1e2126;">

          <!-- HEADER -->
          <tr>
            <td align="center"
                style="padding:36px 40px 28px;
                       border-bottom:1px solid #1e2126;">
              <!-- logo icon -->
              <table cellpadding="0" cellspacing="0" border="0"
                     style="margin:0 auto 16px;">
                <tr>
                  <td align="center" valign="middle"
                      style="width:60px;height:60px;border-radius:16px;
                             background:linear-gradient(135deg,#4ade80 0%,#16a34a 100%);
                             font-size:28px;text-align:center;line-height:60px;">
                    &#127968;
                  </td>
                </tr>
              </table>
              <!-- app name -->
              <p style="margin:0;font-size:24px;font-weight:700;
                         letter-spacing:-0.03em;color:#ffffff;">
                MyHood<span style="color:#4ade80;">Meet</span>
              </p>
              <p style="margin:6px 0 0 0;font-size:12px;
                         color:#4a4f5c;letter-spacing:0.05em;
                         text-transform:uppercase;">
                Your neighbourhood, connected
              </p>
            </td>
          </tr>

          <!-- BODY -->
          <tr>
            <td style="padding:36px 40px 32px;">

              <h1 style="margin:0 0 20px 0;font-size:21px;font-weight:600;
                          color:#e2e4e9;line-height:1.35;letter-spacing:-0.01em;">
                {headline}
              </h1>

              {body_html}

              <!-- CTA BUTTON -->
              <table cellpadding="0" cellspacing="0" border="0"
                     style="margin:28px 0 8px 0;">
                <tr>
                  <td style="border-radius:12px;background-color:#4ade80;">
                    <a href="{btn_url}" target="_blank"
                       style="display:inline-block;padding:15px 36px;
                              font-size:15px;font-weight:700;color:#0a0b0d;
                              text-decoration:none;border-radius:12px;
                              letter-spacing:-0.01em;">
                      {btn_text}
                    </a>
                  </td>
                </tr>
              </table>

              <!-- fallback -->
              <p style="margin:14px 0 0 0;font-size:12px;color:#4a4f5c;">
                Button not working?
                <a href="{btn_url}"
                   style="color:#4ade80;text-decoration:underline;">
                  Click this link
                </a>
              </p>

            </td>
          </tr>

          <!-- DIVIDER -->
          <tr>
            <td style="padding:0 40px;">
              <div style="height:1px;background-color:#1e2126;"></div>
            </td>
          </tr>

          <!-- FOOTER -->
          <tr>
            <td style="padding:22px 40px 30px;">
              <p style="margin:0 0 8px 0;font-size:12px;
                         color:#4a4f5c;line-height:1.6;">
                You received this email because you have an account on MyHoodMeet
                and this notification type is enabled, Login and adjust your notification settings.
              </p>
              <p style="margin:0;font-size:12px;color:#4a4f5c;">
                Want to stop these emails?
                <a href="{settings.FRONTEND_URL}"
                   style="color:#4ade80;text-decoration:underline;">
                  Manage your notification settings
                </a>
              </p>
            </td>
          </tr>

        </table>
        <!-- END CARD -->

        <p style="margin:20px 0 0 0;font-size:11px;color:#252830;
                   text-align:center;">
          &copy; MyHoodMeet &nbsp;·&nbsp; All rights reserved
        </p>

      </td>
    </tr>
  </table>

</body>
</html>"""


def _send(subject, recipient_email, html, plain):
    msg = EmailMultiAlternatives(
        subject=subject,
        body=plain,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient_email],
    )
    msg.attach_alternative(html, "text/html")
    msg.send(fail_silently=False)


# ── FRIEND REQUEST ────────────────────────────────────────────────────────────
def send_friend_request_email(sender, receiver):
    if not is_user_offline(receiver):
        print(f"⏭  Skipping — {receiver.username} is online")
        return

    prefs = _get_prefs(receiver)
    if not prefs.friend_request_email:
        print(f"⏭  Skipping — {receiver.username} has friend_request_email off")
        return

    if not receiver.email:
        return

    btn_url = f"{settings.FRONTEND_URL}"

    html = _build_email_html(
        preheader=f"{sender.username} wants to connect with you on MyHoodMeet",
        headline=f"👋 {sender.username} sent you a friend request!",
        body_lines=[
            f"Hey <strong style='color:#e2e4e9;'>{receiver.username}</strong>,",
            f"<strong style='color:#e2e4e9;'>{sender.username}</strong> wants to connect "
            f"with you on MyHoodMeet. Check out their profile and accept or decline.",
            "Don't keep them waiting — your next great connection is one tap away! 🏘️",
        ],
        btn_text="Login Now!!! →",
        btn_url=btn_url,
    )

    plain = (
        f"Hi {receiver.username},\n\n"
        f"{sender.username} sent you a friend request on MyHoodMeet.\n\n"
        f"View it here: {btn_url}\n\n"
        f"— The MyHoodMeet Team"
    )

    try:
        _send(
            subject=f"👋 {sender.username} sent you a friend request",
            recipient_email=receiver.email,
            html=html,
            plain=plain,
        )
        print(f"✅ Friend request email sent to {receiver.email}")
    except Exception as e:
        print(f"❌ Friend request email failed: {e}")


# ── FRIEND ACCEPTED ───────────────────────────────────────────────────────────
def send_friend_accepted_email(receiver, acceptor):
    """
    receiver = person who originally sent the request (notify them)
    acceptor = person who just accepted it
    """
    if not is_user_offline(receiver):
        print(f"⏭  Skipping — {receiver.username} is online")
        return

    prefs = _get_prefs(receiver)
    if not prefs.friend_accepted_email:
        print(f"⏭  Skipping — {receiver.username} has friend_accepted_email off")
        return

    if not receiver.email:
        return

    btn_url = f"{settings.FRONTEND_URL}/chat/{acceptor.id}"

    html = _build_email_html(
        preheader=f"{acceptor.username} accepted your friend request — say hello!",
        headline=f"🤝 {acceptor.username} accepted your request!",
        body_lines=[
            f"Great news, <strong style='color:#e2e4e9;'>{receiver.username}</strong>!",
            f"<strong style='color:#e2e4e9;'>{acceptor.username}</strong> accepted your "
            f"friend request on MyHoodMeet. You are now connected! 🎉",
            f"Why not break the ice and send "
            f"<strong style='color:#e2e4e9;'>{acceptor.username}</strong> "
            f"a message right now?",
        ],
        btn_text=f"Login Now And Message {acceptor.username} →",
        btn_url=btn_url,
    )

    plain = (
        f"Hi {receiver.username},\n\n"
        f"{acceptor.username} accepted your friend request on MyHoodMeet!\n\n"
        f"Send them a message: {btn_url}\n\n"
        f"— The MyHoodMeet Team"
    )

    try:
        _send(
            subject=f"🤝 {acceptor.username} accepted your friend request",
            recipient_email=receiver.email,
            html=html,
            plain=plain,
        )
        print(f"✅ Friend accepted email sent to {receiver.email}")
    except Exception as e:
        print(f"❌ Friend accepted email failed: {e}")


# ── NEW MESSAGE ───────────────────────────────────────────────────────────────
def send_message_email(sender, receiver):
    if not is_user_offline(receiver):
        print(f"⏭  Skipping — {receiver.username} is online")
        return

    prefs = _get_prefs(receiver)
    if not prefs.message_email:
        print(f"⏭  Skipping — {receiver.username} has message_email off")
        return

    if not receiver.email:
        return

    btn_url = f"{settings.FRONTEND_URL}/chat/{sender.id}"

    html = _build_email_html(
        preheader=f"{sender.username} sent you a message — log in and reply",
        headline=f"💬 New message from {sender.username}",
        body_lines=[
            f"Hey <strong style='color:#e2e4e9;'>{receiver.username}</strong>,",
            f"<strong style='color:#e2e4e9;'>{sender.username}</strong> sent you a message "
            f"on MyHoodMeet. Don't leave them on read! 😅",
            "Tap the button below to open the conversation and send a reply.",
        ],
        btn_text="Login And Reply Now!! →",
        btn_url=btn_url,
    )

    plain = (
        f"Hi {receiver.username},\n\n"
        f"{sender.username} sent you a message on MyHoodMeet.\n\n"
        f"Reply here: {btn_url}\n\n"
        f"— The MyHoodMeet Team"
    )

    try:
        _send(
            subject=f"💬 New message from {sender.username}",
            recipient_email=receiver.email,
            html=html,
            plain=plain,
        )
        print(f"✅ Message email sent to {receiver.email}")
    except Exception as e:
        print(f"❌ Message email failed: {e}")