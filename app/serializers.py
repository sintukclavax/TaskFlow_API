from django.contrib.auth.models import User
from rest_framework import serializers

from .models import Notification, Project, Task


class SignupSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'password']

    def create(self, validated_data):
        # create_user() hashes the password (PBKDF2 by default, bcrypt/argon2
        # if configured via PASSWORD_HASHERS) - it is never stored or
        # returned in plaintext.
        return User.objects.create_user(
            username=validated_data['username'],
            email=validated_data.get('email', ''),
            password=validated_data['password'],
        )


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'email']


class ProjectSerializer(serializers.ModelSerializer):
    owner = UserSerializer(read_only=True)

    class Meta:
        model = Project
        fields = ['id', 'name', 'owner', 'created_at']
        read_only_fields = ['owner', 'created_at']


class TaskSerializer(serializers.ModelSerializer):
    class Meta:
        model = Task
        fields = [
            'id', 'project', 'title', 'status', 'assignee', 'due_date',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at']

    def validate_project(self, project):
        request = self.context['request']
        if project.owner_id != request.user.id:
            raise serializers.ValidationError("You do not own this project.")
        return project


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ['id', 'task', 'notification_type', 'message', 'created_at']
        read_only_fields = fields
