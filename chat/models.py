import math
import random
import string
import threading
from datetime import timedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

_sync_local = threading.local()


def generate_sequential_private_id():
    last = SProfile.objects.order_by('-id').first()
    next_num = (last.id + 1) if last else 1
    while True:
        candidate = f"Stalk-{next_num:06d}"
        if not SProfile.objects.filter(private_id=candidate).exists():
            return candidate
        next_num += 1


def generate_short_invite_code():
    chars = string.ascii_letters + string.digits
    while True:
        code = ''.join(random.choices(chars, k=8))
        if not ChatRoom.objects.filter(invite_code=code).exists():
            return code


def calculate_dating_match_score(user_a, user_b, pref_a='all', pref_b='all'):
    score = 20.0
    ga = (user_a.gender or '').lower()
    gb = (user_b.gender or '').lower()
    pa = (pref_a or 'all').lower()
    pb = (pref_b or 'all').lower()

    if pa == 'all' or (gb and pa == gb):
        score += 12.5
    if pb == 'all' or (ga and pb == ga):
        score += 12.5

    if user_a.birthday and user_b.birthday:
        years_diff = abs((user_a.birthday - user_b.birthday).days) / 365.25
        score += 30.0 * math.exp(-((years_diff ** 2) / (2.0 * (4.0 ** 2))))
    else:
        score += 15.0

    words_a = {w.strip().lower() for w in (user_a.bio or '').split() if len(w.strip()) > 2}
    words_b = {w.strip().lower() for w in (user_b.bio or '').split() if len(w.strip()) > 2}
    if words_a and words_b:
        union = len(words_a | words_b)
        jaccard = (len(words_a & words_b) / union) if union else 0.0
        score += 25.0 * (0.35 + 0.65 * jaccard)
    else:
        score += 10.0

    return round(min(99.9, max(35.0, score)), 1)


class SProfile(models.Model):
    ROLE_USER = 'user'
    ROLE_ADMIN = 'admin'
    ROLE_CREATOR = 'creator'
    ROLE_BOT = 'bot'
    ROLE_CHOICES = [
        (ROLE_USER, 'User'),
        (ROLE_ADMIN, 'Admin'),
        (ROLE_CREATOR, 'Creator'),
        (ROLE_BOT, 'Bot'),
    ]

    GENDER_UNSET = ''
    GENDER_MALE = 'male'
    GENDER_FEMALE = 'female'
    GENDER_OTHER = 'other'
    GENDER_CHOICES = [
        (GENDER_UNSET, 'Not specified'),
        (GENDER_MALE, 'Male'),
        (GENDER_FEMALE, 'Female'),
        (GENDER_OTHER, 'Other'),
    ]

    private_id = models.CharField(max_length=24, unique=True, default=generate_sequential_private_id, editable=False)
    name = models.CharField(max_length=80)
    email = models.EmailField(unique=True)
    password_hash = models.CharField(max_length=255)
    avatar = models.ImageField(upload_to='avatars/', blank=True, null=True)
    bio = models.TextField(blank=True, default="")
    gender = models.CharField(max_length=16, choices=GENDER_CHOICES, blank=True, default="")
    birthday = models.DateField(blank=True, null=True)
    role = models.CharField(max_length=16, choices=ROLE_CHOICES, default=ROLE_USER)
    is_banned = models.BooleanField(default=False)
    warning_count = models.PositiveIntegerField(default=0)
    last_active_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    def set_password(self, raw_password):
        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password):
        return check_password(raw_password, self.password_hash)

    @property
    def is_creator(self):
        return self.role == self.ROLE_CREATOR

    @property
    def is_admin(self):
        return self.role in {self.ROLE_ADMIN, self.ROLE_CREATOR}

    @property
    def is_bot(self):
        return self.role == self.ROLE_BOT

    @property
    def initial(self):
        cleaned = (self.name or "S").strip()
        return cleaned[0].upper() if cleaned else "S"

    def __str__(self):
        return f"{self.name} ({self.private_id}) [{self.role}]"


