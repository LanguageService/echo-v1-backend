from rest_framework.permissions import BasePermission

# Who can open the admin panel, and who can change other users' roles.
PANEL_ROLES = {"admin", "super_admin", "operator"}
ROLE_MANAGERS = {"admin", "super_admin"}
# Roles only a super admin may grant or take away.
SENIOR_ROLES = {"super_admin", "operator"}
ASSIGNABLE_ROLES = {"customer", "admin", "operator", "super_admin"}


def role_of(user) -> str:
    return (getattr(user, "user_type", None) or "").lower()


def is_panel_user(user) -> bool:
    """`is_admin` grants access; staff roles have it too (kept for existing accounts)."""
    return bool(user and user.is_authenticated
                and (getattr(user, "is_admin", False) or role_of(user) in PANEL_ROLES))


def can_manage(user) -> bool:
    """May change other users' access, roles and API keys (operators without is_admin: read-only)."""
    return bool(user and user.is_authenticated
                and (getattr(user, "is_admin", False) or role_of(user) in ROLE_MANAGERS))


class IsPanelUser(BasePermission):
    message = "Admin access required."

    def has_permission(self, request, view):
        return is_panel_user(request.user)
