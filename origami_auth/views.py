from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView as DjangoLoginView
from django.contrib.auth.views import LogoutView as DjangoLogoutView
from django.contrib.auth.views import (
    PasswordChangeDoneView as DjangoPasswordChangeDoneView,
)
from django.contrib.auth.views import PasswordChangeView as DjangoPasswordChangeView
from django.contrib.auth.views import (
    PasswordResetCompleteView as DjangoPasswordResetCompleteView,
)
from django.contrib.auth.views import (
    PasswordResetConfirmView as DjangoPasswordResetConfirmView,
)
from django.contrib.auth.views import (
    PasswordResetDoneView as DjangoPasswordResetDoneView,
)
from django.contrib.auth.views import PasswordResetView as DjangoPasswordResetView
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, ListView, TemplateView, UpdateView

from origami_common.audit import audit_logger
from origami_common.decorators import rate_limit
from origami_common.helpers import _json_error, _parse_json_body, _permission_denied
from origami_common.mixins import ActivePageMixin

from .forms import (
    OwnPasswordChangeForm,
    OwnSetPasswordForm,
    ProfileEditForm,
    RegistrationForm,
)
from .mixins import AdminOrDMRequiredMixin


def password_reset_enabled() -> bool:
    """Whether the email-based password-reset chain is switched on.

    Reset emails only work when the consuming project has real outbound email
    configured (``EMAIL_BACKEND``/SMTP settings), so the whole chain is opt-in:
    set ``ORIGAMI_AUTH_ENABLE_PASSWORD_RESET = True`` alongside the email
    settings. Off by default so projects without SMTP never render a reset
    link that leads nowhere.
    """
    return bool(getattr(settings, "ORIGAMI_AUTH_ENABLE_PASSWORD_RESET", False))


class RegisterView(ActivePageMixin, CreateView):
    """Create an account and sign the new user straight in."""

    form_class = RegistrationForm
    template_name = "origami_auth/register.html"
    active_page = "register"

    def get_success_url(self):
        # A subclass that sets an explicit success_url wins; otherwise, since
        # registering signs you in, go wherever login goes.
        if self.success_url:
            return str(self.success_url)
        return settings.LOGIN_REDIRECT_URL or reverse_lazy("origami_auth:profile")

    def form_valid(self, form):
        response = super().form_valid(form)
        login(self.request, self.object)
        return response


@method_decorator(rate_limit("login", max_requests=10, window_seconds=300), name="post")
class LoginView(ActivePageMixin, DjangoLoginView):
    template_name = "origami_auth/login.html"
    redirect_authenticated_user = True
    active_page = "login"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # The "Forgot your password?" link only renders when the reset chain
        # is actually wired up (see password_reset_enabled).
        context["password_reset_enabled"] = password_reset_enabled()
        return context


class LogoutView(DjangoLogoutView):
    """Logs out and redirects to ``settings.LOGOUT_REDIRECT_URL``.

    Consuming apps that want a specific landing page can subclass and set
    ``next_page``.
    """


class ProfileView(LoginRequiredMixin, TemplateView):
    template_name = "origami_auth/profile.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_id = self.kwargs.get("user_id")
        if user_id and self.request.user.can_manage_users:
            context["profile_user"] = get_object_or_404(get_user_model(), pk=user_id)
            context["active_page"] = None  # Viewing another user's profile
        else:
            context["profile_user"] = self.request.user
            context["active_page"] = "profile"
        context["can_edit_roles"] = self.request.user.is_role_admin
        return context


class ProfileEditView(LoginRequiredMixin, ActivePageMixin, UpdateView):
    """Standard form-based editing of the signed-in user's own profile."""

    form_class = ProfileEditForm
    template_name = "origami_auth/profile_edit.html"
    success_url = reverse_lazy("origami_auth:profile")
    active_page = "profile"

    def get_object(self, queryset=None):
        # Always the signed-in user; editing other users stays admin-only via
        # the existing profile_update_field endpoint.
        return self.request.user


@method_decorator(
    rate_limit("password_change", max_requests=10, window_seconds=300), name="post"
)
class PasswordChangeView(ActivePageMixin, DjangoPasswordChangeView):
    """Logged-in password change (Django's built-in view, app templates)."""

    form_class = OwnPasswordChangeForm
    template_name = "origami_auth/password_change.html"
    success_url = reverse_lazy("origami_auth:password_change_done")
    active_page = "profile"


class PasswordChangeDoneView(ActivePageMixin, DjangoPasswordChangeDoneView):
    template_name = "origami_auth/password_change_done.html"
    active_page = "profile"


@method_decorator(
    rate_limit("password_reset", max_requests=5, window_seconds=300), name="post"
)
class PasswordResetView(DjangoPasswordResetView):
    """Start of the email reset chain — only routed when opted in (see urls.py)."""

    template_name = "origami_auth/password_reset.html"
    email_template_name = "origami_auth/password_reset_email.txt"
    subject_template_name = "origami_auth/password_reset_subject.txt"
    success_url = reverse_lazy("origami_auth:password_reset_done")


class PasswordResetDoneView(DjangoPasswordResetDoneView):
    template_name = "origami_auth/password_reset_done.html"


class PasswordResetConfirmView(DjangoPasswordResetConfirmView):
    form_class = OwnSetPasswordForm
    template_name = "origami_auth/password_reset_confirm.html"
    success_url = reverse_lazy("origami_auth:password_reset_complete")


class PasswordResetCompleteView(DjangoPasswordResetCompleteView):
    template_name = "origami_auth/password_reset_complete.html"