def sync_auth_user_for_profile(profile, raw_password=None):
    if getattr(_sync_local, 'active', False):
        return
    _sync_local.active = True
    try:
        UserModel = get_user_model()
        username = profile.private_id.lower()
        user = UserModel.objects.filter(email=profile.email).first() or UserModel.objects.filter(username=username).first()
        if not user:
            user = UserModel(username=username, email=profile.email, first_name=profile.name[:30])
            if raw_password:
                user.set_password(raw_password)
            else:
                user.password = profile.password_hash
        else:
            user.email = profile.email
            user.first_name = profile.name[:30]
            if raw_password:
                user.set_password(raw_password)
        if profile.role in ('admin', 'creator') or profile.is_admin:
            user.is_staff = True
            if profile.role == 'creator' or profile.is_creator:
                user.is_superuser = True
        else:
            user.is_staff = False
            user.is_superuser = False
        user.save()
    finally:
        _sync_local.active = False


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def ensure_sprofile_for_django_user(sender, instance, created, **kwargs):
    if getattr(_sync_local, 'active', False):
        return
    _sync_local.active = True
    try:
        email = (instance.email or f"{instance.username}@stalk.local").strip().lower()
        display = instance.get_full_name().strip() or instance.first_name.strip() or instance.username
        is_first_profile = not SProfile.objects.exclude(role=SProfile.ROLE_BOT).exists()
        assigned_role = (
            SProfile.ROLE_CREATOR
            if (instance.is_superuser or is_first_profile)
            else (SProfile.ROLE_ADMIN if instance.is_staff else SProfile.ROLE_USER)
        )

        profile = SProfile.objects.filter(email=email).first()
        if not profile:
            profile = SProfile(
                name=display,
                email=email,
                password_hash=instance.password,
                role=assigned_role,
            )
            profile.save()
        else:
            profile.name = display
            if assigned_role == SProfile.ROLE_CREATOR:
                profile.role = SProfile.ROLE_CREATOR
            profile.save(update_fields=['name', 'role'])
    finally:
        _sync_local.active = False


class StatusNote(models.Model):
    author = models.ForeignKey(SProfile, related_name='status_notes', on_delete=models.CASCADE)
    text = models.CharField(max_length=120)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(hours=24)
        super().save(*args, **kwargs)

    @property
    def is_active(self):
        return timezone.now() < self.expires_at


class RandomMatchSession(models.Model):
    MODE_DATING = 'dating'
    MODE_RANDOM = 'random'
    STATUS_WAITING = 'waiting'
    STATUS_MATCHED = 'matched'
    STATUS_ENDED = 'ended'

    mode = models.CharField(max_length=16, default=MODE_DATING)
    user = models.ForeignKey(SProfile, related_name='random_sessions', on_delete=models.CASCADE)
    anon_label = models.CharField(max_length=40)
    gender = models.CharField(max_length=16, blank=True, default="")
    interested_in = models.CharField(max_length=16, default="all")
    match_score = models.FloatField(default=0.0)
    status = models.CharField(max_length=16, default=STATUS_WAITING)
    room_slug = models.CharField(max_length=140, blank=True, default="")
    matched_profile = models.ForeignKey(SProfile, related_name='matched_with_sessions', on_delete=models.SET_NULL, null=True, blank=True)
    matched_anon_label = models.CharField(max_length=40, blank=True, default="")
    reveal_requested = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class FriendRequest(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_ACCEPTED = 'accepted'
    STATUS_DECLINED = 'declined'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_ACCEPTED, 'Accepted'),
        (STATUS_DECLINED, 'Declined'),
    ]

    sender = models.ForeignKey(SProfile, related_name='sent_reqs', on_delete=models.CASCADE)
    receiver = models.ForeignKey(SProfile, related_name='recv_reqs', on_delete=models.CASCADE)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('sender', 'receiver')


class Friendship(models.Model):
    user = models.ForeignKey(SProfile, related_name='friends_set', on_delete=models.CASCADE)
    friend = models.ForeignKey(SProfile, related_name='friend_of_set', on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'friend')


