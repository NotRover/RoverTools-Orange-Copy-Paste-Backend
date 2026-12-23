import uuid
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, model_validator

from src.sync.schemas_v1 import ClientId

# A keyring is a JSON array of wrapped 32-byte keys; each wrap is well under
# 100 bytes, so this is room for a ring far longer than any space will rotate
# through, and a ceiling on what one member can make the server store.
MAX_WRAPPED_KEYRING_BYTES = 16384


# ── Space ─────────────────────────────────────────────────────────────────────


# A key from a client's icon or colour set: lowercase, digits and underscores,
# or empty to clear.
APPEARANCE_KEY = r"^[a-z0-9_]{0,32}$"


class CreateSpaceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # May members who join later read entries pushed before they joined?
    share_history: bool = True


class UpdateSpaceRequest(BaseModel):
    # Owner-only. Turning this ON also drops the floor for members who already
    # joined, so "share the history" means what it says rather than applying to
    # future joiners only. Turning it OFF never takes history away from someone
    # who can already read it - it only changes what the next joiner gets.
    #
    # Both fields are optional so a client can set one without restating the
    # other; omitting both is a no-op rather than an error.
    share_history: bool | None = None
    # Owner-only. May any member approve a join request, or only the owner?
    members_can_approve: bool | None = None
    # Owner-only. The space's tile: a key from the client's icon or colour set.
    # Omitted leaves it alone; "" goes back to the client's automatic pick. The
    # server checks the shape only, so a client can add icons without a deploy,
    # and a client that does not know a key shows its automatic pick instead.
    icon: str | None = Field(default=None, pattern=APPEARANCE_KEY)
    color: str | None = Field(default=None, pattern=APPEARANCE_KEY)


class CreateSpaceResponse(BaseModel):
    space_id: uuid.UUID
    invite_code: str


class MemberOut(BaseModel):
    user_id: uuid.UUID
    display_name: str = ""
    # Provider avatar URL (Google), or None — clients fall back to initials.
    avatar_url: str | None = None
    role: str
    joined_at: int
    # The member's X25519 identity public key, needed by the owner to wrap the
    # Space Key for them. None until that member registers their keys — such a
    # member cannot be wrapped for yet and is retried on the next distribution.
    identity_pubkey: str | None = None
    # Whether this member already holds a wrapped keyring. Lets the owner wrap
    # only for members who need one, instead of re-distributing to everybody on
    # every reconcile — which the server echoes back as `space:rekey` and would
    # otherwise drive an endless distribute/reconcile cycle. The keyring itself
    # is never exposed, only its presence.
    has_space_key: bool = False
    # The newest v3 Space Key this member's wrap reaches. Below the space's
    # `key_number` means they are waiting for it.
    ring_key_number: int = 0
    # Presence snapshot resolved from Redis at request time: true when any of
    # this member's devices is connected.
    online: bool = False


class SpaceOut(BaseModel):
    id: uuid.UUID
    owner_id: uuid.UUID
    name: str
    invite_code: str | None
    invite_expires_at: int | None
    share_history: bool = True
    # The owner's choice of tile; None means the client picks one.
    icon: str | None = None
    color: str | None = None
    created_at: int
    members: list[MemberOut] = Field(default_factory=list)
    # The *requesting* member's own wrapped keyring, so a client can recover it
    # after a restart. Space Keys live in memory only on the client, and the
    # `space:rekey` WebSocket event is fire-and-forget — without this, a member
    # who restarted could never decrypt the space again. Never exposes another
    # member's keyring.
    my_wrapped_space_keys: str | None = None
    # Whose identity key wrapped the keyring above. None means the owner - the
    # only possible writer before members could hand keys over.
    my_wrapped_by: uuid.UUID | None = None
    # Truncated hash of the newest Space Key. A client checks a keyring it just
    # unwrapped against this before adopting it, so a member handing out a key
    # that is not this space's is caught rather than silently breaking decryption.
    key_fingerprint: str | None = None
    # v3: the current Space Key and signed member list. 0 before the space has moved.
    key_number: int = 0
    list_revision: int = 0
    # Set while a departure's rekey is still owed. Only the owner acts on it: it
    # tells their client to mint a new key on top of the ring and redistribute.
    rekey_requested_at: int | None = None
    # The owner's approval policy, and what it means for *this* caller. The
    # derived flag is here so no client re-implements the rule and none of them
    # can disagree with the server about it.
    members_can_approve: bool = False
    i_can_approve: bool = False
    # Pending join requests on this space, for a caller who may approve them.
    # Zero for everybody else, so the count is safe to render unconditionally.
    pending_join_requests: int = 0

    model_config = {"from_attributes": True}


