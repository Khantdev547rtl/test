import re
import uuid
from datetime import datetime, timedelta
from django.db import IntegrityError
from django.db.models import Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from .models import (
    BlockedAccount,
    ChatPrefs,
    ChatRoom,
    FriendRequest,
    Friendship,
    GroupMembership,
    Message,
    OfficialBotMessage,
    RandomMatchSession,
    SProfile,
    UserWarning,
    sync_auth_user_for_profile,
)


def _ensure_system_defaults():
    try:
        bot_profile = SProfile.objects.filter(email='official-bot@stalk.local').first()
        if not bot_profile:
            bot_profile = SProfile(
                name='S_talk official',
                email='official-bot@stalk.local',
                password_hash='bot-account-no-login',
                bio='Official S_talk Service Bot',
                role=SProfile.ROLE_BOT,
            )
            bot_profile.save()
        elif bot_profile.role != SProfile.ROLE_BOT:
            bot_profile.role = SProfile.ROLE_BOT
            bot_profile.save(update_fields=['role'])

        ChatRoom.objects.get_or_create(
            slug='general',
            defaults={'title': 'General', 'bio': 'Public chat room for everyone', 'kind': ChatRoom.KIND_PUBLIC}
        )
        bot_room, _ = ChatRoom.objects.get_or_create(
            slug='bot_official',
            defaults={
                'title': 'S_talk official',
                'bio': 'Official S_talk announcements',
                'kind': ChatRoom.KIND_BOT,
                'owner': bot_profile,
            }
        )
        return bot_profile, bot_room
    except IntegrityError:
        bot_profile = SProfile.objects.filter(email='official-bot@stalk.local').first()
        bot_room = ChatRoom.objects.filter(slug='bot_official').first()
        return bot_profile, bot_room


def _get_saved_ids(request):
    ids = request.session.get('stalk_saved_ids', [])
    if not isinstance(ids, list):
        return []
    return [pid for pid in ids if SProfile.objects.filter(private_id=pid).exclude(role=SProfile.ROLE_BOT).exists()]


def _get_active_profile(request):
    _ensure_system_defaults()
    active_pid = request.session.get('stalk_active_id')
    if active_pid:
        p = SProfile.objects.filter(private_id=active_pid).exclude(role=SProfile.ROLE_BOT).first()
        if p:
            p.last_active_at = timezone.now()
            p.save(update_fields=['last_active_at'])
            return p
    saved = _get_saved_ids(request)
    if saved:
        p = SProfile.objects.filter(private_id=saved[0]).exclude(role=SProfile.ROLE_BOT).first()
        if p:
            request.session['stalk_active_id'] = p.private_id
            p.last_active_at = timezone.now()
            p.save(update_fields=['last_active_at'])
            return p
    return None


def _get_theme(request):
    t = request.session.get('stalk_theme', 'light')
    return t if t in {'light', 'dark'} else 'light'


def _dm_slug(pid_a, pid_b):
    a, b = sorted([pid_a, pid_b])
    return f"dm_{a}_{b}"


def _prefs_map(owner):
    return {p.room_key: p for p in ChatPrefs.objects.filter(owner=owner)}


def _has_unread_dot(room_key, pref):
    last_m = Message.objects.filter(room_name=room_key).order_by('-timestamp').first()
    if not last_m:
        return False
    if not pref:
        return True
    return last_m.timestamp > pref.last_read_at


def _build_home_lists(active_profile):
    bot_profile, bot_room = _ensure_system_defaults()
    prefs = _prefs_map(active_profile)

    owned_ids = set(ChatRoom.objects.filter(kind=ChatRoom.KIND_GROUP, owner=active_profile).values_list('id', flat=True))
    member_ids = set(
        GroupMembership.objects.filter(member=active_profile, is_banned=False, room__kind=ChatRoom.KIND_GROUP)
        .values_list('room_id', flat=True)
    )
    visible_group_rooms = list(ChatRoom.objects.filter(id__in=(owned_ids | member_ids)).order_by('-created_at'))

    blocked_ids = set(BlockedAccount.objects.filter(blocker=active_profile).values_list('blocked__private_id', flat=True))

    dm_partners = {}
    sent_dms = Message.objects.filter(room_name__startswith=f"dm_{active_profile.private_id}_")
    recv_dms = Message.objects.filter(room_name__endswith=f"_{active_profile.private_id}")

    for m in list(sent_dms) + list(recv_dms):
        parts = m.room_name.split('_')
        if len(parts) >= 3:
            other_pid = parts[2] if parts[1] == active_profile.private_id else parts[1]
            other = SProfile.objects.filter(private_id=other_pid).first()
            if other and other.private_id != active_profile.private_id and other.private_id not in blocked_ids:
                dm_partners[other.private_id] = other

    dm_threads = []
    for pid, partner in dm_partners.items():
        slug = _dm_slug(active_profile.private_id, pid)
        pref = prefs.get(slug)
        if pref and pref.is_hidden:
            continue
        last_m = Message.objects.filter(room_name=slug).order_by('-timestamp').first()
        preview = last_m.content if (last_m and last_m.content) else ("Photo" if (last_m and last_m.has_active_image) else "Direct message")
        dm_threads.append({
            'partner': partner,
            'slug': slug,
            'preview': preview,
            'is_pinned': bool(pref and pref.is_pinned),
            'is_muted': bool(pref and pref.is_muted),
            'unread_dot': _has_unread_dot(slug, pref),
        })

    general_pref = prefs.get('general')
    general_last = Message.objects.filter(room_name='general').order_by('-timestamp').first()
    general_preview = general_last.content if (general_last and general_last.content) else ("Photo" if (general_last and general_last.has_active_image) else "Public chat for everyone")

    bot_pref = prefs.get(bot_room.slug) if bot_room else None
    bot_last = Message.objects.filter(room_name=bot_room.slug).order_by('-timestamp').first() if bot_room else None
    bot_preview = bot_last.content if (bot_last and bot_last.content) else "Official updates"

    group_items = []
    for gr in visible_group_rooms:
        g_pref = prefs.get(gr.slug)
        if g_pref and g_pref.is_hidden:
            continue
        last_g = Message.objects.filter(room_name=gr.slug).order_by('-timestamp').first()
        g_preview = last_g.content if (last_g and last_g.content) else ("Photo" if (last_g and last_g.has_active_image) else "Group chat")
        group_items.append({
            'room': gr,
            'preview': g_preview,
            'is_pinned': bool(g_pref and g_pref.is_pinned),
            'is_muted': bool(g_pref and g_pref.is_muted),
            'unread_dot': _has_unread_dot(gr.slug, g_pref),
        })

    dm_threads.sort(key=lambda x: (0 if x['is_pinned'] else 1))
    group_items.sort(key=lambda x: (0 if x['is_pinned'] else 1))

    any_unread = (
        _has_unread_dot('general', general_pref)
        or (bot_room and _has_unread_dot(bot_room.slug, bot_pref))
        or any(x['unread_dot'] for x in dm_threads)
        or any(x['unread_dot'] for x in group_items)
    )

    return (
        general_preview,
        bool(general_pref and general_pref.is_pinned),
        bool(general_pref and general_pref.is_muted),
        _has_unread_dot('general', general_pref),
        bot_profile,
        bot_room,
        bot_preview,
        bool(bot_pref and bot_pref.is_pinned),
        bool(bot_pref and bot_pref.is_muted),
        bool(bot_room and _has_unread_dot(bot_room.slug, bot_pref)),
        dm_threads,
        group_items,
        blocked_ids,
        any_unread,
    )


