from urllib.parse import urlencode

from django.conf import settings
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import render
from django.db import transaction
from django.db.models import Q, Value, OuterRef, Subquery, When, IntegerField, Case
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from rest_framework import status
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer, StaticHTMLRenderer

from django_filters.rest_framework import DjangoFilterBackend
from drf_yasg.utils import no_body, swagger_auto_schema

from api.core.permissions import IsApprovedGroupMember, IsOwner
from api.core.filters import GroupFilter, GroupMemberFilter, UserFilter
from api.core.mixin import DotsModelViewSet
from api.core.utils import DotsValidationError

from api.friends.models import Friend
from api.groups.models import Group, GroupMember

from api.users.serializers import ShortUserSerializer
from api.groups.serializers import GroupCreateSerializer, GroupInvitationAcceptSerializer, GroupJoinRequestSerializer, GroupJoinRespondSerializer, GroupMemberBulkCreateSerializer, GroupMemberCreateSerializer, GroupMemberSerializer, GroupSerializer

from api.groups.utils import annotate_group_queryset, can_archive_group, create_group_member_activities, filter_by_approved_group_member, get_user_group_membership, lock_active_group, remove_group_member


User = get_user_model()


# Where a group invitation link leads when the app is not installed; an installed app opens the link itself.
# It never gives access to the group, because email scanners open links too.
@never_cache
@require_safe
def group_invitation(request, token):
    # The Play Store hands the referrer to the app after installing, which lets it open the group without a second tap.
    play_store_url = f"{settings.PLAY_STORE_URL}&{urlencode({'referrer': urlencode({'invite_token': token})})}"
    user_agent = request.headers.get("User-Agent", "").lower()

    if "android" in user_agent:
        return HttpResponseRedirect(play_store_url)
    if any(device in user_agent for device in ("iphone", "ipad", "ipod")):
        return HttpResponseRedirect(settings.APP_STORE_URL)
    return render(request, "group_invitation_page.html", {"play_store_url": play_store_url, "app_store_url": settings.APP_STORE_URL})


