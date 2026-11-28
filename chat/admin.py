from django.contrib import admin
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
)

admin.site.register(SProfile)
admin.site.register(RandomMatchSession)
admin.site.register(FriendRequest)
admin.site.register(Friendship)
admin.site.register(BlockedAccount)
admin.site.register(ChatRoom)
admin.site.register(GroupMembership)
admin.site.register(ChatPrefs)
admin.site.register(Message)
admin.site.register(UserWarning)
admin.site.register(OfficialBotMessage)