def splash(request):
    return render(request, 'chat/app.html', {
        'screen': 'splash',
        'theme': _get_theme(request),
        'active_profile': _get_active_profile(request),
    })


def auth_page(request, mode='login'):
    active_profile = _get_active_profile(request)
    if active_profile and not request.session.get('stalk_adding_account'):
        return redirect('tab_view', tab='home')
    request.session.pop('stalk_adding_account', None)
    return render(request, 'chat/app.html', {
        'screen': 'auth',
        'auth_mode': 'create' if mode == 'create' else 'login',
        'theme': _get_theme(request),
        'auth_error': request.session.pop('stalk_auth_error', None),
        'active_profile': active_profile,
    })


@require_POST
def create_account_post(request):
    _ensure_system_defaults()
    name = (request.POST.get('name') or '').strip()
    email = (request.POST.get('email') or '').strip().lower()
    password = request.POST.get('password') or ''
    bio = (request.POST.get('bio') or '').strip()
    gender = (request.POST.get('gender') or '').strip()

    if not name or not email or not password:
        request.session['stalk_auth_error'] = 'Name, email, and password are required.'
        return redirect('auth_mode', mode='create')

    if SProfile.objects.filter(email=email).exists():
        request.session['stalk_auth_error'] = 'Email already registered. Please login.'
        return redirect('auth_mode', mode='login')

    is_first_user = not SProfile.objects.exclude(role=SProfile.ROLE_BOT).exists()
    profile = SProfile(
        name=name,
        email=email,
        bio=bio,
        gender=gender if gender in {'male', 'female', 'other'} else '',
        role=SProfile.ROLE_CREATOR if is_first_user else SProfile.ROLE_USER,
    )
    profile.set_password(password)
    profile.save()
    sync_auth_user_for_profile(profile, raw_password=password)

    saved_ids = _get_saved_ids(request)
    if profile.private_id not in saved_ids:
        saved_ids.append(profile.private_id)
    request.session['stalk_saved_ids'] = saved_ids
    request.session['stalk_active_id'] = profile.private_id
    request.session.pop('stalk_adding_account', None)
    return redirect('tab_view', tab='home')


@require_POST
def login_post(request):
    _ensure_system_defaults()
    email = (request.POST.get('email') or '').strip().lower()
    password = request.POST.get('password') or ''

    profile = SProfile.objects.filter(email=email).first()
    if not profile or profile.is_bot or not profile.check_password(password):
        request.session['stalk_auth_error'] = 'Invalid email or password.'
        return redirect('auth_mode', mode='login')

    sync_auth_user_for_profile(profile)
    saved_ids = _get_saved_ids(request)
    if profile.private_id not in saved_ids:
        saved_ids.append(profile.private_id)
    request.session['stalk_saved_ids'] = saved_ids
    request.session['stalk_active_id'] = profile.private_id
    request.session.pop('stalk_adding_account', None)
    return redirect('tab_view', tab='home')


@require_POST
@require_POST
def post_status_note(request):
    try:
        active = _get_active_profile(request)
        if active:
            note_text = (request.POST.get('note_text') or '').strip()[:120]
            if note_text:
                StatusNote.objects.filter(author=active).delete()
                StatusNote.objects.create(
                    author=active,
                    text=note_text,
                    expires_at=timezone.now() + timedelta(hours=24),
                )
    except Exception:
        pass
    return redirect('/app/home/')

def start_add_account(request):
    request.session['stalk_adding_account'] = True
    return redirect('auth_mode', mode='create')


@require_POST
def switch_account(request):
    target_pid = (request.POST.get('private_id') or '').strip()
    if SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).exists():
        saved_ids = _get_saved_ids(request)
        if target_pid not in saved_ids:
            saved_ids.append(target_pid)
        request.session['stalk_saved_ids'] = saved_ids
        request.session['stalk_active_id'] = target_pid
    return redirect('tab_view', tab='home')


@require_POST
def logout_account(request):
    active = _get_active_profile(request)
    saved_ids = _get_saved_ids(request)
    if active and active.private_id in saved_ids:
        saved_ids.remove(active.private_id)
    request.session['stalk_saved_ids'] = saved_ids
    if saved_ids:
        request.session['stalk_active_id'] = saved_ids[0]
        return redirect('tab_view', tab='home')
    request.session.pop('stalk_active_id', None)
    return redirect('auth_mode', mode='login')


