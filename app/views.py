from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connections
from django.db.utils import OperationalError
from django.conf import settings
from django.db.models import Count, Q
from django.http import HttpResponse
from rest_framework import generics, permissions, status, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from .filters import TaskFilter
from .models import Notification, Project, Task
from .permissions import IsProjectOwner, IsTaskProjectOwnerOrAssignee
from .serializers import (
    NotificationSerializer,
    ProjectSerializer,
    SignupSerializer,
    TaskSerializer,
)
from .tasks import notify_reassignment


class SignupView(generics.CreateAPIView):
    """User signup. Password is hashed by the serializer; never echoed back."""
    queryset = User.objects.all()
    serializer_class = SignupSerializer
    permission_classes = [permissions.AllowAny]


class ProjectViewSet(viewsets.ModelViewSet):
    serializer_class = ProjectSerializer
    permission_classes = [permissions.IsAuthenticated, IsProjectOwner]

    def get_queryset(self):
        # A user can only ever see/edit their own projects - authorization,
        # not just authentication.
        return Project.objects.filter(owner=self.request.user).order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)


class TaskViewSet(viewsets.ModelViewSet):
    serializer_class = TaskSerializer
    permission_classes = [permissions.IsAuthenticated, IsTaskProjectOwnerOrAssignee]
    filterset_class = TaskFilter

    def get_queryset(self):
        user = self.request.user
        return (
            Task.objects.filter(Q(project__owner=user) | Q(assignee=user))
            .select_related('project', 'assignee')
            .distinct()
            .order_by('-created_at')
        )

    # --- Redis-backed cache for GET /tasks -------------------------------

    def _cache_key(self, request):
        return f"tasks_list:{request.user.id}:{request.get_full_path()}"

    def _invalidate_cache_for(self, user_ids):
        for user_id in user_ids:
            if not user_id:
                continue
            try:
                cache.delete_pattern(f"tasks_list:{user_id}:*")
            except AttributeError:
                # Fallback for cache backends without delete_pattern support.
                cache.clear()

    def list(self, request, *args, **kwargs):
        cache_key = self._cache_key(request)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        response = super().list(request, *args, **kwargs)
        cache.set(cache_key, response.data, settings.TASK_LIST_CACHE_TTL)
        return response

    def perform_create(self, serializer):
        task = serializer.save()
        self._invalidate_cache_for({task.project.owner_id, task.assignee_id})

    def perform_update(self, serializer):
        old_assignee_id = serializer.instance.assignee_id
        task = serializer.save()

        if task.assignee_id and task.assignee_id != old_assignee_id:
            notify_reassignment.delay(task.id, old_assignee_id, task.assignee_id)

        self._invalidate_cache_for({task.project.owner_id, old_assignee_id, task.assignee_id})

    def perform_destroy(self, instance):
        affected = {instance.project.owner_id, instance.assignee_id}
        instance.delete()
        self._invalidate_cache_for(affected)


class NotificationViewSet(viewsets.ReadOnlyModelViewSet):
    """A user can only see their own notifications."""
    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (
            Notification.objects.filter(user=self.request.user)
            .select_related('task')
            .order_by('-created_at')
        )


class HealthCheckView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        checks = {'database': 'ok', 'cache': 'ok'}
        healthy = True

        try:
            connections['default'].cursor()
        except OperationalError:
            checks['database'] = 'error'
            healthy = False

        try:
            cache.set('health_check_probe', '1', 5)
            if cache.get('health_check_probe') != '1':
                raise ValueError('cache read/write mismatch')
        except Exception:
            checks['cache'] = 'error'
            healthy = False

        return Response(
            {'status': 'healthy' if healthy else 'unhealthy', 'checks': checks},
            status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class MetricsView(APIView):
    """Plain-text, Prometheus-exposition-format metrics."""
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        task_counts = {choice: 0 for choice, _ in Task.STATUS_CHOICES}
        for row in Task.objects.values('status').annotate(count=Count('id')):
            task_counts[row['status']] = row['count']

        lines = [
            '# HELP app_users_total Total registered users',
            '# TYPE app_users_total gauge',
            f'app_users_total {User.objects.count()}',
            '# HELP app_projects_total Total projects',
            '# TYPE app_projects_total gauge',
            f'app_projects_total {Project.objects.count()}',
            '# HELP app_tasks_total Total tasks',
            '# TYPE app_tasks_total gauge',
            f'app_tasks_total {Task.objects.count()}',
            '# HELP app_tasks_by_status Tasks by status',
            '# TYPE app_tasks_by_status gauge',
        ]
        for status_key, count in task_counts.items():
            lines.append(f'app_tasks_by_status{{status="{status_key}"}} {count}')

        lines += [
            '# HELP app_notifications_total Total notifications created',
            '# TYPE app_notifications_total gauge',
            f'app_notifications_total {Notification.objects.count()}',
        ]

        return HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; version=0.0.4')
