import logging

from celery import shared_task

from django.conf import settings
from django.db import transaction

from api.core.otp_helper import send_group_invitation_email
from api.groups.invitations import build_invitation_link
from api.groups.models import GroupMember


logger = logging.getLogger(__name__)


@shared_task(name="api.groups.tasks.send_group_invitations", ignore_result=True)
def send_group_invitations(member_ids):
    """Email each of the given members the link to their group."""
    if not settings.INVITE_BASE_URL:
        logger.error("INVITE_BASE_URL is not set, so group invitation emails were not sent.")
        return

    members = GroupMember.objects.filter(id__in=member_ids, status__in=GroupMember.ACTIVE_STATUSES).select_related("user", "group__created_by")
    for member in members:
        send_group_invitation_email(member=member, inviter=member.group.created_by, group=member.group, invitation_link=build_invitation_link(member))


# Send the invitations in the background once the members are saved, or right away if the queue can't be reached.
def queue_group_invitations(members):
    member_ids = [member.id for member in members]

    def send():
        try:
            send_group_invitations.apply_async(args=[member_ids], retry=False)
        except Exception as e:
            logger.warning(f"Could not queue group invitation emails, sending them directly: {e}")
            send_group_invitations(member_ids)

    transaction.on_commit(send, robust=True)