@require_POST
def start_dating_match(request):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')

    interested_in = (request.POST.get('interested_in') or 'all').strip().lower()
    if interested_in not in {'all', 'male', 'female'}:
        interested_in = 'all'

    RandomMatchSession.objects.filter(
        user=active,
        mode=RandomMatchSession.MODE_DATING,
        status=RandomMatchSession.STATUS_WAITING,
    ).delete()

    my_sess = RandomMatchSession.objects.create(
        mode=RandomMatchSession.MODE_DATING,
        user=active,
        anon_label=f"Match #{uuid.uuid4().hex[:4].upper()}",
        gender=active.gender or "",
        interested_in=interested_in,
        status=RandomMatchSession.STATUS_WAITING,
    )

    candidates = RandomMatchSession.objects.filter(
        mode=RandomMatchSession.MODE_DATING,
        status=RandomMatchSession.STATUS_WAITING,
    ).exclude(user=active).select_related('user').order_by('updated_at')

    best_cand = None
    best_score = -1.0
    for cand in candidates:
        my_ok = (interested_in == 'all') or (cand.gender == interested_in)
        their_ok = (cand.interested_in == 'all') or (not active.gender) or (active.gender == cand.interested_in)
        if my_ok and their_ok:
            pts = calculate_dating_match_score(active, cand.user, interested_in, cand.interested_in)
            if pts > best_score:
                best_score = pts
                best_cand = cand

    if best_cand:
        room_slug = f"date_{uuid.uuid4().hex[:12]}"
        my_sess.status = RandomMatchSession.STATUS_MATCHED
        my_sess.room_slug = room_slug
        my_sess.match_score = best_score
        my_sess.matched_profile = best_cand.user
        my_sess.matched_anon_label = best_cand.anon_label
        my_sess.save()

        best_cand.status = RandomMatchSession.STATUS_MATCHED
        best_cand.room_slug = room_slug
        best_cand.match_score = best_score
        best_cand.matched_profile = active
        best_cand.matched_anon_label = my_sess.anon_label
        best_cand.save()

        return redirect('chat_room', room_name=room_slug)

    return redirect(f"/app/home/?dating_waiting=1&interest={interested_in}")

@require_POST
def start_random_match(request):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')

    interested_in = (request.POST.get('interested_in') or 'all').strip().lower()
    if interested_in not in {'all', 'male', 'female'}:
        interested_in = 'all'

    RandomMatchSession.objects.filter(user=active, status=RandomMatchSession.STATUS_WAITING).delete()
    my_sess = RandomMatchSession.objects.create(
        user=active,
        anon_label=f"Anonymous #{uuid.uuid4().hex[:4].upper()}",
        gender=active.gender or "",
        interested_in=interested_in,
        status=RandomMatchSession.STATUS_WAITING,
    )

    candidates = RandomMatchSession.objects.filter(
        status=RandomMatchSession.STATUS_WAITING
    ).exclude(user=active).select_related('user').order_by('updated_at')

    partner_sess = None
    for cand in candidates:
        my_ok = (interested_in == 'all') or (cand.gender == interested_in)
        their_ok = (cand.interested_in == 'all') or (not active.gender) or (active.gender == cand.interested_in)
        if my_ok and their_ok:
            partner_sess = cand
            break

    if partner_sess:
        room_slug = f"rnd_{uuid.uuid4().hex[:12]}"
        my_sess.status = RandomMatchSession.STATUS_MATCHED
        my_sess.room_slug = room_slug
        my_sess.matched_profile = partner_sess.user
        my_sess.matched_anon_label = partner_sess.anon_label
        my_sess.save()

        partner_sess.status = RandomMatchSession.STATUS_MATCHED
        partner_sess.room_slug = room_slug
        partner_sess.matched_profile = active
        partner_sess.matched_anon_label = my_sess.anon_label
        partner_sess.save()

        return redirect('chat_room', room_name=room_slug)

    return redirect(f"/app/home/?waiting=1&interest={interested_in}")


@require_POST
def skip_random_match(request, room_name):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')

    curr = RandomMatchSession.objects.filter(user=active, room_slug=room_name).first()
    interested_in = curr.interested_in if curr else 'all'
    RandomMatchSession.objects.filter(room_slug=room_name).update(status=RandomMatchSession.STATUS_ENDED)

    my_sess = RandomMatchSession.objects.create(
        user=active,
        anon_label=f"Anonymous #{uuid.uuid4().hex[:4].upper()}",
        gender=active.gender or "",
        interested_in=interested_in,
        status=RandomMatchSession.STATUS_WAITING,
    )
    candidates = RandomMatchSession.objects.filter(
        status=RandomMatchSession.STATUS_WAITING
    ).exclude(user=active).select_related('user').order_by('updated_at')

    for cand in candidates:
        my_ok = (interested_in == 'all') or (cand.gender == interested_in)
        their_ok = (cand.interested_in == 'all') or (not active.gender) or (active.gender == cand.interested_in)
        if my_ok and their_ok:
            new_slug = f"rnd_{uuid.uuid4().hex[:12]}"
            my_sess.status = RandomMatchSession.STATUS_MATCHED
            my_sess.room_slug = new_slug
            my_sess.matched_profile = cand.user
            my_sess.matched_anon_label = cand.anon_label
            my_sess.save()

            cand.status = RandomMatchSession.STATUS_MATCHED
            cand.room_slug = new_slug
            cand.matched_profile = active
            cand.matched_anon_label = my_sess.anon_label
            cand.save()
            return redirect('chat_room', room_name=new_slug)

    return redirect(f"/app/home/?waiting=1&interest={interested_in}")


