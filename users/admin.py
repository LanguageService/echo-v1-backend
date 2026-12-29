from django.contrib import admin
from .models import (
    User,
    OneTimePassword,
)


class UserAdmin(admin.ModelAdmin):
    search_fields = [
        "first_name",
        "last_name",
        "phone",
        "email",
        "user_type",
        "is_active",
    ]

    list_display = (
        "id",
        "first_name",
        "last_name",
        "phone",
        "email",
        "user_type",
        "is_admin",
        "is_active",
        "is_verified",
        "archived",
        "date_created",
        "last_modified",
    )

    list_filter = (
        "user_type",
        "is_admin",
        "is_active",
        "is_verified",
        "date_created",
        "last_modified",
    )

    actions = ("grant_admin_access", "remove_admin_access")

    @admin.action(description="Grant admin panel access")
    def grant_admin_access(self, request, queryset):
        updated = queryset.update(is_admin=True)
        self.message_user(request, f"{updated} user(s) can now open the admin panel.")

    @admin.action(description="Remove admin panel access")
    def remove_admin_access(self, request, queryset):
        updated = queryset.exclude(pk=request.user.pk).update(is_admin=False)
        self.message_user(request, f"Removed admin panel access from {updated} user(s) (never your own).")


class OneTimePasswordAdmin(admin.ModelAdmin):
    search_fields = [
        "email",
        "used",
        "token_type",
    ]

    list_display = ("email", "used", "token_type", "created")

    list_filter = ("used", "token_type", "created")






admin.site.register(User, UserAdmin)
admin.site.register(OneTimePassword, OneTimePasswordAdmin)
