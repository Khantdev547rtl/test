import json
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from .models import BlockedAccount, ChatPrefs, Message, RandomMatchSession, SProfile


class ChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.room_name = self.scope['url_route']['kwargs']['room_name']
        self.room_group_name = f'stalk_{self.room_name}'
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    async def receive(self, text_data):
        data = json.loads(text_data)
        action = data.get('action', 'message')

        if action == 'edit':
            msg_id = data.get('message_id')
            new_text = (data.get('content') or '').strip()
            requester_pid = (data.get('private_id') or '').strip()
            if msg_id and requester_pid:
                payload = await self.edit_message(self.room_name, msg_id, requester_pid, new_text)
                if payload:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            'type': 'msg_edited',
                            'payload': payload,
                        }
                    )
            return

        if action == 'delete':
            msg_id = data.get('message_id')
            requester_pid = (data.get('private_id') or '').strip()
            ok = await self.delete_own_message(msg_id, requester_pid)
            if ok:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        'type': 'msg_deleted',
                        'message_id': msg_id,
                    }
                )
            return

        if action == 'image_uploaded':
            msg_id = data.get('message_id')
            payload = await self.get_message_payload(self.room_name, msg_id)
            if payload:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {
                        'type': 'new_msg',
                        'payload': payload,
                    }
                )
            return

        text = (data.get('message') or '').strip()
        sender_pid = (data.get('private_id') or '').strip()
        reply_to = (data.get('reply_to') or '').strip()[:200]
        if not text or not sender_pid:
            return

        sender = await self.get_sender(sender_pid)
        if not sender:
            return

        if sender.is_banned:
            await self.send(text_data=json.dumps({
                'type': 'error',
                'error': 'Your account is suspended.'
            }))
            return

        if await self.is_blocked_dm(self.room_name, sender):
            await self.send(text_data=json.dumps({
                'type': 'error',
                'error': 'Direct messaging is unavailable because of a block.'
            }))
            return

        payload = await self.create_message(self.room_name, sender, text, reply_to)
        await self.channel_layer.group_send(
            self.room_group_name,
            {
                'type': 'new_msg',
                'payload': payload,
            }
        )

    async def new_msg(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message',
            'message': event['payload'],
        }))

    async def msg_edited(self, event):
        await self.send(text_data=json.dumps({
            'type': 'edit',
            'message': event['payload'],
        }))

    async def msg_deleted(self, event):
        await self.send(text_data=json.dumps({
            'type': 'delete',
            'message_id': event['message_id'],
        }))

    @database_sync_to_async
    def get_sender(self, pid):
        return SProfile.objects.filter(private_id=pid).first()

    @database_sync_to_async
    def is_blocked_dm(self, room_name, sender):
        if not room_name.startswith('dm_'):
            return False
        parts = room_name.split('_')
        if len(parts) < 3:
            return False
        other_pid = parts[2] if parts[1] == sender.private_id else parts[1]
        other = SProfile.objects.filter(private_id=other_pid).first()
        if not other:
            return False
        return (
            BlockedAccount.objects.filter(blocker=sender, blocked=other).exists()
            or BlockedAccount.objects.filter(blocker=other, blocked=sender).exists()
        )

    @database_sync_to_async
    def _anon_name_for_room(self, room_name, sender):
        if not room_name.startswith('rnd_'):
            return sender.name, sender.initial
        sess = RandomMatchSession.objects.filter(room_slug=room_name, user=sender).order_by('-id').first()
        label = sess.anon_label if sess else "Anonymous"
        return label, "A"

    @database_sync_to_async
    def create_message(self, room_name, sender, text, reply_to):
        disp_name, disp_init = self._anon_name_for_room_sync(room_name, sender)
        msg = Message.objects.create(
            room_name=room_name,
            sender=sender,
            sender_name=sender.name,
            sender_private_id=sender.private_id,
            sender_role=sender.role,
            reply_to_text=reply_to,
            content=text,
        )
        ChatPrefs.objects.filter(room_key=room_name).update(is_hidden=False)
        return {
            'id': msg.id,
            'sender_name': disp_name,
            'sender_initial': disp_init,
            'sender_avatar_url': None if room_name.startswith('rnd_') else (sender.avatar.url if sender.avatar else None),
            'sender_private_id': msg.sender_private_id,
            'sender_role': 'user' if room_name.startswith('rnd_') else msg.sender_role,
            'reply_to': msg.reply_to_text,
            'content': msg.content,
            'image_url': None,
            'download_url': None,
            'is_edited': False,
        }

    def _anon_name_for_room_sync(self, room_name, sender):
        if not room_name.startswith('rnd_'):
            return sender.name, sender.initial
        sess = RandomMatchSession.objects.filter(room_slug=room_name, user=sender).order_by('-id').first()
        label = sess.anon_label if sess else "Anonymous"
        return label, "A"

    @database_sync_to_async
    def get_message_payload(self, room_name, msg_id):
        msg = Message.objects.filter(id=msg_id).select_related('sender').first()
        if not msg:
            return None
        has_img = msg.has_active_image
        if msg.sender and room_name.startswith('rnd_'):
            disp_name, disp_init = self._anon_name_for_room_sync(room_name, msg.sender)
            av_url = None
            role_out = 'user'
        else:
            disp_name = msg.sender_name
            disp_init = msg.sender.initial if msg.sender else (msg.sender_name[:1].upper() or "S")
            av_url = msg.sender.avatar.url if (msg.sender and msg.sender.avatar) else None
            role_out = msg.sender_role
        return {
            'id': msg.id,
            'sender_name': disp_name,
            'sender_initial': disp_init,
            'sender_avatar_url': av_url,
            'sender_private_id': msg.sender_private_id,
            'sender_role': role_out,
            'reply_to': msg.reply_to_text,
            'content': msg.content,
            'image_url': msg.image.url if has_img else None,
            'download_url': f"/download-image/{msg.id}/" if has_img else None,
            'is_edited': msg.is_edited,
        }

    @database_sync_to_async
    def edit_message(self, room_name, msg_id, requester_pid, new_text):
        msg = Message.objects.filter(id=msg_id).select_related('sender').first()
        if not msg or msg.sender_private_id != requester_pid:
            return None
        if new_text:
            msg.content = new_text
        msg.is_edited = True
        msg.save(update_fields=['content', 'is_edited'])
        has_img = msg.has_active_image
        if msg.sender and room_name.startswith('rnd_'):
            disp_name, disp_init = self._anon_name_for_room_sync(room_name, msg.sender)
            av_url = None
            role_out = 'user'
        else:
            disp_name = msg.sender_name
            disp_init = msg.sender.initial if msg.sender else (msg.sender_name[:1].upper() or "S")
            av_url = msg.sender.avatar.url if (msg.sender and msg.sender.avatar) else None
            role_out = msg.sender_role
        return {
            'id': msg.id,
            'sender_name': disp_name,
            'sender_initial': disp_init,
            'sender_avatar_url': av_url,
            'sender_private_id': msg.sender_private_id,
            'sender_role': role_out,
            'reply_to': msg.reply_to_text,
            'content': msg.content,
            'image_url': msg.image.url if has_img else None,
            'download_url': f"/download-image/{msg.id}/" if has_img else None,
            'is_edited': True,
        }

    @database_sync_to_async
    def delete_own_message(self, msg_id, requester_pid):
        msg = Message.objects.filter(id=msg_id).first()
        if not msg or msg.sender_private_id != requester_pid:
            return False
        if msg.image:
            msg.image.delete(save=False)
        msg.delete()
        return True
