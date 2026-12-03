from datetime import timedelta
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.app.core.config import Settings, settings, validate_runtime_secrets
from backend.app.core.database import get_db
from backend.app.core.security import create_access_token, hash_reset_token
from backend.app.core.upload_security import resolve_safe_storage_path
from backend.app.main import app
from backend.app.models.models import (
    Conversation,
    ConversationMember,
    PasswordResetToken,
    UserBlock,
    utc_now,
)

client = TestClient(app)


def _get_app_db():
    override = app.dependency_overrides.get(get_db)
    gen = override() if override else get_db()
    db = next(gen)
    return db, gen


def _register_user(prefix: str, password: str = "StrongPass123!"):
    suffix = uuid.uuid4().hex[:8]
    username = f"{prefix}_{suffix}"
    email = f"{prefix}_{suffix}@example.com"
    res = client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": email,
            "full_name": f"{prefix.title()} User",
            "password": password,
            "default_currency": "INR",
        },
    )
    assert res.status_code == 201, res.text
    data = res.json()
    return data["access_token"], data["user"], email, password


def _make_friends(token_a: str, user_b_id: str, token_b: str):
    h_a = {"Authorization": f"Bearer {token_a}"}
    h_b = {"Authorization": f"Bearer {token_b}"}
    req = client.post("/api/v1/friends/request", json={"friend_id": user_b_id}, headers=h_a)
    assert req.status_code == 201, req.text
    acc = client.post(f"/api/v1/friends/requests/{req.json()['id']}/accept", headers=h_b)
    assert acc.status_code == 200, acc.text


def _create_trip(token: str, name: str = "Security Audit Trip"):
    res = client.post(
        "/api/v1/trips/",
        json={"name": name, "currency": "INR"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 201, res.text
    return res.json()


# ---------------------------------------------------------------------------
# 1. Password Reset Confidentiality, Expiration & Reuse Prevention
# ---------------------------------------------------------------------------

def test_password_reset_disabled_when_email_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "PASSWORD_RESET_ENABLED", False)
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    monkeypatch.setattr(settings, "SMTP_FROM", None)

    _, _, email, _ = _register_user("pwdis")

    req_res = client.post("/api/v1/auth/password-reset-request", json={"email": email})
    assert req_res.status_code == 503
    assert "dev_reset_token" not in req_res.json()

    conf_res = client.post(
        "/api/v1/auth/password-reset-confirm",
        json={"token": "any-token", "new_password": "NewPassword123!"},
    )
    assert conf_res.status_code == 503


def test_password_reset_lifecycle_and_change_password(monkeypatch):
    from backend.app.api.v1 import auth as auth_module

    monkeypatch.setattr(settings, "PASSWORD_RESET_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "SMTP_FROM", "noreply@example.test")

    sent_emails = []
    monkeypatch.setattr(
        auth_module,
        "send_password_reset_email",
        lambda recipient, token: sent_emails.append((recipient, token)),
    )

    token_u, user, email, old_password = _register_user("pwrst")

    # Non-existent email returns identical generic 200 without revealing account existence
    unknown_res = client.post(
        "/api/v1/auth/password-reset-request",
        json={"email": f"missing_{uuid.uuid4().hex[:6]}@example.com"},
    )
    assert unknown_res.status_code == 200
    assert "dev_reset_token" not in unknown_res.json()
    assert len(sent_emails) == 0

    # Existing email gets generic 200 and dispatches token only out-of-band
    known_res = client.post("/api/v1/auth/password-reset-request", json={"email": email})
    assert known_res.status_code == 200
    assert known_res.json() == unknown_res.json()
    assert "dev_reset_token" not in known_res.json()
    assert len(sent_emails) == 1
    first_reset_token = sent_emails[0][1]

    # Legacy JWT reset tokens (`sub=reset:...` or `type=reset`) must never work as access or reset tokens
    legacy_jwt = create_access_token(f"reset:{user['id']}")
    legacy_me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_jwt}"})
    assert legacy_me.status_code == 401
    legacy_confirm = client.post(
        "/api/v1/auth/password-reset-confirm",
        json={"token": legacy_jwt, "new_password": "HackedPassword123!"},
    )
    assert legacy_confirm.status_code == 400

    # Confirm with valid single-use token
    confirm_res = client.post(
        "/api/v1/auth/password-reset-confirm",
        json={"token": first_reset_token, "new_password": "ResetPass456!"},
    )
    assert confirm_res.status_code == 200

    # Replay of the same token must fail
    reuse_res = client.post(
        "/api/v1/auth/password-reset-confirm",
        json={"token": first_reset_token, "new_password": "AnotherPass789!"},
    )
    assert reuse_res.status_code == 400

    # Old password no longer logs in; new password logs in
    bad_login = client.post("/api/v1/auth/login", json={"email": email, "password": old_password})
    assert bad_login.status_code == 401
    good_login = client.post("/api/v1/auth/login", json={"email": email, "password": "ResetPass456!"})
    assert good_login.status_code == 200

    # Expired token must fail
    db, gen = _get_app_db()
    try:
        expired_raw = f"expired-{uuid.uuid4().hex}"
        db.add(
            PasswordResetToken(
                user_id=user["id"],
                token_hash=hash_reset_token(expired_raw),
                expires_at=utc_now() - timedelta(minutes=1),
            )
        )
        db.commit()
    finally:
        gen.close()

    expired_res = client.post(
        "/api/v1/auth/password-reset-confirm",
        json={"token": expired_raw, "new_password": "ExpiredFail123!"},
    )
    assert expired_res.status_code == 400

    # Authenticated change-password remains functional
    new_token = good_login.json()["access_token"]
    chg_res = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "ResetPass456!", "new_password": "ChangedPass999!"},
        headers={"Authorization": f"Bearer {new_token}"},
    )
    assert chg_res.status_code == 200
    assert client.post(
        "/api/v1/auth/login", json={"email": email, "password": "ChangedPass999!"}
    ).status_code == 200
    assert token_u