def tab_view(request, tab='home'):
    if tab not in {'home', 'search', 'noti', 'setting', 'profile', 'admin'}:
        tab = 'home'

    active_profile = _get_active_profile(request)
    if not active_profile:
        return redirect('auth_mode', mode='login')

    if tab == 'admin' and not active_profile.is_admin:
        tab = 'home'

    theme = _get_theme(request)
    saved_profiles = list(SProfile.objects.filter(private_id__in=_get_saved_ids(request)).exclude(role=SProfile.ROLE_BOT))
    (
        general_preview,
        general_pinned,
        general_muted,
        general_unread,
        bot_profile,
        bot_room,
        bot_preview,
        bot_pinned,
        bot_muted,
        bot_unread,
        dm_threads,
        group_items,
        blocked_ids,
        any_unread,
    ) = _build_home_lists(active_profile)

    friend_ids = set(Friendship.objects.filter(user=active_profile).values_list('friend__private_id', flat=True))
    pending_recv = list(FriendRequest.objects.filter(receiver=active_profile, status=FriendRequest.STATUS_PENDING).select_related('sender'))
    pending_sent_ids = set(FriendRequest.objects.filter(sender=active_profile, status=FriendRequest.STATUS_PENDING).values_list('receiver__private_id', flat=True))
    friends_profiles = list(SProfile.objects.filter(private_id__in=friend_ids))

    search_q = (request.GET.get('q') or '').strip()
    search_results = []
    qs = SProfile.objects.exclude(private_id=active_profile.private_id).exclude(role=SProfile.ROLE_BOT)
    if search_q:
        qs = qs.filter(
            Q(name__icontains=search_q)
            | Q(email__icontains=search_q)
            | Q(private_id__icontains=search_q)
        )
    for u in qs.order_by('name')[:40]:
        search_results.append({
            'user': u,
            'dm_slug': _dm_slug(active_profile.private_id, u.private_id),
            'is_friend': u.private_id in friend_ids,
            'is_pending': u.private_id in pending_sent_ids,
            'is_blocked': u.private_id in blocked_ids,
        })

    blocked_profiles = list(SProfile.objects.filter(private_id__in=blocked_ids))
    my_warnings = list(UserWarning.objects.filter(recipient=active_profile).order_by('-created_at'))
    bot_messages = list(
        OfficialBotMessage.objects.filter(Q(is_broadcast=True) | Q(recipient=active_profile)).order_by('-created_at')[:30]
    )
    all_users = list(SProfile.objects.exclude(role=SProfile.ROLE_BOT).order_by('id')) if active_profile.is_admin else []

    active_cutoff = timezone.now() - timedelta(minutes=15)
    online_count = SProfile.objects.exclude(role=SProfile.ROLE_BOT).filter(last_active_at__gte=active_cutoff).count()
    waiting_session = RandomMatchSession.objects.filter(user=active_profile, status=RandomMatchSession.STATUS_WAITING).first()
    matched_session = RandomMatchSession.objects.filter(user=active_profile, status=RandomMatchSession.STATUS_MATCHED).order_by('-updated_at').first()
    is_waiting_random = bool(waiting_session or request.GET.get('waiting') == '1')
    selected_interest = waiting_session.interested_in if waiting_session else (request.GET.get('interest') or 'all')

    return render(request, 'chat/app.html', {
        'screen': 'main',
        'tab': tab,
        'theme': theme,
        'active_profile': active_profile,
        'saved_profiles': saved_profiles,
        'general_preview': general_preview,
        'general_pinned': general_pinned,
        'general_muted': general_muted,
        'general_unread': general_unread,
        'bot_profile': bot_profile,
        'bot_room': bot_room,
        'bot_preview': bot_preview,
        'bot_pinned': bot_pinned,
        'bot_muted': bot_muted,
        'bot_unread': bot_unread,
        'dm_threads': dm_threads,
        'group_items': group_items,
        'friends_profiles': friends_profiles,
        'pending_recv': pending_recv,
        'pending_count': len(pending_recv),
        'blocked_profiles': blocked_profiles,
        'any_unread': any_unread,
        'search_q': search_q,
        'search_results': search_results,
        'my_warnings': my_warnings,
        'bot_messages': bot_messages,
        'all_users': all_users,
        'online_count': online_count,
        'is_waiting_random': is_waiting_random,
        'selected_interest': selected_interest,
        'matched_session': matched_session,
    })


@require_POST
def send_friend_request(request):
    active = _get_active_profile(request)
    target_pid = (request.POST.get('private_id') or '').strip()
    if active and target_pid and target_pid != active.private_id:
        target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
        if target:
            blocked = BlockedAccount.objects.filter(blocker=active, blocked=target).exists() or BlockedAccount.objects.filter(blocker=target, blocked=active).exists()
            already = Friendship.objects.filter(user=active, friend=target).exists()
            if not blocked and not already:
                FriendRequest.objects.get_or_create(sender=active, receiver=target, defaults={'status': FriendRequest.STATUS_PENDING})
    return redirect(request.POST.get('next') or '/app/search/')


@require_POST
def respond_friend_request(request, req_id):
    active = _get_active_profile(request)
    action = request.POST.get('action')
    if active:
        fr = FriendRequest.objects.filter(id=req_id, receiver=active).first()
        if fr:
            if action == 'accept':
                fr.status = FriendRequest.STATUS_ACCEPTED
                fr.save(update_fields=['status'])
                Friendship.objects.get_or_create(user=active, friend=fr.sender)
                Friendship.objects.get_or_create(user=fr.sender, friend=active)
            elif action == 'decline':
                fr.delete()
    return redirect('/app/noti/')


@require_POST
def unfriend(request):
    active = _get_active_profile(request)
    target_pid = (request.POST.get('private_id') or '').strip()
    if active and target_pid:
        target = SProfile.objects.filter(private_id=target_pid).first()
        if target:
            Friendship.objects.filter(user=active, friend=target).delete()
            Friendship.objects.filter(user=target, friend=active).delete()
            FriendRequest.objects.filter(sender=active, receiver=target).delete()
            FriendRequest.objects.filter(sender=target, receiver=active).delete()
    return redirect(request.POST.get('next') or '/app/noti/')


@require_POST
def chat_pref_action(request):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')
    room_key = (request.POST.get('room_key') or '').strip()
    action = request.POST.get('action')
    if room_key and action:
        pref, _ = ChatPrefs.objects.get_or_create(owner=active, room_key=room_key)
        if action == 'pin':
            pref.is_pinned = not pref.is_pinned
            pref.save(update_fields=['is_pinned'])
        elif action == 'mute':
            pref.is_muted = not pref.is_muted
            pref.save(update_fields=['is_muted'])
        elif action == 'delete_chat':
            pref.is_hidden = True
            pref.is_pinned = False
            pref.save(update_fields=['is_hidden', 'is_pinned'])
    return redirect(request.POST.get('next') or '/app/home/')


