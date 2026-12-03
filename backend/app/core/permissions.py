from typing import Set, Tuple
from fastapi import HTTPException, status
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from backend.app.models.models import Friendship, SocialPost, Trip, TripMember, UserBlock


def get_blocked_user_ids(user_id: str, db: Session) -> Set[str]:
    """Returns all user IDs with a block relationship in either direction."""
    rows = db.query(UserBlock).filter(
        or_(
            UserBlock.blocker_id == user_id,
            UserBlock.blocked_id == user_id,
        )
    ).all()
    return {
        b.blocked_id if b.blocker_id == user_id else b.blocker_id
        for b in rows
    }


def is_blocked_between(user_a_id: str, user_b_id: str, db: Session) -> bool:
    """Checks whether either user has blocked the other."""
    if user_a_id == user_b_id:
        return False
    block = db.query(UserBlock).filter(
        or_(
            and_(UserBlock.blocker_id == user_a_id, UserBlock.blocked_id == user_b_id),
            and_(UserBlock.blocker_id == user_b_id, UserBlock.blocked_id == user_a_id),
        )
    ).first()
    return block is not None


def get_accepted_friend_ids(user_id: str, db: Session) -> Set[str]:
    """Returns all user IDs with a bidirectional ACCEPTED friendship."""
    friendships = db.query(Friendship).filter(
        or_(
            Friendship.user_id == user_id,
            Friendship.friend_id == user_id,
        ),
        Friendship.status == "ACCEPTED",
    ).all()
    return {
        f.friend_id if f.user_id == user_id else f.user_id
        for f in friendships
    }


def are_accepted_friends(user_a_id: str, user_b_id: str, db: Session) -> bool:
    """Checks for an ACCEPTED friendship in either direction."""
    if user_a_id == user_b_id:
        return False
    friendship = db.query(Friendship).filter(
        or_(
            and_(Friendship.user_id == user_a_id, Friendship.friend_id == user_b_id),
            and_(Friendship.user_id == user_b_id, Friendship.friend_id == user_a_id),
        ),
        Friendship.status == "ACCEPTED",
    ).first()
    return friendship is not None


def is_trip_member_or_creator(trip_id: str, user_id: str, db: Session) -> bool:
    """Checks whether a user is an active member or creator of a trip."""
    is_member = (
        db.query(TripMember)
        .filter(TripMember.trip_id == trip_id, TripMember.user_id == user_id)
        .first()
        is not None
    )
    if is_member:
        return True
    is_creator = (
        db.query(Trip)
        .filter(Trip.id == trip_id, Trip.created_by_id == user_id)
        .first()
        is not None
    )
    return is_creator


def can_view_social_post(post: SocialPost, viewer_id: str, db: Session) -> bool:
    """
    Centralized visibility authorization for social posts and trip memories:
    - Author always owns and can view their own post.
    - Bidirectional UserBlock denies visibility for all posts (including PUBLIC and trip-linked).
    - PRIVATE posts are strictly author-only, even when linked to a trip.
    - PUBLIC posts are visible to any non-blocked user.
    - FRIENDS posts without a trip_id are strictly limited to accepted bidirectional friends
      (sharing a trip never exposes unrelated FRIENDS-only posts).
    - Trip-linked non-private memories (post.trip_id is set) are explicitly visible to accepted
      friends as well as active co-members/creator of that specific trip.
    """
    if post.user_id == viewer_id:
        return True

    if is_blocked_between(post.user_id, viewer_id, db):
        return False

    privacy = (post.privacy or "FRIENDS").upper()
    if privacy == "PRIVATE":
        return False
    if privacy == "PUBLIC":
        return True
    if privacy == "FRIENDS":
        if are_accepted_friends(post.user_id, viewer_id, db):
            return True
        # Explicit trip-memory rule: only posts explicitly attached to this trip are shared with co-members
        if post.trip_id is not None and is_trip_member_or_creator(post.trip_id, viewer_id, db):
            return True
        return False
    return False


def require_post_view_access(post: SocialPost, viewer_id: str, db: Session) -> None:
    """Raises 403 Forbidden if viewer_id is not authorized to access or interact with post."""
    if not can_view_social_post(post, viewer_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view or interact with this post.",
        )


def verify_direct_chat_authorized(
    user_a_id: str, user_b_id: str, db: Session
) -> Tuple[bool, str]:
    """Checks block and accepted-friendship requirements for direct messaging."""
    if is_blocked_between(user_a_id, user_b_id, db):
        return False, "Direct messaging is unavailable due to a block restriction."
    if not are_accepted_friends(user_a_id, user_b_id, db):
        return False, "You can only direct message accepted friends."
    return True, ""