class BlockedAccount(models.Model):
    blocker = models.ForeignKey(SProfile, related_name='blocking_set', on_delete=models.CASCADE)
    blocked = models.ForeignKey(SProfile, related_name='blocked_by_set', on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('blocker', 'blocked')


class ChatRoom(models.Model):
    KIND_PUBLIC = 'public'
    KIND_GROUP = 'group'
    KIND_BOT = 'bot'
    KIND_CHOICES = [
        (KIND_PUBLIC, 'Public'),
        (KIND_GROUP, 'Group'),
        (KIND_BOT, 'Bot'),
    ]

    slug = models.CharField(max_length=80, unique=True)
    title = models.CharField(max_length=100)
    bio = models.TextField(blank=True, default="")
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=KIND_GROUP)
    invite_code = models.CharField(max_length=24, unique=True, default=generate_short_invite_code)
    owner = models.ForeignKey(SProfile, related_name='owned_rooms', on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def initial(self):
        cleaned = (self.title or "G").strip()
        return cleaned[0].upper() if cleaned else "G"

    def __str__(self):
        return f"{self.title} ({self.slug})"


class GroupMembership(models.Model):
    room = models.ForeignKey(ChatRoom, related_name='memberships', on_delete=models.CASCADE)
    member = models.ForeignKey(SProfile, related_name='group_memberships', on_delete=models.CASCADE)
    is_banned = models.BooleanField(default=False)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('room', 'member')


class ChatPrefs(models.Model):
    owner = models.ForeignKey(SProfile, related_name='chat_prefs', on_delete=models.CASCADE)
    room_key = models.CharField(max_length=140)
    is_pinned = models.BooleanField(default=False)
    is_muted = models.BooleanField(default=False)
    is_hidden = models.BooleanField(default=False)
    last_read_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ('owner', 'room_key')


class UserWarning(models.Model):
    recipient = models.ForeignKey(SProfile, related_name='warnings', on_delete=models.CASCADE)
    issued_by = models.ForeignKey(SProfile, related_name='issued_warnings', on_delete=models.SET_NULL, null=True, blank=True)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class OfficialBotMessage(models.Model):
    bot_profile = models.ForeignKey(SProfile, related_name='bot_sent', on_delete=models.SET_NULL, null=True, blank=True)
    sender_admin = models.ForeignKey(SProfile, related_name='bot_dispatches', on_delete=models.SET_NULL, null=True, blank=True)
    recipient = models.ForeignKey(SProfile, related_name='bot_inbox', on_delete=models.CASCADE, null=True, blank=True)
    is_broadcast = models.BooleanField(default=False)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Message(models.Model):
    VIEW_MODE_NORMAL = 'normal'
    VIEW_MODE_ONCE = 'once'
    VIEW_MODE_TIMED = 'timed'

    room_name = models.CharField(max_length=140)
    sender = models.ForeignKey(SProfile, related_name='messages', on_delete=models.CASCADE, null=True, blank=True)
    sender_name = models.CharField(max_length=100)
    sender_private_id = models.CharField(max_length=24, blank=True, default="")
    sender_role = models.CharField(max_length=16, default=SProfile.ROLE_USER)
    reply_to_text = models.CharField(max_length=200, blank=True, default="")
    content = models.TextField(blank=True, default="")
    image = models.ImageField(upload_to='chat_images/', blank=True, null=True)
    view_mode = models.CharField(max_length=16, default=VIEW_MODE_NORMAL)
    view_seconds = models.PositiveIntegerField(default=0)
    viewed_once = models.BooleanField(default=False)
    image_expires_at = models.DateTimeField(blank=True, null=True)
    reactions_json = models.JSONField(default=dict, blank=True)
    is_edited = models.BooleanField(default=False)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['timestamp']

    def save(self, *args, **kwargs):
        if self.image and self.view_mode == self.VIEW_MODE_NORMAL and not self.image_expires_at:
            self.image_expires_at = timezone.now() + timedelta(hours=24)
        super().save(*args, **kwargs)

    def expire_image_if_needed(self):
        if self.image and self.image_expires_at and timezone.now() >= self.image_expires_at:
            self.image.delete(save=False)
            self.image = None
            self.image_expires_at = None
            self.save(update_fields=['image', 'image_expires_at'])
            return True
        return False

    @property
    def has_active_image(self):
        self.expire_image_if_needed()
        return bool(self.image)


generate_invite_code = generate_short_invite_code