# ---------------------------------------------------------------------------
# 2. Authentication Rate Limiting, Query Token Removal & Secret Config
# ---------------------------------------------------------------------------

def test_auth_rate_limiting_and_query_token_rejection(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)

    token, _, email, _ = _register_user("ratelim")

    # Query-string token must be rejected everywhere (no ?token= auth) using cookieless client
    cookieless = TestClient(app)
    assert cookieless.get(f"/api/v1/auth/me?token={token}").status_code == 401
    assert cookieless.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    # Trigger login rate limit (> 10 requests in 60s)
    statuses = []
    retry_after = None
    for _ in range(11):
        resp = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "WrongPassword!"},
        )
        statuses.append(resp.status_code)
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")

    assert 429 in statuses
    assert retry_after is not None and int(retry_after) >= 1


def test_production_secret_validation_rejects_weak_secrets():
    weak_prod = Settings(ENVIRONMENT="production", SECRET_KEY="secret")
    with pytest.raises(RuntimeError):
        validate_runtime_secrets(weak_prod)

    short_prod = Settings(ENVIRONMENT="production", SECRET_KEY="too-short-secret")
    with pytest.raises(RuntimeError):
        validate_runtime_secrets(short_prod)

    strong_prod = Settings(ENVIRONMENT="production", SECRET_KEY="x" * 48)
    validate_runtime_secrets(strong_prod)


# ---------------------------------------------------------------------------
# 3. Social Privacy (PRIVATE, FRIENDS, Bidirectional Blocks, Trip Membership)
# ---------------------------------------------------------------------------

