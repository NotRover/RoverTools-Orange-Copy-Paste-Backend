"""Reading and checking the signed objects of encryption format 3 (v3). The byte layouts are defined by the app's
`src-tauri/src/sync/signed_objects/FORMAT.md`; this file follows it and defines nothing.
What format 3 changes from format 2 is in `docs/architecture.md`, section 7.6.

What this can check, it checks: layout, who signed, and that an object says what the
request around it says. It is not what keeps anybody safe. Every device checks the same
things again against keys it pinned itself, because a server that wanted to cheat would
start here. The point is to refuse a broken or forged object before others pull it.
"""

import base64
import binascii
import hashlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException, status

VERSION = 3
BUNDLE, LIST, APPROVAL, RING, ITEM, TOMBSTONE, _, SHARE, REMOVAL, PINS, MARKER, COMMENT, SETTINGS = range(1, 14)

_SIG_LABEL = {
    LIST: "sig/member-list", APPROVAL: "sig/approval", RING: "sig/ring-wrap", ITEM: "sig/item",
    TOMBSTONE: "sig/tombstone", SHARE: "sig/space-share", REMOVAL: "sig/space-removal", COMMENT: "sig/space-comment",
}
_SIZE = {BUNDLE: 1330, APPROVAL: 198, ITEM: 294, TOMBSTONE: 294, SHARE: 251, REMOVAL: 211, MARKER: 90}
_ENTRY_TYPES = {1: "clipboard", 2: "note"}
_KINDS = {1: "text", 2: "image", 3: "html", 4: "file", 5: "note"}
_MAX_COUNTER = 2**53 - 1
_MAX_MEMBERS = 1024
_MAX_RING_KEYS = 4096
_MAX_COMMENT = 8443
_MAX_SETTINGS = 54 + 64 * 1024


class BadObject(ValueError):
    """Not a valid v3 object, or not the one the request says it is."""


def refusal(exc: BadObject) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"bad_object: {exc}")


@contextmanager
def refusing_bad() -> Iterator[None]:
    """Answer a bad object with 422 `bad_object`."""
    try:
        yield
    except BadObject as exc:
        raise refusal(exc) from exc


def _label(label: str) -> bytes:
    full = f"orange-copy-paste/v3/{label}".encode()
    return bytes([len(full)]) + full


def _hash(label: str, data: bytes) -> bytes:
    return hashlib.sha256(_label(label) + data).digest()