@require_POST
def room_header_action(request, room_name):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')
    action = request.POST.get('action')
    if action == 'clear':
        Message.objects.filter(room_name=room_name).delete()
    elif action == 'mute':
        pref, _ = ChatPrefs.objects.get_or_create(owner=active, room_key=room_name)
        pref.is_muted = not pref.is_muted
        pref.save(update_fields=['is_muted'])
    elif action == 'block':
        target_pid = (request.POST.get('target_pid') or '').strip()
        target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
        if target and target.private_id != active.private_id:
            BlockedAccount.objects.get_or_create(blocker=active, blocked=target)
    return redirect('chat_room', room_name=room_name)


@require_POST
def create_group_room(request):
    active_profile = _get_active_profile(request)
    if not active_profile:
        return redirect('auth_mode', mode='login')
    title = (request.POST.get('title') or '').strip()
    bio = (request.POST.get('bio') or '').strip()
    if title:
        base_slug = re.sub(r'[^a-zA-Z0-9]+', '-', title).strip('-').lower() or 'group'
        slug = f"grp_{base_slug}"
        counter = 1
        while ChatRoom.objects.filter(slug=slug).exists():
            slug = f"grp_{base_slug}_{counter}"
            counter += 1
        room = ChatRoom.objects.create(
            slug=slug,
            title=title[:100],
            bio=bio,
            kind=ChatRoom.KIND_GROUP,
            owner=active_profile,
        )
        GroupMembership.objects.get_or_create(room=room, member=active_profile, defaults={'is_banned': False})
        return redirect('chat_room', room_name=room.slug)
    return redirect('/app/home/')


@require_POST
def group_profile_update(request, room_name):
    active = _get_active_profile(request)
    room = ChatRoom.objects.filter(slug=room_name, kind=ChatRoom.KIND_GROUP).first()
    if active and room and ((room.owner_id == active.id) or active.is_admin):
        new_title = (request.POST.get('title') or '').strip()
        new_bio = (request.POST.get('bio') or '').strip()
        if new_title:
            room.title = new_title[:100]
        room.bio = new_bio
        room.save(update_fields=['title', 'bio'])
    return redirect('group_profile_detail', room_name=room_name)


@require_POST
def group_member_action(request, room_name):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')
    room = ChatRoom.objects.filter(slug=room_name, kind=ChatRoom.KIND_GROUP).first()
    if not room:
        return redirect('/app/home/')

    is_manager = (room.owner_id == active.id) or active.is_admin
    if not is_manager:
        return redirect('group_profile_detail', room_name=room_name)

    action = request.POST.get('action')
    target_pid = (request.POST.get('target_pid') or '').strip()
    target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
    if target:
        gm, _ = GroupMembership.objects.get_or_create(room=room, member=target)
        if action == 'invite':
            gm.is_banned = False
            gm.save(update_fields=['is_banned'])
        elif action == 'kick':
            gm.delete()
        elif action == 'ban':
            gm.is_banned = True
            gm.save(update_fields=['is_banned'])
    return redirect('group_profile_detail', room_name=room_name)


@require_POST
def leave_group(request, room_name):
    active = _get_active_profile(request)
    room = ChatRoom.objects.filter(slug=room_name, kind=ChatRoom.KIND_GROUP).first()
    if active and room:
        GroupMembership.objects.filter(room=room, member=active).delete()
        if room.owner_id == active.id:
            next_member = GroupMembership.objects.filter(room=room, is_banned=False).select_related('member').first()
            if next_member:
                room.owner = next_member.member
                room.save(update_fields=['owner'])
            else:
                Message.objects.filter(room_name=room.slug).delete()
                room.delete()
    return redirect('/app/home/')


@require_POST
def delete_group(request, room_name):
    active = _get_active_profile(request)
    room = ChatRoom.objects.filter(slug=room_name, kind=ChatRoom.KIND_GROUP).first()
    if active and room and ((room.owner_id == active.id) or active.is_admin):
        Message.objects.filter(room_name=room.slug).delete()
        room.delete()
    return redirect('/app/home/')


def join_group_by_invite(request, invite_code):
    active = _get_active_profile(request)
    if not active:
        return redirect('auth_mode', mode='login')
    room = ChatRoom.objects.filter(invite_code=invite_code, kind=ChatRoom.KIND_GROUP).first()
    if not room:
        return redirect('/app/home/')
    gm, _ = GroupMembership.objects.get_or_create(room=room, member=active, defaults={'is_banned': False})
    if gm.is_banned:
        return redirect('/app/home/')
    return redirect('chat_room', room_name=room.slug)


def group_profile_detail(request, room_name):
    active_profile = _get_active_profile(request)
    if not active_profile:
        return redirect('auth_mode', mode='login')
    room = ChatRoom.objects.filter(slug=room_name, kind=ChatRoom.KIND_GROUP).select_related('owner').first()
    if not room:
        return redirect('/app/home/')
    memberships = list(GroupMembership.objects.filter(room=room).select_related('member'))
    can_manage = (room.owner_id == active_profile.id) or active_profile.is_admin
    is_member = any(m.member_id == active_profile.id and not m.is_banned for m in memberships)
    return render(request, 'chat/app.html', {
        'screen': 'group_detail',
        'theme': _get_theme(request),
        'active_profile': active_profile,
        'group_room': room,
        'memberships': memberships,
        'can_manage': can_manage,
        'is_member': is_member,
        'invite_code': room.invite_code,
    })


@require_POST
def block_account(request):
    active = _get_active_profile(request)
    target_pid = (request.POST.get('private_id') or '').strip()
    if active and target_pid and target_pid != active.private_id:
        target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
        if target:
            BlockedAccount.objects.get_or_create(blocker=active, blocked=target)
            Friendship.objects.filter(user=active, friend=target).delete()
            Friendship.objects.filter(user=target, friend=active).delete()
    return redirect(request.POST.get('next') or '/app/setting/')


