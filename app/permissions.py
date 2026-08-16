from rest_framework import permissions


class IsProjectOwner(permissions.BasePermission):
    """Only the project's owner may view or edit it."""

    def has_object_permission(self, request, view, obj):
        return obj.owner_id == request.user.id


class IsTaskProjectOwnerOrAssignee(permissions.BasePermission):
    """
    Tasks may be viewed by the owning project's owner or the task's assignee.
    Only the owning project's owner may create/update/delete a task.
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return obj.project.owner_id == request.user.id or obj.assignee_id == request.user.id
        return obj.project.owner_id == request.user.id