def test_social_privacy_and_block_enforcement():
    t_author, u_author, _, _ = _register_user("soc_auth")
    t_friend, u_friend, _, _ = _register_user("soc_fr")
    t_stranger, _, _, _ = _register_user("soc_str")

    _make_friends(t_author, u_friend["id"], t_friend)

    h_author = {"Authorization": f"Bearer {t_author}"}
    h_friend = {"Authorization": f"Bearer {t_friend}"}
    h_stranger = {"Authorization": f"Bearer {t_stranger}"}

    # Create PRIVATE, FRIENDS, and PUBLIC posts
    priv_post = client.post(
        "/api/v1/social/posts",
        json={"caption": "My private secret", "privacy": "PRIVATE", "media_urls": []},
        headers=h_author,
    ).json()
    fr_post = client.post(
        "/api/v1/social/posts",
        json={"caption": "Friends only update", "privacy": "FRIENDS", "media_urls": []},
        headers=h_author,
    ).json()
    pub_post = client.post(
        "/api/v1/social/posts",
        json={"caption": "Public post", "privacy": "PUBLIC", "media_urls": []},
        headers=h_author,
    ).json()

    # PRIVATE post: forbidden for both friend and stranger across likes and comments
    for hdr in (h_friend, h_stranger):
        assert client.post(f"/api/v1/social/posts/{priv_post['id']}/like", headers=hdr).status_code == 403
        assert client.get(f"/api/v1/social/posts/{priv_post['id']}/comments", headers=hdr).status_code == 403
        assert (
            client.post(
                f"/api/v1/social/posts/{priv_post['id']}/comments",
                json={"content": "Should fail"},
                headers=hdr,
            ).status_code
            == 403
        )

    # FRIENDS post: friend allowed, stranger blocked with 403
    assert client.post(f"/api/v1/social/posts/{fr_post['id']}/like", headers=h_friend).status_code == 200
    assert (
        client.post(
            f"/api/v1/social/posts/{fr_post['id']}/comments",
            json={"content": "Nice!"},
            headers=h_friend,
        ).status_code
        == 200
    )
    assert client.get(f"/api/v1/social/posts/{fr_post['id']}/comments", headers=h_friend).status_code == 200

    assert client.post(f"/api/v1/social/posts/{fr_post['id']}/like", headers=h_stranger).status_code == 403
    assert client.get(f"/api/v1/social/posts/{fr_post['id']}/comments", headers=h_stranger).status_code == 403
    assert (
        client.post(
            f"/api/v1/social/posts/{fr_post['id']}/comments",
            json={"content": "Stranger peek"},
            headers=h_stranger,
        ).status_code
        == 403
    )

    # Block between author and friend: must revoke PUBLIC & FRIENDS visibility and interactions both ways
    db, gen = _get_app_db()
    try:
        db.add(UserBlock(blocker_id=u_friend["id"], blocked_id=u_author["id"], reason="Test block"))
        db.commit()
    finally:
        gen.close()

    friend_feed_ids = [p["id"] for p in client.get("/api/v1/social/posts", headers=h_friend).json()]
    assert pub_post["id"] not in friend_feed_ids
    assert fr_post["id"] not in friend_feed_ids

    author_feed_ids = [p["id"] for p in client.get("/api/v1/social/posts", headers=h_author).json()]
    assert pub_post["id"] in author_feed_ids

    # Blocked friend can no longer like/comment on either FRIENDS or PUBLIC post
    for pid in (fr_post["id"], pub_post["id"]):
        assert client.post(f"/api/v1/social/posts/{pid}/like", headers=h_friend).status_code == 403
        assert client.get(f"/api/v1/social/posts/{pid}/comments", headers=h_friend).status_code == 403
        assert (
            client.post(
                f"/api/v1/social/posts/{pid}/comments",
                json={"content": "Blocked comment"},
                headers=h_friend,
            ).status_code
            == 403
        )