@require_POST
def unblock_account(request):
    active = _get_active_profile(request)
    target_pid = (request.POST.get('private_id') or '').strip()
    if active and target_pid:
        target = SProfile.objects.filter(private_id=target_pid).first()
        if target:
            BlockedAccount.objects.filter(blocker=active, blocked=target).delete()
    return redirect(request.POST.get('next') or '/app/setting/')


def user_profile_detail(request, private_id):
    active_profile = _get_active_profile(request)
    if not active_profile:
        return redirect('auth_mode', mode='login')
    target = SProfile.objects.filter(private_id=private_id).first()
    if not target:
        return redirect('/app/home/')
    is_blocked = BlockedAccount.objects.filter(blocker=active_profile, blocked=target).exists()
    is_friend = Friendship.objects.filter(user=active_profile, friend=target).exists()
    is_pending = FriendRequest.objects.filter(sender=active_profile, receiver=target, status=FriendRequest.STATUS_PENDING).exists()
    bot_profile, bot_room = _ensure_system_defaults()
    target_chat_slug = bot_room.slug if (target.is_bot and bot_room) else _dm_slug(active_profile.private_id, target.private_id)
    return render(request, 'chat/app.html', {
        'screen': 'user_detail',
        'theme': _get_theme(request),
        'active_profile': active_profile,
        'target_user': target,
        'target_chat_slug': target_chat_slug,
        'is_blocked': is_blocked,
        'is_friend': is_friend,
        'is_pending': is_pending,
    })


def chat_room(request, room_name):
    active_profile = _get_active_profile(request)
    if not active_profile:
        return redirect('auth_mode', mode='login')

    bot_profile, bot_room = _ensure_system_defaults()
    pref, _ = ChatPrefs.objects.get_or_create(owner=active_profile, room_key=room_name)
    pref.last_read_at = timezone.now()
    pref.is_hidden = False
    pref.save(update_fields=['last_read_at', 'is_hidden'])

    header_title = room_name
    header_sub = "Chat room"
    header_initial = room_name[:1].upper() or "S"
    header_avatar_url = None
    header_badge_role = None
    header_target_url = None
    dm_partner = None
    group_room = None
    is_dm = False
    is_bot_room = bool(bot_room and room_name == bot_room.slug)
    is_random_room = room_name.startswith('rnd_')
    matched_partner = None
    matched_anon_label = "Anonymous"
    my_anon_label = "Anonymous"

    if is_random_room:
        my_sess = RandomMatchSession.objects.filter(user=active_profile, room_slug=room_name).order_by('-id').first()
        if my_sess:
            my_anon_label = my_sess.anon_label
            matched_partner = my_sess.matched_profile
            matched_anon_label = my_sess.matched_anon_label or "Anonymous"
        header_title = matched_anon_label
        header_sub = "Anonymous Random Chat"
        header_initial = "A"
    elif room_name == 'general':
        header_title = "General"
        header_sub = "Public chat room for everyone"
        header_initial = "G"
    elif is_bot_room and bot_profile:
        header_title = bot_profile.name
        header_sub = "Official Service Bot"
        header_initial = bot_profile.initial
        header_badge_role = SProfile.ROLE_BOT
        header_target_url = f"/user/{bot_profile.private_id}/"
    elif room_name.startswith('dm_'):
        is_dm = True
        parts = room_name.split('_')
        if len(parts) >= 3:
            other_pid = parts[2] if parts[1] == active_profile.private_id else parts[1]
            dm_partner = SProfile.objects.filter(private_id=other_pid).first()
            if dm_partner:
                header_title = dm_partner.name
                header_sub = dm_partner.private_id
                header_initial = dm_partner.initial
                header_avatar_url = dm_partner.avatar.url if dm_partner.avatar else None
                header_badge_role = dm_partner.role
                header_target_url = f"/user/{dm_partner.private_id}/"
    else:
        group_room = ChatRoom.objects.filter(slug=room_name, kind=ChatRoom.KIND_GROUP).first()
        if group_room:
            header_title = group_room.title
            header_sub = "Group chat"
            header_initial = group_room.initial
            header_target_url = f"/group/{group_room.slug}/profile/"

    raw_msgs = list(Message.objects.filter(room_name=room_name).select_related('sender')[:120])
    msgs = []
    for m in raw_msgs:
        has_img = m.has_active_image
        if is_random_room:
            is_mine_msg = (m.sender_private_id == active_profile.private_id)
            disp_name = my_anon_label if is_mine_msg else matched_anon_label
            disp_init = "A"
            disp_av = None
            disp_role = "user"
            av_link = ""
        else:
            disp_name = m.sender_name
            disp_init = m.sender.initial if m.sender else (m.sender_name[:1].upper() or "S")
            disp_av = m.sender.avatar.url if (m.sender and m.sender.avatar) else None
            disp_role = m.sender_role
            av_link = f"/user/{m.sender_private_id}/"

        msgs.append({
            'id': m.id,
            'sender_name': disp_name,
            'sender_initial': disp_init,
            'sender_avatar_url': disp_av,
            'sender_private_id': m.sender_private_id,
            'sender_role': disp_role,
            'avatar_link': av_link,
            'reply_to': m.reply_to_text,
            'content': m.content,
            'image_url': m.image.url if has_img else None,
            'download_url': f"/download-image/{m.id}/" if (has_img and m.view_mode == Message.VIEW_MODE_NORMAL) else None,
            'has_image': has_img,
            'view_mode': m.view_mode,
            'view_seconds': m.view_seconds,
            'is_edited': m.is_edited,
            'timestamp': m.timestamp.strftime('%H:%M'),
        })

    return render(request, 'chat/app.html', {
        'screen': 'room',
        'theme': _get_theme(request),
        'active_profile': active_profile,
        'room_name': room_name,
        'room_muted': pref.is_muted,
        'is_dm': is_dm,
        'is_bot_room': is_bot_room,
        'is_random_room': is_random_room,
        'matched_partner': matched_partner,
        'dm_partner': dm_partner,
        'group_room': group_room,
        'header_title': header_title,
        'header_sub': header_sub,
        'header_initial': header_initial,
        'header_avatar_url': header_avatar_url,
        'header_badge_role': header_badge_role,
        'header_target_url': header_target_url,
        'messages': msgs,
    })


