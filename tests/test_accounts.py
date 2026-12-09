"""The rich Tarmar auth surface: roles, profile editing, user admin."""
import json

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse

from origami_auth.views import may_manage_target

User = get_user_model()


def _post_json(client, url, data):
    return client.post(url, json.dumps(data), content_type="application/json")


@pytest.mark.django_db
def test_new_user_defaults_to_player_role():
    user = User.objects.create_user(username="newbie", password="GalleonMist7q")
    assert user.is_player is True
    assert user.is_dm is False
    assert user.is_role_admin is False
    assert user.can_manage_users is False


@pytest.mark.django_db
def test_register_captures_profile_fields_and_signs_in():
    resp = client_register()
    assert resp.status_code == 302
    user = User.objects.get(username="alice")
    assert user.real_name == "Alice Liddell"
    assert user.discord == "alice.liddell"


def client_register():
    from django.test import Client

    return Client().post(
        reverse("origami_auth:register"),
        {
            "username": "alice",
            "password1": "swordfish-99",
            "password2": "swordfish-99",
            "real_name": "Alice Liddell",
            "email": "a@example.com",
            "discord": "alice.liddell",
            "preferred_contact": "discord",
        },
    )


@pytest.mark.django_db
def test_user_can_edit_own_profile_field(client):
    User.objects.create_user(username="bob", password="GalleonMist7q")
    client.login(username="bob", password="GalleonMist7q")
    resp = _post_json(
        client, reverse("origami_auth:profile_update_field"),
        {"field": "real_name", "value": "Bob Bobson"},
    )
    assert resp.status_code == 200
    assert User.objects.get(username="bob").real_name == "Bob Bobson"


@pytest.mark.django_db
def test_invalid_phone_is_rejected(client):
    User.objects.create_user(username="bob", password="GalleonMist7q")
    client.login(username="bob", password="GalleonMist7q")
    resp = _post_json(
        client, reverse("origami_auth:profile_update_field"),
        {"field": "phone", "value": "nope"},
    )
    assert resp.status_code == 400
    assert "phone" in json.loads(resp.content)["error"].lower()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field", [["is_dm"], {"is_dm": True}], ids=["a-list", "a-dict"]
)
def test_a_field_that_is_not_a_string_is_an_invalid_field(client, field):
    # #1: an unhashable field raised TypeError in the role-set test, a 500.
    User.objects.create_user(username="bob", password="GalleonMist7q")
    client.login(username="bob", password="GalleonMist7q")
    resp = _post_json(
        client, reverse("origami_auth:profile_update_field"),
        {"field": field, "value": True},
    )
    assert resp.status_code == 400
    assert json.loads(resp.content) == {"error": "Invalid field"}
    assert User.objects.get(username="bob").is_dm is False


@pytest.mark.django_db
def test_non_admin_cannot_change_roles_on_others(client):
    User.objects.create_user(username="bob", password="GalleonMist7q")
    victim = User.objects.create_user(username="vic", password="GalleonMist7q")
    client.login(username="bob", password="GalleonMist7q")
    url = reverse("origami_auth:user_profile_update_field", args=[victim.pk])
    resp = _post_json(client, url, {"field": "is_role_admin", "value": True})
    assert resp.status_code == 403
    victim.refresh_from_db()
    assert victim.is_role_admin is False


@pytest.mark.django_db
def test_admin_can_grant_roles(client):
    admin = User.objects.create_user(
        username="admin", password="GalleonMist7q", is_role_admin=True
    )
    victim = User.objects.create_user(username="vic", password="GalleonMist7q")
    client.login(username="admin", password="GalleonMist7q")
    url = reverse("origami_auth:user_profile_update_field", args=[victim.pk])
    resp = _post_json(client, url, {"field": "is_dm", "value": True})
    assert resp.status_code == 200
    victim.refresh_from_db()
    assert victim.is_dm is True
    assert admin  # silence unused


@pytest.mark.django_db
def test_users_list_requires_admin_or_dm(client):
    User.objects.create_user(username="bob", password="GalleonMist7q")
    client.login(username="bob", password="GalleonMist7q")
    assert client.get(reverse("origami_auth:users_list")).status_code == 403

    User.objects.create_user(
        username="dm", password="GalleonMist7q", is_dm=True
    )
    client.login(username="dm", password="GalleonMist7q")
    assert client.get(reverse("origami_auth:users_list")).status_code == 200