def test_trip_membership_restrictions_memories_and_trip_chat():
    t_owner, _, _, _ = _register_user("tr_own")
    t_outsider, _, _, _ = _register_user("tr_out")

    h_owner = {"Authorization": f"Bearer {t_owner}"}
    h_outsider = {"Authorization": f"Bearer {t_outsider}"}

    trip = _create_trip(t_owner, "Restricted Trip")
    trip_id = trip["id"]

    # Owner posts a PRIVATE and a FRIENDS memory on the trip
    mem_friends = client.post(
        "/api/v1/social/posts",
        json={"caption": "Trip view", "trip_id": trip_id, "privacy": "FRIENDS", "media_urls": []},
        headers=h_owner,
    ).json()

    # Non-member cannot view trip memories or create/read trip chat
    assert client.get(f"/api/v1/social/trips/{trip_id}/memories", headers=h_outsider).status_code == 403
    assert client.post(f"/api/v1/chat/trips/{trip_id}/conversation", headers=h_outsider).status_code == 403
    assert (
        client.post(
            "/api/v1/social/posts",
            json={"caption": "Outsider spam", "trip_id": trip_id, "privacy": "PUBLIC", "media_urls": []},
            headers=h_outsider,
        ).status_code
        == 403
    )

    # Owner creates trip group chat; outsider cannot read or post to it
    trip_conv = client.post(f"/api/v1/chat/trips/{trip_id}/conversation", headers=h_owner)
    assert trip_conv.status_code == 200
    conv_id = trip_conv.json()["id"]

    assert client.get(f"/api/v1/chat/conversations/{conv_id}/messages", headers=h_outsider).status_code == 403
    assert (
        client.post(
            f"/api/v1/chat/conversations/{conv_id}/messages",
            json={"content": "Sneak into trip chat"},
            headers=h_outsider,
        ).status_code
        == 403
    )
    assert client.get(f"/api/v1/social/trips/{trip_id}/memories", headers=h_owner).json()[0]["id"] == mem_friends["id"]


# ---------------------------------------------------------------------------
# 4. Direct Chat Authorization & Block Enforcement
# ---------------------------------------------------------------------------

def test_direct_chat_requires_friendship_and_respects_blocks():
    t_alice, u_alice, _, _ = _register_user("dm_a")
    t_bob, u_bob, _, _ = _register_user("dm_b")

    h_alice = {"Authorization": f"Bearer {t_alice}"}
    h_bob = {"Authorization": f"Bearer {t_bob}"}

    # Stranger direct chat creation rejected with 403
    no_friend = client.post(
        "/api/v1/chat/conversations/direct",
        json={"friend_id": u_bob["id"]},
        headers=h_alice,
    )
    assert no_friend.status_code == 403

    # Legacy direct conversation without friendship cannot be read, sent to, or marked read
    db, gen = _get_app_db()
    try:
        legacy_conv = Conversation(type="DIRECT")
        db.add(legacy_conv)
        db.flush()
        db.add(ConversationMember(conversation_id=legacy_conv.id, user_id=u_alice["id"], role="MEMBER"))
        db.add(ConversationMember(conversation_id=legacy_conv.id, user_id=u_bob["id"], role="MEMBER"))
        db.commit()
        legacy_id = legacy_conv.id
    finally:
        gen.close()

    assert client.get(f"/api/v1/chat/conversations/{legacy_id}/messages", headers=h_alice).status_code == 403
    assert (
        client.post(
            f"/api/v1/chat/conversations/{legacy_id}/messages",
            json={"content": "Hi stranger"},
            headers=h_alice,
        ).status_code
        == 403
    )
    assert client.post(f"/api/v1/chat/conversations/{legacy_id}/read", headers=h_alice).status_code == 403

    # Establish friendship -> same direct chat works
    _make_friends(t_alice, u_bob["id"], t_bob)
    ok_conv = client.post(
        "/api/v1/chat/conversations/direct",
        json={"friend_id": u_bob["id"]},
        headers=h_alice,
    )
    assert ok_conv.status_code == 200
    conv_id = ok_conv.json()["id"]

    sent = client.post(
        f"/api/v1/chat/conversations/{conv_id}/messages",
        json={"content": "Hello friend"},
        headers=h_alice,
    )
    assert sent.status_code == 200

    # Block user -> existing conversation hidden & read/send/mark-read denied cleanly without deleting history
    db, gen = _get_app_db()
    try:
        db.add(UserBlock(blocker_id=u_bob["id"], blocked_id=u_alice["id"], reason="DM block"))
        db.commit()
    finally:
        gen.close()

    assert not any(c["id"] == conv_id for c in client.get("/api/v1/chat/conversations", headers=h_alice).json())
    assert client.get(f"/api/v1/chat/conversations/{conv_id}/messages", headers=h_alice).status_code == 403
    assert (
        client.post(
            f"/api/v1/chat/conversations/{conv_id}/messages",
            json={"content": "Blocked DM"},
            headers=h_alice,
        ).status_code
        == 403
    )
    assert client.post(f"/api/v1/chat/conversations/{conv_id}/read", headers=h_bob).status_code == 403