@require_POST
def update_my_profile(request):
    active_profile = _get_active_profile(request)
    if active_profile:
        name = (request.POST.get('name') or '').strip()
        bio = (request.POST.get('bio') or '').strip()
        gender = (request.POST.get('gender') or '').strip()
        bday_raw = (request.POST.get('birthday') or '').strip()
        avatar_file = request.FILES.get('avatar')

        if name:
            active_profile.name = name
            Message.objects.filter(sender_private_id=active_profile.private_id).update(sender_name=name)
        active_profile.bio = bio
        if gender in {'', 'male', 'female', 'other'}:
            active_profile.gender = gender
        if bday_raw:
            try:
                active_profile.birthday = datetime.strptime(bday_raw, '%Y-%m-%d').date()
            except ValueError:
                pass
        else:
            active_profile.birthday = None

        if avatar_file:
            if active_profile.avatar:
                active_profile.avatar.delete(save=False)
            active_profile.avatar = avatar_file

        active_profile.save()
        sync_auth_user_for_profile(active_profile)
    return redirect('/app/profile/')


@require_POST
def set_theme_mode(request):
    mode = request.POST.get('theme')
    if mode in {'light', 'dark'}:
        request.session['stalk_theme'] = mode
    return redirect('/app/setting/')


@require_POST
def admin_set_role(request):
    active_profile = _get_active_profile(request)
    if not active_profile or not active_profile.is_admin:
        return redirect('/app/home/')
    target_pid = (request.POST.get('private_id') or '').strip()
    new_role = request.POST.get('role')
    target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
    if target and not target.is_creator and new_role in {SProfile.ROLE_USER, SProfile.ROLE_ADMIN}:
        target.role = new_role
        target.save(update_fields=['role'])
        sync_auth_user_for_profile(target)
        Message.objects.filter(sender_private_id=target.private_id).update(sender_role=new_role)
    return redirect('/app/admin/')


@require_POST
def admin_toggle_ban(request):
    active_profile = _get_active_profile(request)
    if not active_profile or not active_profile.is_admin:
        return redirect('/app/home/')
    target_pid = (request.POST.get('private_id') or '').strip()
    target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
    if target and target.private_id != active_profile.private_id and not target.is_creator:
        target.is_banned = not target.is_banned
        target.save(update_fields=['is_banned'])
    return redirect('/app/admin/')


@require_POST
def admin_send_warning(request):
    active_profile = _get_active_profile(request)
    if not active_profile or not active_profile.is_admin:
        return redirect('/app/home/')
    target_pid = (request.POST.get('private_id') or '').strip()
    reason = (request.POST.get('reason') or '').strip()
    target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
    if target and reason:
        UserWarning.objects.create(recipient=target, issued_by=active_profile, reason=reason)
        target.warning_count += 1
        target.save(update_fields=['warning_count'])
    return redirect('/app/admin/')


@require_POST
def admin_bot_dispatch(request):
    active_profile = _get_active_profile(request)
    if not active_profile or not active_profile.is_admin:
        return redirect('/app/home/')

    bot_profile, _ = _ensure_system_defaults()
    if not bot_profile:
        return redirect('/app/admin/')
    scope = request.POST.get('scope', 'all')
    target_pid = (request.POST.get('target_private_id') or '').strip()
    content = (request.POST.get('content') or '').strip()
    if not content:
        return redirect('/app/admin/')

    if scope == 'all':
        OfficialBotMessage.objects.create(
            bot_profile=bot_profile,
            sender_admin=active_profile,
            recipient=None,
            is_broadcast=True,
            content=content,
        )
        for u in SProfile.objects.exclude(role=SProfile.ROLE_BOT):
            dm_slug = _dm_slug(bot_profile.private_id, u.private_id)
            Message.objects.create(
                room_name=dm_slug,
                sender=bot_profile,
                sender_name=bot_profile.name,
                sender_private_id=bot_profile.private_id,
                sender_role=SProfile.ROLE_BOT,
                content=content,
            )
    else:
        target = SProfile.objects.filter(private_id=target_pid).exclude(role=SProfile.ROLE_BOT).first()
        if target:
            OfficialBotMessage.objects.create(
                bot_profile=bot_profile,
                sender_admin=active_profile,
                recipient=target,
                is_broadcast=False,
                content=content,
            )
            dm_slug = _dm_slug(bot_profile.private_id, target.private_id)
            Message.objects.create(
                room_name=dm_slug,
                sender=bot_profile,
                sender_name=bot_profile.name,
                sender_private_id=bot_profile.private_id,
                sender_role=SProfile.ROLE_BOT,
                content=content,
            )
    return redirect('/app/admin/')


@require_POST
def upload_image(request, room_name):
    active_profile = _get_active_profile(request)
    if not active_profile:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
    if active_profile.is_banned:
        return JsonResponse({'error': 'Account suspended'}, status=403)
    uploaded = request.FILES.get('image')
    if not uploaded:
        return JsonResponse({'error': 'No image'}, status=400)
    caption = (request.POST.get('caption') or '').strip()
    reply_to = (request.POST.get('reply_to') or '').strip()[:200]
    view_mode = (request.POST.get('view_mode') or Message.VIEW_MODE_NORMAL).strip()
    if view_mode not in {Message.VIEW_MODE_NORMAL, Message.VIEW_MODE_ONCE, Message.VIEW_MODE_TIMED}:
        view_mode = Message.VIEW_MODE_NORMAL
    try:
        view_seconds = max(1, min(300, int(request.POST.get('view_seconds') or 10))) if view_mode == Message.VIEW_MODE_TIMED else 0
    except ValueError:
        view_seconds = 10 if view_mode == Message.VIEW_MODE_TIMED else 0

    msg = Message.objects.create(
        room_name=room_name,
        sender=active_profile,
        sender_name=active_profile.name,
        sender_private_id=active_profile.private_id,
        sender_role=active_profile.role,
        reply_to_text=reply_to,
        content=caption,
        image=uploaded,
        view_mode=view_mode,
        view_seconds=view_seconds,
    )
    ChatPrefs.objects.filter(room_key=room_name).update(is_hidden=False)
    return JsonResponse({
        'id': msg.id,
        'image_url': msg.image.url,
        'download_url': f"/download-image/{msg.id}/" if view_mode == Message.VIEW_MODE_NORMAL else None,
        'view_mode': msg.view_mode,
        'view_seconds': msg.view_seconds,
    })