@pytest.mark.django_db
def test_delete_user_blocks_self_and_allows_admin(client):
    admin = User.objects.create_user(
        username="admin", password="GalleonMist7q", is_role_admin=True
    )
    victim = User.objects.create_user(username="vic", password="GalleonMist7q")
    client.login(username="admin", password="GalleonMist7q")

    self_url = reverse("origami_auth:delete_user", args=[admin.pk])
    assert _post_json(client, self_url, {}).status_code == 400  # cannot delete self

    victim_url = reverse("origami_auth:delete_user", args=[victim.pk])
    assert _post_json(client, victim_url, {}).status_code == 200
    assert not User.objects.filter(pk=victim.pk).exists()


@pytest.mark.django_db
def test_dm_cannot_edit_a_privileged_account(client):
    # #260: can_manage_users is (is_role_admin or is_dm), so a DM reaches the admin
    # write endpoint. It must NOT let a DM rewrite a role-admin's (or superuser's)
    # profile — rewriting the email would enable an account-takeover via reset.
    dm = User.objects.create_user(
        username="dm", password="GalleonMist7q", is_dm=True
    )
    role_admin = User.objects.create_user(
        username="boss", password="GalleonMist7q",
        is_role_admin=True, email="boss@origin.test",
    )
    superuser = User.objects.create_superuser(
        username="root", password="GalleonMist7q", email="root@origin.test"
    )
    client.login(username="dm", password="GalleonMist7q")

    for target in (role_admin, superuser):
        url = reverse("origami_auth:user_profile_update_field", args=[target.pk])
        resp = _post_json(client, url, {"field": "email", "value": "pwned@evil.test"})
        assert resp.status_code == 403
        target.refresh_from_db()
        assert target.email != "pwned@evil.test"        # the rewrite was refused

    assert dm  # silence unused


@pytest.mark.django_db
def test_dm_cannot_delete_a_privileged_account(client):
    # #260: the same DM must not delete a role-admin or a superuser.
    User.objects.create_user(username="dm", password="GalleonMist7q", is_dm=True)
    role_admin = User.objects.create_user(
        username="boss", password="GalleonMist7q", is_role_admin=True
    )
    superuser = User.objects.create_superuser(
        username="root", password="GalleonMist7q", email="root@origin.test"
    )
    client.login(username="dm", password="GalleonMist7q")

    for target in (role_admin, superuser):
        url = reverse("origami_auth:delete_user", args=[target.pk])
        assert _post_json(client, url, {}).status_code == 403
        assert User.objects.filter(pk=target.pk).exists()   # still there


@pytest.mark.django_db
def test_role_admin_cannot_edit_or_delete_a_superuser(client):
    # #311: a non-superuser role_admin outranks DMs and plain players, but NOT the
    # site superuser. Flattening role_admin and superuser into one tier let a mere
    # role_admin rewrite a superuser's email (reset takeover) or delete it. The
    # superuser tier is manageable only by another superuser.
    role_admin = User.objects.create_user(
        username="boss", password="GalleonMist7q", is_role_admin=True
    )
    superuser = User.objects.create_superuser(
        username="root", password="GalleonMist7q", email="root@origin.test"
    )
    client.login(username="boss", password="GalleonMist7q")

    edit_url = reverse("origami_auth:user_profile_update_field", args=[superuser.pk])
    resp = _post_json(client, edit_url, {"field": "email", "value": "pwned@evil.test"})
    assert resp.status_code == 403
    superuser.refresh_from_db()
    assert superuser.email != "pwned@evil.test"

    delete_url = reverse("origami_auth:delete_user", args=[superuser.pk])
    assert _post_json(client, delete_url, {}).status_code == 403
    assert User.objects.filter(pk=superuser.pk).exists()
    assert role_admin  # silence unused


@pytest.mark.django_db
def test_superuser_can_manage_another_superuser(client):
    # The tier is not a lockout: a superuser still manages its peers, so the site
    # is never left unable to administer a superuser account (#311). The acting
    # superuser is also a role_admin, since can_manage_users (role_admin or DM) is
    # the gate that even reaches these endpoints.
    actor = User.objects.create_superuser(
        username="root", password="GalleonMist7q", email="root@origin.test"
    )
    actor.is_role_admin = True
    actor.save(update_fields=["is_role_admin"])
    peer = User.objects.create_superuser(
        username="root2", password="GalleonMist7q", email="root2@origin.test"
    )
    client.login(username="root", password="GalleonMist7q")

    edit_url = reverse("origami_auth:user_profile_update_field", args=[peer.pk])
    assert _post_json(
        client, edit_url, {"field": "real_name", "value": "Peer"}).status_code == 200
    peer.refresh_from_db()
    assert peer.real_name == "Peer"


