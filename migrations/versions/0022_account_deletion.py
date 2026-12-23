"""Let an account be deleted while its files wait for the reaper

`blobs.user_id` referenced `profiles` with no ON DELETE, so deleting a profile
failed for anybody who had uploaded a file. The rows have to outlive the profile
on purpose: each one is the only record of an object in the bucket, and the hourly
reaper needs it to delete that object. So the constraint goes, rather than turning
into a cascade that would orphan the files.

The other two things that made deletion fail, entries pointing at a device and
spaces pointing at their owner, are handled by the order `src.admin.service`
deletes in, and keep their constraints.

Safe to apply before or after the code that relies on it.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("blobs_user_id_fkey", "blobs", type_="foreignkey")


def downgrade() -> None:
    # NOT VALID: rows of accounts deleted since are allowed to stay.
    op.execute(
        "ALTER TABLE blobs ADD CONSTRAINT blobs_user_id_fkey "
        "FOREIGN KEY (user_id) REFERENCES profiles (id) NOT VALID"
    )
