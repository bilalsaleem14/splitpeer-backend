from urllib.parse import urlencode

from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.db import transaction
from django.db.models import Count, DecimalField, Exists, IntegerField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.conf import settings

from api.activities.models import Activity
from api.core.utils import DotsValidationError
from api.expenses.models import Expense, ExpenseSplit
from api.groups.models import Group, GroupMember

from api.activities.services import notification_service


# Lock a group that isn't archived until the current transaction ends; returns False if it is archived (or gone).
# A conditional UPDATE is used instead of select_for_update() because SQLite silently ignores the latter.
def try_lock_active_group(group_id):
    return bool(Group.objects.filter(pk=group_id, is_archived=False).update(is_archived=False))


# Must be called inside transaction.atomic() before any write to a group or its members and expenses.
def lock_active_group(group_id):
    if not try_lock_active_group(group_id):
        raise DotsValidationError({"error": "This group is archived and is read-only."})


# Clear the links from a member's activities to a group they can no longer open.
def detach_member_activities(member):
    group_ct = ContentType.objects.get_for_model(Group)
    expense_ct = ContentType.objects.get_for_model(Expense)
    expense_ids = member.group.group_expenses.values_list("id", flat=True)

    Activity.objects.filter(target_content_type=group_ct, target_object_id=member.group_id, receiver_id=member.user_id).update(target_content_type=None, target_object_id=None)
    Activity.objects.filter(target_content_type=expense_ct, target_object_id__in=expense_ids, receiver_id=member.user_id).update(target_content_type=None, target_object_id=None)


# Take a member out of a group, keeping their row so expenses and payments stay intact. Refused while they owe money.
@transaction.atomic
def remove_group_member(member, removed_by):
    lock_active_group(member.group_id)
    member.refresh_from_db(fields=["status"])
    if member.status == GroupMember.Status.LEFT:
        raise DotsValidationError({"error": "This member has already left the group."})

    outstanding = ExpenseSplit.objects.outstanding().filter(participant=member).select_related("expense")
    owed = sum(split.remaining_amount for split in outstanding)
    if owed:
        amount = f"{owed} {member.group.currency.code}"
        if removed_by == member.user:
            raise DotsValidationError({"error": f"You cannot leave this group until you have settled the {amount} you owe."})
        raise DotsValidationError({"error": f"{member.user.fullname} cannot be removed until they have settled the {amount} they owe."})

    member.status = GroupMember.Status.LEFT
    member.save(update_fields=["status", "updated_at"])
    detach_member_activities(member)


# Bring back members who previously left. They start over as if newly added. Returns the reactivated members.
def reactivate_left_members(group, user_ids):
    members = list(GroupMember.objects.filter(group=group, user_id__in=user_ids, status=GroupMember.Status.LEFT).select_related("user"))
    for member in members:
        member.group = group
        member.status = GroupMember.Status.NOT_REQUESTED
        member.last_requested_at = None
        member.responded_at = None
        member.save(update_fields=["status", "last_requested_at", "responded_at", "updated_at"])
    return members


# Only the creator can archive, once the group has an expense and nobody owes anything.
def can_archive_group(group, user):
    if not user or group.created_by_id != user.id or group.is_archived:
        return False
    has_expenses = getattr(group, "has_expenses_annotated", None)
    if has_expenses is None:
        has_expenses = group.group_expenses.exists()
    has_outstanding = getattr(group, "has_outstanding_annotated", None)
    if has_outstanding is None:
        has_outstanding = ExpenseSplit.objects.outstanding().filter(expense__group=group).exists()
    return has_expenses and not has_outstanding


# Return the GroupMember record for a user in a group, leveraging prefetched members when available.
def get_user_group_membership(group, user):
    if not group or not user or not getattr(user, "is_authenticated", False):
        return None
    for member in group.members.all():
        if member.user_id == user.id:
            return member
    return None


# Return True if the user is the group creator or an approved member of the group.
def is_approved_group_member(group, user):
    if not group or not user or not getattr(user, "is_authenticated", False):
        return False
    if group.created_by_id == user.id:
        return True
    member = get_user_group_membership(group, user)
    return bool(member and member.status == GroupMember.Status.APPROVED)


# Filter a queryset with a group relation for the requesting user, restricting unfiltered list queries to approved groups.
def filter_by_approved_group_member(queryset, request, action=None, group_lookup="group"):
    filters = {f"{group_lookup}__members__user": request.user, f"{group_lookup}__members__status__in": GroupMember.ACTIVE_STATUSES}
    if action in ("list", "list_dropdown") and not request.query_params.get("group"):
        filters[f"{group_lookup}__members__status"] = GroupMember.Status.APPROVED
    return queryset.filter(**filters).distinct()


def generate_group_join_token(member, action):
    payload = {
        "member_id": member.id,
        "group_id": member.group_id,
        "action": action,
    }
    return signing.dumps(payload, salt=settings.SECRET_KEY)


def verify_group_join_token(token, max_age=None):
    return signing.loads(token, salt=settings.SECRET_KEY, max_age=max_age)


def build_group_join_action_urls(request, member):
    respond_path = reverse("groups-respond-join-request")
    approve_token = generate_group_join_token(member, "approve")
    reject_token = generate_group_join_token(member, "reject")

    approve_url = request.build_absolute_uri(f"{respond_path}?{urlencode({'token': approve_token})}")
    reject_url = request.build_absolute_uri(f"{respond_path}?{urlencode({'token': reject_token})}")
    return approve_url, reject_url


def create_group_member_activities(members, sender_user):
    activity_objects = []

    for member in members:
        group = member.group
        receiver_user = member.user

        activity_objects.append(Activity(
            sender=sender_user,
            receiver=receiver_user,
            type=Activity.Types.GROUP_MEMBER_ADD,
            title="Added in a New Group",
            content=f"You have been added to the new group '{group.name}' "
                    f"created by '{sender_user.fullname}': "
                    f"check your split now!",
            target=member.group
        ))

    notification_service.bulk_create(activity_objects, create_activity=True)


def annotate_group_queryset(queryset):
    expenses_sum_subquery = Expense.objects.filter(group=OuterRef("pk")).values("group").annotate(total=Sum("amount")).values("total")
    members_count_subquery = GroupMember.objects.filter(group=OuterRef("pk"), status__in=GroupMember.ACTIVE_STATUSES).exclude(user=OuterRef("created_by")).values("group").annotate(count=Count("pk")).values("count")
    return (
        queryset.select_related("created_by", "currency")
        .prefetch_related("members__user")
        .annotate(
            members_count_annotated=Coalesce(Subquery(members_count_subquery, output_field=IntegerField()), 0),
            total_expenses_annotated=Coalesce(Subquery(expenses_sum_subquery, output_field=DecimalField()), Value(0, output_field=DecimalField())),
            has_expenses_annotated=Exists(Expense.objects.filter(group=OuterRef("pk"))),
            has_outstanding_annotated=Exists(ExpenseSplit.objects.outstanding().filter(expense__group=OuterRef("pk"))),
        )
    )


def get_common_groups_queryset(user, friend_user):
    user_member_exists = GroupMember.objects.filter(group=OuterRef("pk"), user=user, status__in=GroupMember.ACTIVE_STATUSES)
    friend_member_exists = GroupMember.objects.filter(group=OuterRef("pk"), user=friend_user, status__in=GroupMember.ACTIVE_STATUSES)
    queryset = Group.objects.annotate(is_user=Exists(user_member_exists), is_friend=Exists(friend_member_exists)).filter(is_user=True, is_friend=True)
    return annotate_group_queryset(queryset).order_by("-id")