def decode(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BadObject("not base64") from exc


def _uuid(raw: bytes, at: int) -> uuid.UUID:
    return uuid.UUID(bytes=raw[at : at + 16])


def _int(raw: bytes, at: int, size: int) -> int:
    value = int.from_bytes(raw[at : at + size], "big")
    if value > _MAX_COUNTER:
        raise BadObject("number out of range")
    return value


def _bool(raw: bytes, at: int) -> bool:
    if raw[at] > 1:
        raise BadObject("not a boolean")
    return raw[at] == 1


def _open(text: str, *kinds: int) -> bytes:
    raw = decode(text)
    if len(raw) < 2 or raw[0] != VERSION or raw[1] not in kinds:
        raise BadObject("wrong format version or type")
    size = _SIZE.get(raw[1])
    if size is not None and len(raw) != size:
        raise BadObject("wrong length")
    return raw


@dataclass(frozen=True)
class Identity:
    user_id: uuid.UUID
    code: bytes
    sign_key: bytes


def identity(text: str) -> Identity:
    raw = _open(text, BUNDLE)
    key = raw[18:50]
    _verify(key, "sig/identity-bundle", raw)
    return Identity(_uuid(raw, 2), _hash("hash/identity-code", raw[:-64]), key)


def _verify(key: bytes, label: str, raw: bytes) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(raw[-64:], _label(label) + raw[:-64])
    except (InvalidSignature, ValueError) as exc:
        raise BadObject("bad signature") from exc


def _signed(raw: bytes, signer: Identity) -> bytes:
    """The part every signed object shares: who signed it, and that they did."""
    if _uuid(raw, 2) != signer.user_id or raw[18:50] != signer.code:
        raise BadObject("signed by somebody else")
    _verify(signer.sign_key, _SIG_LABEL[raw[1]], raw)
    return raw


@dataclass(frozen=True)
class MemberList:
    space_id: uuid.UUID
    key_number: int
    revision: int
    members_can_approve: bool
    share_history: bool
    key_commitment: bytes
    previous: bytes
    members: dict[uuid.UUID, tuple[bytes, int]]
    owner: uuid.UUID
    hash: bytes


def member_list(text: str, signer: Identity | None) -> MemberList:
    """`signer` None reads a list this service has already accepted."""
    raw = _open(text, LIST)
    if len(raw) < 210:
        raise BadObject("wrong length")
    count = _int(raw, 144, 2)
    if not 1 <= count <= _MAX_MEMBERS or len(raw) != 210 + 49 * count:
        raise BadObject("wrong member count")
    if signer is not None:
        _signed(raw, signer)
    members: dict[uuid.UUID, tuple[bytes, int]] = {}
    last = b""
    for i in range(count):
        row = raw[146 + 49 * i : 195 + 49 * i]
        if row[:16] <= last:
            raise BadObject("members out of order")
        last = row[:16]
        members[uuid.UUID(bytes=row[:16])] = (row[16:48], row[48])
    owner = _uuid(raw, 2)
    if [u for u, (_, role) in members.items() if role == 1] != [owner] or any(
        role not in (1, 2) for _, role in members.values()
    ) or members[owner][0] != raw[18:50]:
        raise BadObject("the signer must be the one owner")
    if raw[78] not in (1, 2):
        raise BadObject("unknown approval setting")
    return MemberList(
        space_id=_uuid(raw, 50), key_number=_int(raw, 66, 4), revision=_int(raw, 70, 8),
        members_can_approve=raw[78] == 2, share_history=_bool(raw, 79), key_commitment=raw[80:112],
        previous=raw[112:144], members=members, owner=owner, hash=_hash("hash/member-list", raw[:-64]),
    )


def check_follows(new: MemberList, old: MemberList | None) -> None:
    """The four rules in FORMAT.md under "Member list"."""
    if old is None:
        if new.revision != 1 or new.key_number != 1 or new.previous != bytes(32):
            raise BadObject("a first list starts at 1")
        return
    if new.space_id != old.space_id or new.owner != old.owner:
        raise BadObject("another space or owner")
    if new.revision != old.revision + 1 or new.previous != old.hash:
        raise BadObject("does not follow the current list")
    if new.key_number == old.key_number:
        if new.key_commitment != old.key_commitment:
            raise BadObject("same key number, different key")
        if any(new.members.get(u, (b"",))[0] != code for u, (code, _) in old.members.items()):
            raise BadObject("removing somebody needs a new key")
    elif new.key_number != old.key_number + 1 or new.key_commitment == old.key_commitment:
        raise BadObject("a new key is one number higher")


@dataclass(frozen=True)
class Approval:
    space_id: uuid.UUID
    key_number: int
    revision: int
    user_id: uuid.UUID
    code: bytes


def approval(text: str, signer: Identity) -> Approval:
    raw = _signed(_open(text, APPROVAL), signer)
    return Approval(_uuid(raw, 50), _int(raw, 66, 4), _int(raw, 70, 8), _uuid(raw, 78), raw[94:126])


@dataclass(frozen=True)
class RingWrap:
    space_id: uuid.UUID
    key_number: int
    recipient: uuid.UUID
    recipient_code: bytes


def ring_wrap(text: str, signer: Identity) -> RingWrap:
    raw = _open(text, RING)
    keys, rest = divmod(len(raw) - 1354, 32)
    if rest or not 1 <= keys <= _MAX_RING_KEYS:
        raise BadObject("wrong length")
    _signed(raw, signer)
    return RingWrap(_uuid(raw, 50), _int(raw, 66, 4), _uuid(raw, 70), raw[86:118])


@dataclass(frozen=True)
class ItemRecord:
    item_id: uuid.UUID
    entry_type: str
    kind: str
    created_at: int
    updated_at: int
    base_version: int
    pinned: bool
    deleted: bool
    file_size: int
    key_commitment: bytes
    content_hash: bytes
    metadata_hash: bytes

    @property
    def version(self) -> int:
        return self.base_version + 1


def item_record(text: str, signer: Identity) -> ItemRecord:
    raw = _signed(_open(text, ITEM, TOMBSTONE), signer)
    deleted = _bool(raw, 93)
    if deleted != (raw[1] == TOMBSTONE) or (deleted and (raw[92] or any(raw[94:230]))):
        raise BadObject("a tombstone holds nothing else")
    if raw[66] not in _ENTRY_TYPES or raw[67] not in _KINDS or (raw[66] == 2) != (raw[67] == 5):
        raise BadObject("unknown type or kind")
    return ItemRecord(
        item_id=_uuid(raw, 50), entry_type=_ENTRY_TYPES[raw[66]], kind=_KINDS[raw[67]],
        created_at=_int(raw, 68, 8), updated_at=_int(raw, 76, 8), base_version=_int(raw, 84, 8),
        pinned=_bool(raw, 92), deleted=deleted, file_size=_int(raw, 126, 8),
        key_commitment=raw[134:166], content_hash=raw[166:198], metadata_hash=raw[198:230],
    )


def content_hash(ciphertext: bytes) -> bytes:
    return _hash("hash/content-ciphertext", ciphertext)


def metadata_hash(ciphertext: bytes) -> bytes:
    return _hash("hash/metadata-ciphertext", ciphertext)


@dataclass(frozen=True)
class Share:
    space_id: uuid.UUID
    key_number: int
    item_id: uuid.UUID
    entry_type: str
    key_commitment: bytes


def share(text: str, signer: Identity) -> Share:
    raw = _signed(_open(text, SHARE), signer)
    if raw[86] not in _ENTRY_TYPES or _int(raw, 119, 8) < 1:
        raise BadObject("unknown type or sequence")
    return Share(_uuid(raw, 50), _int(raw, 66, 4), _uuid(raw, 70), _ENTRY_TYPES[raw[86]], raw[87:119])


@dataclass(frozen=True)
class Removal:
    space_id: uuid.UUID
    author: uuid.UUID
    author_code: bytes
    item_id: uuid.UUID
    entry_type: str


def removal(text: str, signer: Identity) -> Removal:
    raw = _signed(_open(text, REMOVAL), signer)
    if raw[130] not in _ENTRY_TYPES:
        raise BadObject("unknown type")
    return Removal(_uuid(raw, 50), _uuid(raw, 66), raw[82:114], _uuid(raw, 114), _ENTRY_TYPES[raw[130]])


def pin_store(text: str, user_id: uuid.UUID) -> int:
    """Its revision. The rest is sealed under a key only the account has."""
    raw = _open(text, PINS)
    if len(raw) < 54 or (len(raw) - 54) % 96 or _uuid(raw, 2) != user_id:
        raise BadObject("not this account's pins")
    return _int(raw, 18, 8)


def settings(text: str, user_id: uuid.UUID) -> int:
    """Its revision, as with the pins."""
    raw = _open(text, SETTINGS)
    if not 54 <= len(raw) <= _MAX_SETTINGS or _uuid(raw, 2) != user_id:
        raise BadObject("not this account's settings")
    return _int(raw, 18, 8)


@dataclass(frozen=True)
class Comment:
    space_id: uuid.UUID
    key_number: int
    id: uuid.UUID
    item_id: uuid.UUID
    entry_type: str


def comment(text: str, signer: Identity) -> Comment:
    raw = _open(text, COMMENT)
    if not 251 <= len(raw) <= _MAX_COMMENT or raw[150] not in _ENTRY_TYPES:
        raise BadObject("wrong length or type")
    _signed(raw, signer)
    return Comment(_uuid(raw, 50), _int(raw, 66, 4), _uuid(raw, 70), _uuid(raw, 134), _ENTRY_TYPES[raw[150]])


def marker(text: str, owner: Identity) -> None:
    raw = _open(text, MARKER)
    if _uuid(raw, 2) != owner.user_id or raw[18:50] != owner.code:
        raise BadObject("not this account's marker")