class UsersListView(
    ActivePageMixin, LoginRequiredMixin, AdminOrDMRequiredMixin, ListView
):
    model = get_user_model()
    template_name = "origami_auth/users_list.html"
    context_object_name = "users"
    active_page = "users"
    paginate_by = 50
    ordering = ["username"]


PROFILE_FIELDS = {"real_name", "email", "phone", "discord", "preferred_contact"}
ROLE_FIELDS = {"is_role_admin", "is_dm", "is_player"}


def may_manage_target(actor, target) -> bool:
    """Whether ``actor`` is allowed to edit or delete ``target``.

    The one reading of the rule for :func:`profile_update_field` and
    :func:`delete_user` when they act on another account, exported so a
    consuming app draws its controls by the same rule the endpoints enforce:
    a field it renders editable, or a Delete button it shows, is one these
    endpoints accept. It ranks the target alone. Whether the actor may reach
    the endpoints at all (``can_manage_users``) is checked by the endpoints
    themselves, so a caller drawing controls checks both.

    ``can_manage_users`` is ``is_role_admin or is_dm``, so a plain DM can reach the
    admin endpoints. Without a target-privilege check that let a DM rewrite a
    role-admin's or a superuser's profile (e.g. their email, enabling a reset
    takeover) or delete them outright — a privilege escalation (#260).

    The tiers are ranked, not flattened (#311): a superuser sits above a role
    admin, so a superuser target may be managed only by ANOTHER superuser — never
    by a mere role_admin, which would otherwise take over or delete the site's
    superuser. A role-admin target is managed by a role admin or a superuser; a
    plain (non-privileged) target by any caller that reached these endpoints.

    Args:
        actor: The signed-in user acting.
        target: The account it would edit or delete.

    Returns:
        ``True`` when the target's tier lets the actor manage it.
    """
    actor_is_superuser = getattr(actor, "is_superuser", False)
    if getattr(target, "is_superuser", False):
        return actor_is_superuser
    if target.is_role_admin:
        return actor.is_role_admin or actor_is_superuser
    return True


@login_required
@require_POST
@rate_limit("profile_update", max_requests=30, window_seconds=60)
def profile_update_field(request, user_id=None):
    """Update a single profile field via AJAX."""
    data, err = _parse_json_body(request)
    if err:
        return err
    field = data.get("field")  # type: ignore[union-attr]
    value = data.get("value")  # type: ignore[union-attr]

    user_model = get_user_model()

    # Determine target user - check permission before database lookup
    if user_id:
        if not request.user.can_manage_users:
            return _permission_denied()
        # Use permission denied for non-existent users to prevent enumeration
        try:
            target_user = user_model.objects.get(pk=user_id)
        except user_model.DoesNotExist:
            return _permission_denied()
        # A DM must not edit an account that outranks them (role admin / superuser)
        # — otherwise rewriting a privileged user's email enables account takeover
        # (#260).
        if not may_manage_target(request.user, target_user):
            return _permission_denied()
    else:
        target_user = request.user

    # The field names are strings. Anything else in the body is refused here,
    # before the membership tests below: a list or a dict is unhashable, so
    # ``field in ROLE_FIELDS`` (a set) raised TypeError, a 500 (#1).
    if not isinstance(field, str):
        return _json_error("Invalid field")

    if field in ROLE_FIELDS:
        if not request.user.is_role_admin:
            return _permission_denied()
        new_value = value in (True, "true", "on", 1)
        old_value = getattr(target_user, field)
        setattr(target_user, field, new_value)
        # Audit log role changes
        if user_id and old_value != new_value:
            audit_logger.info(
                "ROLE_CHANGE: user=%s changed field=%s from %s to %s on user=%s (pk=%s)",
                request.user.username,
                field,
                old_value,
                new_value,
                target_user.username,
                target_user.pk,
            )
    elif field in PROFILE_FIELDS:
        old_value = getattr(target_user, field)
        setattr(target_user, field, value)
        # Enforce the field's validators (phone/discord regex, email format).
        # save() alone never runs them; ProfileEditView's form runs them itself.
        try:
            target_user._meta.get_field(field).clean(value, target_user)
        except ValidationError as err:
            return _json_error(err.messages[0])
        # Audit log profile changes by admin
        if user_id and old_value != value:
            audit_logger.info(
                "PROFILE_CHANGE: user=%s changed field=%s on user=%s (pk=%s)",
                request.user.username,
                field,
                target_user.username,
                target_user.pk,
            )
    else:
        return _json_error("Invalid field")

    # Write only the column this request changed. A bare save() writes back
    # every column as it was when the row was read, so two saves to different
    # fields of one account arriving close together (the profile page saves
    # each field as it blurs) let the later one undo the earlier (issue #3).
    # An app whose save() derives other columns from this one widens the list
    # itself.
    target_user.save(update_fields=[field])
    return JsonResponse({"success": True})


@login_required
@require_POST
@rate_limit("delete_user", max_requests=10, window_seconds=60)
def delete_user(request, user_id):
    """Delete a user (admin/DM only)."""
    # Check permission before database lookup to prevent user ID enumeration
    if not request.user.can_manage_users:
        return _permission_denied()

    user = get_object_or_404(get_user_model(), pk=user_id)

    # A DM must not delete an account that outranks them (role admin / superuser);
    # only a role admin or superuser may (#260).
    if not may_manage_target(request.user, user):
        return _permission_denied()

    # Prevent self-deletion
    if user.pk == request.user.pk:
        return _json_error("Cannot delete yourself")

    audit_logger.info(
        "USER_DELETE: user=%s deleted user=%s (pk=%s)",
        request.user.username,
        user.username,
        user.pk,
    )
    user.delete()
    return JsonResponse({"success": True})