@require_POST
def consume_view_once(request, message_id):
    msg = Message.objects.filter(id=message_id).first()
    if not msg or msg.view_mode != Message.VIEW_MODE_ONCE:
        return JsonResponse({'ok': True})
    if msg.image:
        msg.image.delete(save=False)
        msg.image = None
        msg.image_expires_at = None
        msg.viewed_once = True
        msg.save(update_fields=['image', 'image_expires_at', 'viewed_once'])
    return JsonResponse({'ok': True})


@require_POST
def edit_message_post(request, message_id):
    active_profile = _get_active_profile(request)
    if not active_profile:
        return JsonResponse({'error': 'Unauthorized'}, status=401)
    msg = Message.objects.filter(id=message_id).first()
    if not msg or msg.sender_private_id != active_profile.private_id:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    content = (request.POST.get('content') or '').strip()
    if content:
        msg.content = content
    new_photo = request.FILES.get('image')
    if new_photo:
        if msg.image:
            msg.image.delete(save=False)
        msg.image = new_photo
        msg.image_expires_at = timezone.now() + timedelta(hours=24)
    msg.is_edited = True
    msg.save()

    has_img = msg.has_active_image
    return JsonResponse({
        'id': msg.id,
        'content': msg.content,
        'image_url': msg.image.url if has_img else None,
        'download_url': f"/download-image/{msg.id}/" if (has_img and msg.view_mode == Message.VIEW_MODE_NORMAL) else None,
        'is_edited': True,
    })


def download_image(request, message_id):
    msg = Message.objects.filter(id=message_id).first()
    if not msg or not msg.has_active_image or msg.view_mode != Message.VIEW_MODE_NORMAL:
        raise Http404("Image unavailable or expired.")
    return FileResponse(msg.image.open('rb'), as_attachment=True, filename=msg.image.name.split('/')[-1])


import json
from django.http import JsonResponse
from django.contrib.auth.models import User
from django.views.decorators.http import require_POST
from .models import SProfile, Message


@require_POST
def admin_control_action(request):
    actor_pid = (request.POST.get('actor_pid') or '').strip()
    actor = SProfile.objects.filter(private_id=actor_pid).first()
    if not actor or getattr(actor, 'role', '') not in ('admin', 'creator'):
        return JsonResponse({'ok': False, 'error': 'Admin or Creator permission required.'}, status=403)

    op = (request.POST.get('op') or '').strip()
    target_pid = (request.POST.get('target_pid') or '').strip()
    target = SProfile.objects.filter(private_id=target_pid).first() if target_pid else None

    if op == 'broadcast':
        title = (request.POST.get('title') or 'Admin Notice').strip()[:80]
        body = (request.POST.get('body') or '').strip()
        mode = (request.POST.get('mode') or 'single').strip()
        raw_targets = (request.POST.get('targets') or '').strip()
        if not body:
            return JsonResponse({'ok': False, 'error': 'Broadcast message is required.'}, status=400)

        if mode == 'all':
            recipients = list(SProfile.objects.exclude(private_id=actor.private_id))
        else:
            pids = [p.strip() for p in raw_targets.replace(',', ' ').split() if p.strip()]
            recipients = list(SProfile.objects.filter(private_id__in=pids))

        sent_count = 0
        for r in recipients:
            pair = sorted([actor.private_id, r.private_id])
            room_id = f"dm_{pair[0]}_{pair[1]}"
            Message.objects.create(
                room_name=room_id,
                sender=actor,
                sender_name=actor.name,
                sender_private_id=actor.private_id,
                sender_role=actor.role,
                content=f"[{title}] {body}",
            )
            sent_count += 1
        return JsonResponse({'ok': True, 'sent': sent_count})

    if not target:
        return JsonResponse({'ok': False, 'error': 'Target user not found.'}, status=404)

    if op == 'set_role':
        new_role = (request.POST.get('role') or 'user').strip()
        if new_role not in ('user', 'admin', 'creator'):
            new_role = 'user'
        target.role = new_role
        target.save()
    elif op == 'toggle_ban':
        target.is_banned = not bool(getattr(target, 'is_banned', False))
        target.save(update_fields=['is_banned'])
    elif op == 'edit_profile':
        new_name = (request.POST.get('name') or '').strip()
        new_bio = (request.POST.get('bio') or '').strip()
        if new_name:
            target.name = new_name[:80]
        if hasattr(target, 'bio'):
            target.bio = new_bio[:240]
        target.save()
    elif op == 'reset_password':
        new_pw = (request.POST.get('password') or '').strip()
        if len(new_pw) < 4:
            return JsonResponse({'ok': False, 'error': 'Password must be at least 4 characters.'}, status=400)
        uname = getattr(target, 'username', '') or target.private_id
        u = User.objects.filter(username=uname).first()
        if not u:
            u = User.objects.create_user(username=uname, password=new_pw)
        else:
            u.set_password(new_pw)
        if getattr(target, 'role', '') in ('admin', 'creator'):
            u.is_staff = True
            u.is_superuser = (target.role == 'creator')
        else:
            u.is_staff = False
            u.is_superuser = False
        u.save()
    elif op == 'delete_user':
        uname = getattr(target, 'username', '') or target.private_id
        User.objects.filter(username=uname).delete()
        target.delete()
        return JsonResponse({'ok': True, 'deleted': target_pid})
    else:
        return JsonResponse({'ok': False, 'error': 'Unknown operation.'}, status=400)

    return JsonResponse({
        'ok': True,
        'user': {
            'private_id': target.private_id,
            'name': target.name,
            'role': getattr(target, 'role', 'user'),
            'is_banned': bool(getattr(target, 'is_banned', False)),
        },
    })