# ---------------------------------------------------------------------------
# 5. Upload & Media URL Validation
# ---------------------------------------------------------------------------

def test_invalid_uploads_path_traversal_and_media_urls():
    t_owner, u_owner, _, _ = _register_user("upl_own")
    t_friend, u_friend, _, _ = _register_user("upl_fr")
    _make_friends(t_owner, u_friend["id"], t_friend)

    h_owner = {"Authorization": f"Bearer {t_owner}"}

    # 1. Fake/empty/executable avatar uploads must fail with 400
    fake_jpg = client.post(
        "/api/v1/auth/avatar",
        files={"file": ("evil.jpg", b"<script>alert(1)</script>", "image/jpeg")},
        headers=h_owner,
    )
    assert fake_jpg.status_code == 400

    empty_png = client.post(
        "/api/v1/auth/avatar",
        files={"file": ("empty.png", b"", "image/png")},
        headers=h_owner,
    )
    assert empty_png.status_code == 400

    # Valid JPEG avatar succeeds
    valid_jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    ok_avatar = client.post(
        "/api/v1/auth/avatar",
        files={"file": ("photo.jpg", valid_jpeg_bytes, "image/jpeg")},
        headers=h_owner,
    )
    assert ok_avatar.status_code == 200

    # 2. Fake receipt upload rejected; valid PDF accepted
    trip = _create_trip(t_owner, "Receipt Security Trip")
    exp_res = client.post(
        "/api/v1/expenses/",
        json={
            "trip_id": trip["id"],
            "payer_id": u_owner["id"],
            "description": "Dinner",
            "amount_paise": 50000,
            "split_method": "EQUAL",
            "participant_ids": [u_owner["id"]],
        },
        headers=h_owner,
    )
    assert exp_res.status_code == 201, exp_res.text
    exp_id = exp_res.json()["id"]

    fake_pdf = client.post(
        f"/api/v1/receipts/upload/{exp_id}",
        files={"file": ("fake.pdf", b"not-a-pdf-payload", "application/pdf")},
        headers=h_owner,
    )
    assert fake_pdf.status_code == 400

    ok_pdf = client.post(
        f"/api/v1/receipts/upload/{exp_id}",
        files={"file": ("receipt.pdf", b"%PDF-1.4\n%fake-body", "application/pdf")},
        headers=h_owner,
    )
    assert ok_pdf.status_code == 200

    view_pdf = client.get(f"/api/v1/receipts/view/{exp_id}", headers=h_owner)
    assert view_pdf.status_code == 200
    assert view_pdf.headers.get("x-content-type-options") == "nosniff"

    # 3. Path traversal helper rejects parent escapes
    with pytest.raises(ValueError):
        resolve_safe_storage_path("uploads/avatars", "../../secret.txt")

    # 4. Unsafe media URLs rejected with 422 on profile, social post, and chat message
    for bad_url in ("javascript:alert(1)", "data:text/html,<script>", "//evil.example/a.png", "/etc/passwd"):
        assert client.put("/api/v1/auth/me", json={"avatar_url": bad_url}, headers=h_owner).status_code == 422
        assert (
            client.post(
                "/api/v1/social/posts",
                json={"caption": "XSS test", "privacy": "PUBLIC", "media_urls": [bad_url]},
                headers=h_owner,
            ).status_code
            == 422
        )

    conv = client.post(
        "/api/v1/chat/conversations/direct",
        json={"friend_id": u_friend["id"]},
        headers=h_owner,
    ).json()
    assert (
        client.post(
            f"/api/v1/chat/conversations/{conv['id']}/messages",
            json={"content": "", "media_url": "javascript:alert(1)"},
            headers=h_owner,
        ).status_code
        == 422
    )

    # 5. Safe relative theme URL and HTTPS URL accepted
    assert client.put("/api/v1/auth/me", json={"avatar_url": "/themes/ocean.jpg"}, headers=h_owner).status_code == 200
    assert (
        client.post(
            "/api/v1/social/posts",
            json={"caption": "Safe media", "privacy": "PUBLIC", "media_urls": ["https://example.com/pic.jpg"]},
            headers=h_owner,
        ).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# 6. Phase 1.1 Final Verification Tests (Concurrency, Sessions, Proxy, Trips)
# ---------------------------------------------------------------------------

def test_concurrent_reset_confirm_atomic_single_use_and_session_invalidation(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from starlette.requests import Request
    from backend.app.api.v1 import auth as auth_module
    from backend.app.core.database import Base

    monkeypatch.setattr(settings, "PASSWORD_RESET_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "SMTP_FROM", "noreply@example.test")
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)

    sent_emails = []
    monkeypatch.setattr(
        auth_module,
        "send_password_reset_email",
        lambda recipient, token: sent_emails.append((recipient, token)),
    )

    # Use isolated file-based SQLite DB so multiple worker threads open independent connections
    db_file = tmp_path / "concurrent_reset.db"
    pg_test_engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    Base.metadata.create_all(bind=pg_test_engine)
    ConcurrentSession = sessionmaker(autocommit=False, autoflush=False, bind=pg_test_engine)

    def override_concurrent_db():
        s = ConcurrentSession()
        try:
            yield s
        finally:
            s.close()

    prior_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_concurrent_db
    try:
        local_client = TestClient(app)
        reg = local_client.post(
            "/api/v1/auth/register",
            json={
                "username": f"concur_{uuid.uuid4().hex[:6]}",
                "email": f"concur_{uuid.uuid4().hex[:6]}@example.com",
                "full_name": "Concurrent User",
                "password": "OldPassword123!",
                "default_currency": "INR",
            },
        )
        assert reg.status_code == 201, reg.text
        old_token = reg.json()["access_token"]
        email = reg.json()["user"]["email"]

        assert (
            local_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code
            == 200
        )

        req_res = local_client.post("/api/v1/auth/password-reset-request", json={"email": email})
        assert req_res.status_code == 200
        reset_code = sent_emails[-1][1]

        def attempt_confirm(idx: int):
            c = TestClient(app)
            return c.post(
                "/api/v1/auth/password-reset-confirm",
                json={"token": reset_code, "new_password": f"AtomicPass{idx}!!"},
            ).status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            statuses = list(pool.map(attempt_confirm, range(4)))

        assert statuses.count(200) == 1
        assert statuses.count(400) == 3

        # Prior session JWT is invalidated immediately after password reset
        assert (
            local_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code
            == 401
        )
    finally:
        if prior_override is not None:
            app.dependency_overrides[get_db] = prior_override
        else:
            app.dependency_overrides.pop(get_db, None)
        pg_test_engine.dispose()


def test_change_password_rotates_token_and_invalidates_prior_sessions():
    old_token, _, email, old_pw = _register_user("sessrot")
    second_login = client.post("/api/v1/auth/login", json={"email": email, "password": old_pw})
    assert second_login.status_code == 200
    stale_other_token = second_login.json()["access_token"]

    chg = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": old_pw, "new_password": "RotatedPassword789!"},
        headers={"Authorization": f"Bearer {old_token}"},
    )
    assert chg.status_code == 200, chg.text
    fresh_token = chg.json()["access_token"]

    cookieless = TestClient(app)
    assert cookieless.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401
    assert (
        cookieless.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {stale_other_token}"}).status_code
        == 401
    )
    assert cookieless.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {fresh_token}"}).status_code == 200


def test_proxy_ip_extraction_and_rate_limiter_memory_bounds(monkeypatch):
    from starlette.requests import Request
    from backend.app.core.rate_limit import SlidingWindowRateLimiter, get_client_ip

    def make_req(xff: str, peer_host: str = "198.51.100.10"):
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/auth/login",
            "headers": [(b"x-forwarded-for", xff.encode("latin-1"))] if xff else [],
            "client": (peer_host, 12345),
        }
        return Request(scope)

    # Without trusted proxy, spoofed X-Forwarded-For is completely ignored
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    assert get_client_ip(make_req("1.2.3.4, 5.6.7.8", "198.51.100.10")) == "198.51.100.10"

    # Behind trusted Render/reverse proxy, rightmost proxy-appended hop is used (cannot spoof left side)
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    assert get_client_ip(make_req("9.9.9.9, 203.0.113.42", "10.0.0.5")) == "203.0.113.42"
    assert get_client_ip(make_req("8.8.8.8, 203.0.113.42", "10.0.0.5")) == "203.0.113.42"

    # Bounded bucket capacity prevents unbounded memory growth
    bounded = SlidingWindowRateLimiter(max_buckets=100)
    for i in range(250):
        bounded.check(f"login:ip_{i}", max_requests=5, window_seconds=60)
    assert len(bounded._buckets) <= 100