@pytest.mark.django_db
def test_dm_can_still_manage_a_plain_player(client):
    # The fix is scoped: a DM keeps its normal power over ordinary (non-privileged)
    # accounts — it may edit and delete a plain player.
    User.objects.create_user(username="dm", password="GalleonMist7q", is_dm=True)
    player = User.objects.create_user(username="pleb", password="GalleonMist7q")
    client.login(username="dm", password="GalleonMist7q")

    edit_url = reverse("origami_auth:user_profile_update_field", args=[player.pk])
    assert _post_json(
        client, edit_url, {"field": "real_name", "value": "Nobody"}).status_code == 200
    player.refresh_from_db()
    assert player.real_name == "Nobody"

    delete_url = reverse("origami_auth:delete_user", args=[player.pk])
    assert _post_json(client, delete_url, {}).status_code == 200
    assert not User.objects.filter(pk=player.pk).exists()


@pytest.mark.django_db
def test_role_admin_can_still_manage_a_privileged_account(client):
    # A role admin (the app's top admin) keeps power over other privileged accounts.
    User.objects.create_user(
        username="boss", password="GalleonMist7q", is_role_admin=True
    )
    other_admin = User.objects.create_user(
        username="boss2", password="GalleonMist7q",
        is_role_admin=True, email="boss2@origin.test",
    )
    client.login(username="boss", password="GalleonMist7q")

    url = reverse("origami_auth:user_profile_update_field", args=[other_admin.pk])
    resp = _post_json(client, url, {"field": "email", "value": "new@origin.test"})
    assert resp.status_code == 200
    other_admin.refresh_from_db()
    assert other_admin.email == "new@origin.test"


@pytest.mark.django_db
def test_two_close_saves_to_one_account_both_stick(client):
    """A field save writes only its own column, so it cannot undo another's.

    Request A reads the account, request B saves Discord, then A saves the
    real name. Before the fix for issue #3, A's save wrote every column it
    had read, putting the old Discord name back while both requests
    answered 200.
    """
    from django.test import RequestFactory

    from origami_auth.views import profile_update_field

    User.objects.create_user(username="carol", password="GalleonMist7q")
    stale_copy = User.objects.get(username="carol")
    request_a = RequestFactory().post(
        reverse("origami_auth:profile_update_field"),
        json.dumps({"field": "real_name", "value": "Carol Cartwright"}),
        content_type="application/json",
    )
    request_a.user = stale_copy

    client.login(username="carol", password="GalleonMist7q")
    response_b = _post_json(
        client, reverse("origami_auth:profile_update_field"),
        {"field": "discord", "value": "carol.cartwright"},
    )
    response_a = profile_update_field(request_a)

    assert response_b.status_code == 200
    assert response_a.status_code == 200
    saved = User.objects.get(username="carol")
    assert saved.discord == "carol.cartwright"
    assert saved.real_name == "Carol Cartwright"


@pytest.mark.django_db
def test_a_role_save_leaves_other_columns_alone(monkeypatch):
    """A role grant writes only its own column, so it cannot undo another save.

    The admin's request reads the target account, another save then changes
    the target's real name, and the role grant lands after it (issue #3).
    """
    from django.test import RequestFactory

    from origami_auth import views
    from origami_auth.views import profile_update_field

    admin = User.objects.create_user(
        username="admin", password="GalleonMist7q", is_role_admin=True
    )
    target = User.objects.create_user(username="dave", password="GalleonMist7q")
    stale_target = User.objects.get(pk=target.pk)
    User.objects.filter(pk=target.pk).update(real_name="Dave Davies")

    class StaleManager:
        """Hands the view the copy read before the other save landed."""

        def get(self, **lookup):
            assert lookup == {"pk": target.pk}
            return stale_target

    class StaleUserModel:
        objects = StaleManager()
        DoesNotExist = User.DoesNotExist

    monkeypatch.setattr(views, "get_user_model", lambda: StaleUserModel)
    request = RequestFactory().post(
        reverse("origami_auth:user_profile_update_field", args=[target.pk]),
        json.dumps({"field": "is_dm", "value": True}),
        content_type="application/json",
    )
    request.user = admin
    response = profile_update_field(request, user_id=target.pk)

    assert response.status_code == 200
    saved = User.objects.get(pk=target.pk)
    assert saved.is_dm is True
    assert saved.real_name == "Dave Davies"


