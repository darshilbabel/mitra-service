from django.db import IntegrityError, transaction

from chatbot.models import Profile


def find_mitra_profile(company, device_id, user_details):
    """
    Finds the Mitra profile for this request. Never creates.

    device_id is the browser key (mitra_unique_device_id). It is stored in Profile.email.

    Logged in:
      1. Profile with this Elevate userid (any company).
      2. Profile with email == device_id in this company. Unbound: claim it.
         Bound to this user: return it. Bound to another user: 409.
    Guest:
      3. Profile with email == device_id, bound or not. Returned read-only.

    Returns (profile, error). error is (status, message) or None.
    """
    if user_details is not None:
        profile = Profile.objects.filter(userid=user_details.userId).first()
        if profile is not None:
            return profile, None

    if device_id:
        profile = Profile.objects.filter(email=device_id, company=company).first()
        if profile is not None:
            if user_details is None:
                return profile, None
            if profile.userid and profile.userid != user_details.userId:
                return None, (409, "This browser is linked to another user")
            if not profile.userid:
                profile.userid = user_details.userId
                profile.save(update_fields=["userid"])
            return profile, None

    return None, None


def create_mitra_profile(company, device_id, user_details, defaults):
    """
    Creates a profile after find_mitra_profile found nothing.
    The browser key is stored in email. If another request created the row first
    (unique constraint), returns that row.
    Returns (profile, error).
    """
    if not device_id:
        return None, (400, "device_id is required to create a profile")

    userid = user_details.userId if user_details is not None else None
    try:
        with transaction.atomic():
            profile = Profile.objects.create(
                userid=userid,
                email=device_id,
                company=company,
                **defaults,
            )
        return profile, None
    except IntegrityError:
        profile, error = find_mitra_profile(company, device_id, user_details)
        if profile is not None:
            return profile, None
        return None, error or (409, "Profile could not be created")


def resolve_request_profile(company, device_id, user_details):
    """
    Used by the session flows. Finds first.
    A logged-in user with no match gets a profile created from user/read data.
    A guest with no match gets none here; /api/profile/ creates guest profiles.
    Returns (profile, error).
    """
    if company is None:
        return None, None

    profile, error = find_mitra_profile(company, device_id, user_details)
    if error or profile is not None:
        return profile, error

    if user_details is not None and user_details.userProfile:
        data = user_details.userProfile
        return create_mitra_profile(
            company,
            device_id,
            user_details,
            defaults={
                "first_name": data.get("name") or "",
                "preferred_route": (data.get("preferred_language") or {}).get("value"),
            },
        )

    return None, None


def session_owned_by_other_user(session, user_details):
    """True when the session is bound to a different Elevate user than the request's token."""
    return bool(user_details is not None and session.user_id and session.user_id != user_details.userId)


def bind_profile_to_session(session, profile):
    """Sets the session's profile once. A session that already has a profile keeps it."""
    if profile is not None and session.profile_id is None:
        session.profile = profile
        session.save(update_fields=["profile"])


def attach_user_to_session(session, user_details):
    """
    Saves the Elevate user ID and the user's profile (the 'result' object
    from user/read) on a session.

    - Guests (user_details is None): no-op.
    - Session bound to another user: no-op. The session is never rebound.
    - Session bound to this user with a stored profile: no-op. The first snapshot is kept.
    - Session bound to this user with no stored profile (earlier fetch failed):
      retries the fetch and saves it once it succeeds.
    - New session: saves user_id and the profile. user_id is saved even if the
      fetch fails, so the retry above can match it later.
    """
    if user_details is None:
        return

    if session.user_id and session.user_id != user_details.userId:
        return

    if session.user_id == user_details.userId and session.user_profile is not None:
        return

    profile = user_details.userProfile
    if profile is None:
        if not session.user_id:
            session.user_id = user_details.userId
            session.save(update_fields=["user_id"])
        return

    session.user_id = user_details.userId
    session.user_profile = profile
    session.save(update_fields=["user_id", "user_profile"])