def test_shared_trip_never_exposes_unrelated_friends_only_posts():
    t_alice, u_alice, _, _ = _register_user("trip_iso_a")
    t_bob, _, _, _ = _register_user("trip_iso_b")
    h_alice = {"Authorization": f"Bearer {t_alice}"}
    h_bob = {"Authorization": f"Bearer {t_bob}"}

    # Alice and Bob share trip T1, but are NOT friends
    trip1 = _create_trip(t_alice, "Shared Ride T1")
    trip2 = _create_trip(t_alice, "Private Group Ride T2")
    join_res = client.post("/api/v1/trips/join", json={"invite_code": trip1["invite_code"]}, headers=h_bob)
    assert join_res.status_code == 200

    # Alice posts a general FRIENDS-only post (no trip_id) and another FRIENDS post attached to T2
    general_fr = client.post(
        "/api/v1/social/posts",
        json={"caption": "Friends only diary", "privacy": "FRIENDS", "media_urls": []},
        headers=h_alice,
    ).json()
    other_trip_fr = client.post(
        "/api/v1/social/posts",
        json={"caption": "T2 memory", "trip_id": trip2["id"], "privacy": "FRIENDS", "media_urls": []},
        headers=h_alice,
    ).json()

    # Neither appears in Bob's feed or user profile query
    bob_feed_ids = [p["id"] for p in client.get("/api/v1/social/posts", headers=h_bob).json()]
    bob_prof_ids = [p["id"] for p in client.get(f"/api/v1/social/posts?user_id={u_alice['id']}", headers=h_bob).json()]
    assert general_fr["id"] not in bob_feed_ids
    assert other_trip_fr["id"] not in bob_feed_ids
    assert general_fr["id"] not in bob_prof_ids
    assert other_trip_fr["id"] not in bob_prof_ids

    # Bob cannot like or read/post comments on either post
    for pid in (general_fr["id"], other_trip_fr["id"]):
        assert client.post(f"/api/v1/social/posts/{pid}/like", headers=h_bob).status_code == 403
        assert client.get(f"/api/v1/social/posts/{pid}/comments", headers=h_bob).status_code == 403
        assert (
            client.post(
                f"/api/v1/social/posts/{pid}/comments",
                json={"content": "Should be forbidden"},
                headers=h_bob,
            ).status_code
            == 403
        )