@pytest.mark.django_db
def test_a_profile_form_save_cannot_undo_a_role_change():
    """The profile edit form writes only its own columns (issue #3).

    The user's profile POST reads the account, an admin then revokes the
    user's DM role, and the form saves. A full-row save put the role back.
    """
    from origami_auth.forms import ProfileEditForm

    user = User.objects.create_user(
        username="erin", password="GalleonMist7q", is_dm=True
    )
    stale_copy = User.objects.get(pk=user.pk)
    User.objects.filter(pk=user.pk).update(is_dm=False)

    form = ProfileEditForm(
        data={
            "real_name": "Erin Eastwood",
            "email": "erin@example.com",
            "phone": "",
            "discord": "",
            "preferred_contact": "email",
        },
        instance=stale_copy,
    )
    assert form.is_valid(), form.errors
    form.save()

    saved = User.objects.get(pk=user.pk)
    assert saved.real_name == "Erin Eastwood"
    assert saved.is_dm is False


@pytest.mark.django_db
@pytest.mark.parametrize("form_name", ["OwnPasswordChangeForm", "OwnSetPasswordForm"])
def test_a_password_save_cannot_undo_a_role_change(form_name):
    """The password forms write only the password column (issue #3)."""
    from origami_auth import forms

    user = User.objects.create_user(
        username="fran", password="GalleonMist7q", is_dm=True
    )
    stale_copy = User.objects.get(pk=user.pk)
    User.objects.filter(pk=user.pk).update(is_dm=False)

    data = {"new_password1": "HarborLantern4x", "new_password2": "HarborLantern4x"}
    if form_name == "OwnPasswordChangeForm":
        data["old_password"] = "GalleonMist7q"
    form = getattr(forms, form_name)(stale_copy, data)
    assert form.is_valid(), form.errors
    form.save()

    saved = User.objects.get(pk=user.pk)
    assert saved.check_password("HarborLantern4x")
    assert saved.is_dm is False


def test_the_password_views_use_the_column_saving_forms():
    """Both password views are wired to the forms that save one column."""
    from origami_auth import forms, views

    assert views.PasswordChangeView.form_class is forms.OwnPasswordChangeForm
    assert views.PasswordResetConfirmView.form_class is forms.OwnSetPasswordForm


# may_manage_target is exported so a consuming app draws its controls by the
# rule the endpoints enforce. Each actor below reaches the endpoints
# (can_manage_users); each target is one of the tiers the rule ranks.
MANAGING_ACTORS = {
    "dm": {"is_dm": True},
    "role admin": {"is_role_admin": True},
    "superuser": {"is_role_admin": True, "is_superuser": True},
}
TARGET_TIERS = {
    "player": {},
    "dm": {"is_dm": True},
    "role admin": {"is_role_admin": True},
    "superuser": {"is_superuser": True},
}


def _account(username, roles):
    return User.objects.create_user(
        username=username, password="GalleonMist7q", **roles
    )


@pytest.mark.django_db
@pytest.mark.parametrize("target_tier", sorted(TARGET_TIERS))
@pytest.mark.parametrize("actor_tier", sorted(MANAGING_ACTORS))
def test_may_manage_target_answers_as_the_endpoints_do(client, actor_tier, target_tier):
    # The endpoints' rate limits count in the shared test cache; twelve cases
    # of one delete each would otherwise run into delete_user's ten a minute.
    cache.clear()
    actor = _account("actor", MANAGING_ACTORS[actor_tier])
    edited = _account("edited", TARGET_TIERS[target_tier])
    deleted = _account("deleted", TARGET_TIERS[target_tier])
    client.login(username="actor", password="GalleonMist7q")
    allowed = may_manage_target(actor, edited)
    assert may_manage_target(actor, deleted) is allowed

    edit_url = reverse("origami_auth:user_profile_update_field", args=[edited.pk])
    edit = _post_json(client, edit_url, {"field": "real_name", "value": "Renamed"})
    assert edit.status_code == (200 if allowed else 403)
    edited.refresh_from_db()
    assert (edited.real_name == "Renamed") is allowed

    delete_url = reverse("origami_auth:delete_user", args=[deleted.pk])
    assert _post_json(client, delete_url, {}).status_code == (200 if allowed else 403)
    assert User.objects.filter(pk=deleted.pk).exists() is not allowed


def test_may_manage_target_ranks_the_tiers():
    # Read without a database: the rule looks at the two accounts' flags alone.
    def account(**roles):
        return User(
            is_role_admin=roles.get("is_role_admin", False),
            is_dm=roles.get("is_dm", False),
            is_superuser=roles.get("is_superuser", False),
        )

    dm, role_admin = account(is_dm=True), account(is_role_admin=True)
    superuser = account(is_role_admin=True, is_superuser=True)
    player = account()
    assert may_manage_target(dm, player)
    assert not may_manage_target(dm, role_admin)
    assert not may_manage_target(dm, superuser)
    assert may_manage_target(role_admin, role_admin)
    assert not may_manage_target(role_admin, superuser)
    assert may_manage_target(superuser, superuser)
