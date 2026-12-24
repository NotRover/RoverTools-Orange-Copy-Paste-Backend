# Announcements

**Owns:** sending an announcement - what the operator types, and what a user then sees.
**Not here:** the table, routes and socket event (`architecture.md` section 16), and host
access for running the commands (`DEPLOY.md`).

Send one from the **Notices** screen of the dashboard. The commands further down do the
same from a terminal. Nothing sends one automatically.

## Send one from the dashboard

1. Open **Notices** and press **Write a notice**. To write to one account, open it under
   **Users** and press **Send a notice** instead.
2. Pick a level, and write a title and a short message.
3. Add details, a picture and a last day if the notice needs them. The preview shows each
   place it appears.
4. Press **Send...**, then **Send notice**.

**Notices** lists what was sent, and **Delete** stops one from reaching more devices.

## What a user sees

| Level | Where it shows |
|-------|----------------|
| Normal | A line under **News** in their notifications, with a desktop notification |
| Important | The same, and a bar at the top of the window until they read or close it |
| Critical | The same, and a pop-up they have to close with its button |

Clicking the line or the bar opens the notice in full, with its details and picture. App
versions up to 0.7.1 show every level as normal, without details or a picture.

A running app gets it within a second. An app that was closed gets it when it next starts.
Each device keeps its own copy, so closing a notice on one computer does not close it on
another. The bar and the pop-up stop appearing after the last day.

## Before you can send anything

`ADMIN_API_KEY` must be set on the service. When it is unset the whole admin
surface answers `503`, which is the intended posture for an environment that
should not be posting announcements.

Every call below sends that key in `X-Admin-Key`. Keep it out of shell history that other
people can read.

Once the service has a named admin, the key can only read. Posting then needs an access
token from an admin with the `operate` role: replace the header in each command with
`-H "Authorization: Bearer $ADMIN_TOKEN"`.

```bash
export ADMIN_KEY='<the value from the service environment>'
export API='https://<your-api-host>'
```

## Send one to everybody

The common case. `title` is the only required field.

```bash
curl -sS -X POST "$API/internal/v1/admin/announcements" -H "X-Admin-Key: $ADMIN_KEY" -H 'Content-Type: application/json' -d '{"title":"Sync is paused Saturday 02:00-03:00 UTC","body":"Your devices keep working. Anything you copy syncs once it is back."}'
```

The response gives you the id and `"delivered_to": "everyone"`.

## Send one to a single account

Pass the user's uuid - the `id` from `GET /internal/v1/admin/users`. A uuid that
does not exist is rejected with `400`, so a typo fails loudly instead of writing
a row nobody will ever read.

```bash
curl -sS -X POST "$API/internal/v1/admin/announcements" -H "X-Admin-Key: $ADMIN_KEY" -H 'Content-Type: application/json' -d '{"user_id":"<uuid>","title":"Your storage limit is now 500 MB","body":"Nothing to do - your existing images stay where they are."}'
```

## Fields

| Field | Default | Notes |
|-------|---------|-------|
| `title` | required | One line, up to 200 characters. This is what the user reads first, and often all they read. |
| `body` | `""` | Up to 2000 characters. Two short sentences is the shape that fits the panel. |
| `user_id` | null | Null addresses everybody. |
| `kind` | `"announcement"` | Which chip and icon the row gets. See below. |
| `ttl_ms` | null | Milliseconds from now, after which it stops being handed out. |
| `level` | `"normal"` | `normal`, `important` or `critical`. |
| `details` | `""` | Up to 10,000 characters, shown when the notice is opened. Takes `## ` headings, `- ` lists, `**bold**` and `[links](https://example.com)`. |
| `image` | null | A PNG, JPEG or WebP in base64, up to 1 MB. The dashboard shrinks a picture for you. |
| `data` | `{}` | Passed to the app untouched. Every value must be a string. |

### `kind`

Picks the row's icon and the filter chip it sits under: `announcement`,
`reminder`, `sync_warning`, `space_activity`, `space_invite`. Anything else
falls back to `announcement` rather than being dropped, so the server can start
naming a new kind before every installed build knows about it.

In practice `announcement` is right for a notice from us, and `reminder` for a
nudge about something the user could act on. The other three are what the app
raises for itself; sending one from here will file your message alongside real
space and sync events, which is usually not what you want.

### `ttl_ms`

Use it whenever the message is about a moment. A notice about Saturday's
maintenance is useless the following week. Without a TTL, a device closed for two
weeks opens to a stack of notices about windows that have already passed.

```bash
# Gone after 3 days.
-d '{"title":"...","ttl_ms":259200000}'
```

Without a TTL, a message stops circulating after 30 days regardless: that is the
furthest back a first launch is ever told about.

## Withdraw one

Stops it being served to anyone who has not already been handed it. Devices that
have it keep it - this is the server forgetting, not a recall.

```bash
curl -sS -X DELETE "$API/internal/v1/admin/announcements/<id>" -H "X-Admin-Key: $ADMIN_KEY"
```

If you have posted something wrong, assume some users already have it. Deleting
limits the spread; a correction is a second announcement.

## Writing the copy

These are user-facing strings and the app's copy rules apply in full - see the
No-AI-Slop section in `CLAUDE.md`. Practically:

- ASCII punctuation only. No em dashes, curly quotes, or ellipsis characters.
- Say what happens and what the user should do. "Sync pauses Saturday 02:00-03:00
  UTC. Your devices keep working." beats "We are performing scheduled maintenance
  to improve your experience."
- Name real times and numbers. A window without a time is an anxiety, not a
  notice.
- If there is nothing for the user to do, say so. That sentence is the reason
  most people stop reading and go back to work, which is the goal.

## Checking it worked

The **Notices** screen lists what was sent. To see what a user gets, sign in as a test
account and read its feed:

```bash
curl -sS "$API/api/v1/announcements" -H "Authorization: Bearer <jwt>" -H "X-Device-Id: <device-id>"
```

An empty list from an account that should see the message means one of: it
expired, it was addressed to someone else, or the client asked with a `since`
watermark past it. The watermark is per-device and lives in the client's
`sync_state.json`.

## Not yet built

- **No scheduling.** An announcement is live the moment it is written. Something
  for a future window has to be posted when the window is near.
- **No targeting beyond one user or everyone.** No "users on version X", no "users
  over quota". Those need a query, and the honest answer is to add it when there
  is a real use for it.
- **No read receipts.** The server knows what it sent, not what was read.
