from django.conf import settings
from django.core import signing
from django.urls import reverse

from api.groups.models import GroupMember


# "." keeps the token free of characters that email apps may cut a link at.
signer = signing.Signer(salt=settings.SECRET_KEY, sep=".")


# The token names one membership, so it stops working by itself once that member leaves the group.
def generate_invitation_token(member):
    return signer.sign_object({"member_id": member.id, "group_id": member.group_id})


# Return the member an invitation was made for, or None if the token is invalid or the membership is gone.
def get_invited_member(token):
    try:
        payload = signer.unsign_object(token)
    except signing.BadSignature:
        return None
    return GroupMember.objects.select_related("group", "user").filter(id=payload["member_id"], group_id=payload["group_id"]).first()


def build_invitation_link(member):
    return f"{settings.INVITE_BASE_URL}{reverse('group_invitation', args=[generate_invitation_token(member)])}"