# ── Join ──────────────────────────────────────────────────────────────────────


class JoinRequest(BaseModel):
    invite_code: str


class JoinResponse(BaseModel):
    """The result of redeeming an invite code.

    A code no longer grants membership, so there is no space to return - only
    the name of the one asked for, which the requester needs to recognise what
    they are waiting on. `status` is "pending" for a fresh or still-undecided
    request and "declined" when a previous knock was turned down, which is the
    one case where the answer is already known.
    """

    status: Literal["pending", "declined"]
    space_name: str


# ── Key distribution ──────────────────────────────────────────────────────────


class WrappedKeyringEntry(BaseModel):
    user_id: uuid.UUID
    # JSON array of X25519-wrapped Space Keys, newest first — opaque to the server.
    wrapped_space_keys: str = Field(min_length=1, max_length=MAX_WRAPPED_KEYRING_BYTES)


class DistributeKeysRequest(BaseModel):
    wrapped_keyrings: list[WrappedKeyringEntry] = Field(max_length=256)
    # Fingerprint of the newest key in the rings above. Stored only from the
    # owner, who is the only one that mints a key: letting a member write here
    # would let it redefine what every other member verifies against. From a
    # member it says which key is relayed, and one the owner has replaced is refused.
    key_fingerprint: str | None = Field(default=None, max_length=64)


# ── Comments ──────────────────────────────────────────────────────────────────


class CreateCommentRequest(BaseModel):
    # The entry being commented on, addressed the way every space route
    # addresses one.
    client_id: ClientId
    entry_type: Literal["clipboard", "note"] = "clipboard"
    # Sealed under a random per-comment key; the server never sees the text or
    # who was mentioned in it.
    encrypted_body: str = Field(min_length=1, max_length=16384)
    # That key, X25519-wrapped under the Space Key. Opaque to the server. Empty for v3.
    wrapped_key: str = Field(default="", max_length=1024)
    # With format 3, `encrypted_body` is a whole signed v3 comment and `id` its id.
    format: Literal[2, 3] = 2
    id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _complete(self) -> CreateCommentRequest:
        if self.format == 2 and not self.wrapped_key:
            raise ValueError("wrapped_key is required")
        if self.format == 3 and self.id is None:
            raise ValueError("a v3 comment has an id")
        return self


class CommentOut(BaseModel):
    id: uuid.UUID
    space_id: uuid.UUID
    client_id: str
    entry_type: str
    author_id: uuid.UUID
    encrypted_body: str
    wrapped_key: str
    format: int = 2
    created_at: int

    model_config = {"from_attributes": True}


class CommentCountOut(BaseModel):
    """One entry's comment tally, for the chips on the feed.

    `latest_at` is what lets a client show an unread marker without pulling
    every thread: it compares the newest comment against the last time this
    device opened that entry.
    """

    client_id: str
    entry_type: str
    count: int
    latest_at: int


# ── Signed member lists (v3) ──────────────────────────────────────────────────

# base64 of the largest honest object of each kind, rounded up.
SIGNED_MAX = 400
LIST_MAX = 68_000
RING_MAX = 180_000


class RingWrapIn(BaseModel):
    user_id: uuid.UUID
    ring_wrap: str = Field(max_length=RING_MAX)