class GroupViewSet(DotsModelViewSet):
    serializer_class = GroupSerializer
    serializer_create_class = GroupCreateSerializer
    queryset = Group.objects.all()
    permission_classes = [IsAuthenticated, IsOwner, IsApprovedGroupMember]
    filter_backends = [DjangoFilterBackend]
    filterset_class = GroupFilter
    permission_classes_by_action = {
        "default": [IsAuthenticated, IsOwner, IsApprovedGroupMember],
        "request_join": [IsAuthenticated],
        "respond_join_request": [AllowAny],
    }

    def get_queryset(self):
        queryset = super().get_queryset().filter(Q(created_by=self.request.user) | Q(members__user=self.request.user, members__status__in=GroupMember.ACTIVE_STATUSES))
        return annotate_group_queryset(queryset).distinct().order_by("-id")

    def get_object(self):
        try:
            return super().get_object()
        except Http404:
            raise Http404("Group not found.")

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Permissions first, then lock; the parent re-reads the group once it is locked.
        lock_active_group(self.get_object().pk)
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_active_group(instance.pk)
        super().perform_destroy(instance)

    @swagger_auto_schema(request_body=no_body)
    @action(detail=True, methods=["POST"], url_path="archive")
    def archive(self, request, pk=None):
        with transaction.atomic():
            lock_active_group(self.get_object().pk)
            group = self.get_object()
            if not can_archive_group(group, request.user):
                raise DotsValidationError({"error": "A group can only be archived once it has at least one expense and every member has settled what they owe."})
            group.is_archived = True
            group.archived_at = timezone.now()
            group.save(update_fields=["is_archived", "archived_at", "updated_at"])
        return Response({"data": self.get_serializer(group).data}, status=status.HTTP_200_OK)

    @swagger_auto_schema(request_body=no_body)
    @action(detail=True, methods=["POST"], url_path="leave", permission_classes=[IsAuthenticated])
    def leave(self, request, pk=None):
        group = self.get_object()
        if group.created_by_id == request.user.id:
            raise DotsValidationError({"error": "The group creator cannot leave the group."})
        remove_group_member(get_user_group_membership(group, request.user), removed_by=request.user)
        return Response({"message": "You have left the group."}, status=status.HTTP_200_OK)
    
    @action(detail=True, methods=["GET"], url_path="non-member-friends", serializer_class=ShortUserSerializer)
    def non_member_friends(self, request, pk=None):
        group = self.get_object()
        friend_qs = Friend.objects.filter(created_by=request.user)
        group_member_ids = group.members.filter(status__in=GroupMember.ACTIVE_STATUSES).values_list('user_id', flat=True)
        non_member_friend_ids = friend_qs.exclude(member_id__in=group_member_ids).values_list('member_id', flat=True)
        latest_friend_subquery = Friend.objects.filter(created_by=request.user, member_id=OuterRef('pk')).order_by('-id').values('id')[:1]
        non_member_friends = User.objects.filter(id__in=non_member_friend_ids).annotate(friend_record_id=Subquery(latest_friend_subquery)).order_by('-friend_record_id')

        filterset = UserFilter(request.GET, queryset=non_member_friends)
        filtered_queryset = filterset.qs.order_by('-friend_record_id')
        page = self.paginate_queryset(filtered_queryset)
        serializer = self.get_serializer(page, many=True, context={"request": request})
        return self.get_paginated_response(serializer.data)

    @action(detail=True, methods=["POST"], url_path="join-request", permission_classes=[IsAuthenticated], serializer_class=GroupMemberSerializer)
    def join_request(self, request, pk=None):
        group = self.get_object()
        serializer = GroupJoinRequestSerializer(data=request.data, context={"request": request, "group": group})
        serializer.is_valid(raise_exception=True)
        member = serializer.save()
        output_serializer = self.get_serializer(member, context=self.get_serializer_context())
        return Response({"message": "Request to join the group has been sent to the group creator.", "data": output_serializer.data}, status=status.HTTP_200_OK)

    @swagger_auto_schema(request_body=GroupInvitationAcceptSerializer)
    @action(detail=False, methods=["POST"], url_path="invitations/accept", permission_classes=[IsAuthenticated])
    def accept_invitation(self, request):
        serializer = GroupInvitationAcceptSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        member = serializer.save()
        group = self.get_queryset().get(pk=member.group_id)
        return Response({"data": self.get_serializer(group).data}, status=status.HTTP_200_OK)

    @action(detail=False, methods=["GET"], url_path="join-request/respond", permission_classes=[AllowAny], renderer_classes=[JSONRenderer, StaticHTMLRenderer])
    def respond_join_request(self, request):
        if request.method == "HEAD":
            return render(
                request,
                "email_templates/group_join_action_result.html",
                {"title": "Group Join Request", "callout": "Group Join Request", "message": "", "status_type": "info"},
                status=status.HTTP_200_OK,
            )

        serializer = GroupJoinRespondSerializer(data=request.query_params, context={"request": request})
        if not serializer.is_valid():
            error_context, error_status = GroupJoinRespondSerializer.get_error_response_data(serializer.errors)
            return render(request, "email_templates/group_join_action_result.html", error_context, status=error_status)

        result_context = serializer.save()
        return render(request, "email_templates/group_join_action_result.html", result_context, status=status.HTTP_200_OK)


class GroupMemberViewSet(DotsModelViewSet):
    serializer_class = GroupMemberSerializer
    serializer_create_class = GroupMemberCreateSerializer
    queryset = GroupMember.objects.filter(status__in=GroupMember.ACTIVE_STATUSES).select_related("user", "group").order_by("-id")
    permission_classes = [IsAuthenticated, IsApprovedGroupMember]
    filter_backends = [DjangoFilterBackend]
    filterset_class = GroupMemberFilter
    # No PUT/PATCH: reassigning a membership would hand its debts and payments to someone else.
    http_method_names = ["get", "post", "delete", "head", "options"]
    
    def get_queryset(self):
        queryset = filter_by_approved_group_member(super().get_queryset(), self.request, self.action)
        return queryset.annotate(is_request_user=Case(When(user=self.request.user, then=Value(0)), default=Value(1), output_field=IntegerField())).order_by("is_request_user", "-id")
    
    def get_object(self):
        if self.request.method == "DELETE":
            return get_object_or_404(GroupMember.objects.filter(status__in=GroupMember.ACTIVE_STATUSES).select_related("user", "group"), pk=self.kwargs["pk"])
        return super().get_object()
    
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        group = instance.group
        
        if group.created_by != request.user:
            raise DotsValidationError({"error": "Only group creator can remove members."})
        
        if instance.user == group.created_by:
            raise DotsValidationError({"error": "Cannot remove group creator from the group."})
        
        remove_group_member(instance, removed_by=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)
    
    @action(detail=False, methods=["POST"], url_path="bulk-create", serializer_class=GroupMemberSerializer)
    def bulk_create(self, request):
        serializer = GroupMemberBulkCreateSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            members = serializer.save()
            create_group_member_activities(members, request.user)
        output_serializer = self.serializer_class(members, many=True)
        return Response({"data": output_serializer.data}, status=status.HTTP_201_CREATED)
