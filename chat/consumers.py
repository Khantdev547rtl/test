import json
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from .models import Message, SProfile


class StalkChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.room_name = self.scope['url_route']['kwargs']['room_name']
        self.room_group_name = f"stalk_{self.room_name}"
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data:
            return
        data = json.loads(text_data)
        action = data.get('action', 'message')
        pid = (data.get('private_id') or '').strip()

        if action == 'typing':
            profile = await self._get_profile(pid)
            label = profile.name if profile else 'Someone'
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'chat_typing',
                    'private_id': pid,
                    'label': label,
                    'is_typing': bool(data.get('is_typing')),
                },
            )
            return

        if action == 'react':
            msg_id = data.get('message_id')
            emoji = (data.get('emoji') or '').strip()
            if msg_id and emoji:
                reactions = await self._toggle_reaction(msg_id, emoji)
                if reactions is not None:
                    await self.channel_layer.group_send(
                        self.room_group_name,
                        {
                            'type': 'chat_reaction',
                            'message_id': int(msg_id),
                            'reactions': reactions,
                        },
                    )
            return

        if action == 'delete':
            msg_id = data.get('message_id')
            deleted = await self._delete_message(msg_id, pid)
            if deleted:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {'type': 'chat_delete', 'message_id': int(msg_id)},
                )
            return

        if action == 'edit':
            msg_id = data.get('message_id')
            new_text = (data.get('content') or '').strip()
            payload = await self._edit_message(msg_id, pid, new_text)
            if payload:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {'type': 'chat_edit', 'message': payload},
                )
            return

        if action == 'image_uploaded':
            msg_id = data.get('message_id')
            payload = await self._serialize_message_by_id(msg_id)
            if payload:
                await self.channel_layer.group_send(
                    self.room_group_name,
                    {'type': 'chat_message', 'message': payload},
                )
            return

        if action in ('call_offer', 'call_answer', 'call_ice', 'call_end'):
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'call_signal',
                    'signal_type': action,
                    'sender_id': pid,
                    'target_id': (data.get('target_id') or '').strip(),
                    'is_group': bool(data.get('is_group')),
                    'payload': data.get('payload'),
                },
            )
            return

        content = (data.get('message') or '').strip()
        reply_to = (data.get('reply_to') or '').strip()[:200]
        if not content:
            return
        payload = await self._create_message(pid, content, reply_to)
        if payload:
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'chat_message', 'message': payload},
            )

    async def chat_message(self, event):
        await self.send(text_data=json.dumps({'type': 'message', 'message': event['message']}))

    async def chat_typing(self, event):
        await self.send(text_data=json.dumps({
            'type': 'typing',
            'private_id': event['private_id'],
            'label': event['label'],
            'is_typing': event['is_typing'],
        }))

    async def chat_reaction(self, event):
        await self.send(text_data=json.dumps({
            'type': 'reaction',
            'message_id': event['message_id'],
            'reactions': event['reactions'],
        }))

    async def chat_edit(self, event):
        await self.send(text_data=json.dumps({'type': 'edit', 'message': event['message']}))

    async def chat_delete(self, event):
        await self.send(text_data=json.dumps({'type': 'delete', 'message_id': event['message_id']}))

    async def call_signal(self, event):
        await self.send(text_data=json.dumps({
            'type': 'call_signal',
            'signal_type': event['signal_type'],
            'sender_id': event['sender_id'],
            'target_id': event.get('target_id', ''),
            'is_group': event.get('is_group', False),
            'payload': event['payload'],
        }))

    @database_sync_to_async
    def _get_profile(self, pid):
        return SProfile.objects.filter(private_id=pid).first()

    @database_sync_to_async
    def _create_message(self, pid, content, reply_to):
        profile = SProfile.objects.filter(private_id=pid).first()
        if not profile or getattr(profile, 'is_banned', False):
            return None
        msg = Message.objects.create(
            room_name=self.room_name,
            sender=profile,
            sender_name=profile.name,
            sender_private_id=profile.private_id,
            sender_role=profile.role,
            reply_to_text=reply_to,
            content=content,
        )
        return self._serialize(msg, profile)

    @database_sync_to_async
    def _serialize_message_by_id(self, msg_id):
        msg = Message.objects.filter(id=msg_id).select_related('sender').first()
        if not msg:
            return None
        return self._serialize(msg, msg.sender)

    @database_sync_to_async
    def _toggle_reaction(self, msg_id, emoji):
        msg = Message.objects.filter(id=msg_id).first()
        if not msg:
            return None
        rx = dict(msg.reactions_json or {})
        rx[emoji] = int(rx.get(emoji, 0)) + 1
        msg.reactions_json = rx
        msg.save(update_fields=['reactions_json'])
        return rx

    @database_sync_to_async
    def _edit_message(self, msg_id, pid, new_text):
        msg = Message.objects.filter(id=msg_id, sender_private_id=pid).first()
        if not msg:
            return None
        if new_text:
            msg.content = new_text
        msg.is_edited = True
        msg.save()
        return self._serialize(msg, msg.sender)

    @database_sync_to_async
    def _delete_message(self, msg_id, pid):
        deleted, _ = Message.objects.filter(id=msg_id, sender_private_id=pid).delete()
        return deleted > 0

    def _serialize(self, msg, profile):
        has_img = getattr(msg, 'has_active_image', bool(getattr(msg, 'image', None)))
        return {
            'id': msg.id,
            'sender_private_id': msg.sender_private_id,
            'sender_name': msg.sender_name,
            'sender_initial': ((getattr(profile, 'initial', '') or msg.sender_name[:1] or 'S')).upper(),
            'sender_avatar_url': (profile.avatar.url if (profile and getattr(profile, 'avatar', None)) else ''),
            'content': msg.content,
            'reply_to': getattr(msg, 'reply_to_text', ''),
            'image_url': (msg.image.url if (has_img and getattr(msg, 'image', None)) else ''),
            'download_url': (f"/download-image/{msg.id}/" if has_img else ''),
            'view_mode': getattr(msg, 'view_mode', 'normal'),
            'view_seconds': getattr(msg, 'view_seconds', 0),
            'is_edited': getattr(msg, 'is_edited', False),
            'reactions': getattr(msg, 'reactions_json', None) or {},
        }