class ChainIn(BaseModel):
    member_list: str = Field(max_length=LIST_MAX)
    wraps: list[RingWrapIn] = Field(default_factory=list, max_length=1024)


class WrapsIn(BaseModel):
    wraps: list[RingWrapIn] = Field(min_length=1, max_length=256)


class ApprovalOut(BaseModel):
    user_id: uuid.UUID
    approval: str


class ChainOut(BaseModel):
    """What a member needs to check a space for itself, oldest list first."""

    lists: list[str]
    # Null when these reach the current revision.
    next_after: int | None
    ring_wrap: str | None
    # Members let in since the current list, each with the approval that did it.
    approvals: list[ApprovalOut]
    # Members who still need the current key. Anybody holding it may send it.
    waiting: list[uuid.UUID]


class RemovalIn(BaseModel):
    removal: str = Field(max_length=SIGNED_MAX)


class AdmitIn(BaseModel):
    """How somebody is let in, on an invite or a join request."""

    approval: str = Field(max_length=SIGNED_MAX)
    ring_wrap: str = Field(max_length=RING_MAX)


# ── Join requests ─────────────────────────────────────────────────────────────


class JoinRequestOut(BaseModel):
    id: uuid.UUID
    space_id: uuid.UUID
    space_name: str
    user_id: uuid.UUID
    display_name: str = ""
    avatar_url: str | None = None
    status: str
    created_at: int
    # The requester's X25519 identity public key, so the approver's client can
    # wrap the Space Key for them in the same action as the approval. None means
    # they have not registered keys yet - approving is still allowed, and they
    # pick a key up on the next distribution like any other keyless member.
    identity_pubkey: str | None = None


class ApproveJoinRequest(BaseModel):
    # JSON array of X25519-wrapped Space Keys, newest first, wrapped for the
    # requester's identity key. Opaque to the server. Optional because an
    # approver whose own ring has not arrived yet should still be able to let
    # somebody in - the requester then waits for a key the way any member does.
    wrapped_space_keys: str | None = Field(default=None, max_length=8192)
    # The v3 form: a signed approval and the key wrap. 409 `list_changed` when the
    # space moved on while the approver was deciding.
    admission: AdmitIn | None = None


class MyJoinRequestOut(BaseModel):
    """One of the caller's own outstanding knocks.

    A pending request is not a membership, so the space is absent from
    `GET /spaces` entirely - without this the requester would have nothing on
    screen at all, which is the state the old instant-join left them in. Carries
    the name and nothing else: they are not in the space, so there is nothing
    else of it they are entitled to.
    """

    space_id: uuid.UUID
    space_name: str
    created_at: int


# ── Invites ───────────────────────────────────────────────────────────────────


class CreateInviteRequest(BaseModel):
    email: EmailStr


class InviteOut(BaseModel):
    id: uuid.UUID
    space_id: uuid.UUID
    space_name: str
    inviter_id: uuid.UUID
    inviter_name: str
    invitee_email: str
    status: str
    created_at: int
    expires_at: int
    # The invitee's X25519 identity public key, so the inviter's client can wrap
    # the Space Key for them before they are a member. Sent only to the inviter
    # (see `list_invites`) - it is public key material either way, but there is no
    # reason for it to travel further than the one caller that uses it.
    invitee_identity_pubkey: str | None = None
    # The same for v3: whose bundle to look up and approve. Inviter only as well.
    invitee_user_id: uuid.UUID | None = None
    # Whether a wrapped keyring is already attached, waiting for the accept.
    has_space_key: bool = False

    model_config = {"from_attributes": True}


class AttachKeyRequest(BaseModel):
    # JSON array of X25519-wrapped Space Keys, newest first, wrapped for the
    # invitee's identity key. Opaque to the server.
    wrapped_space_keys: str = Field(min_length=1, max_length=MAX_WRAPPED_KEYRING_BYTES)


class InviteListResponse(BaseModel):
    sent: list[InviteOut]
    received: list[InviteOut]


class AcceptResponse(BaseModel):
    space_id: uuid.UUID
    name: str
