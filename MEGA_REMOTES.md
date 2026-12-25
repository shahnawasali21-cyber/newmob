# Multi-account MEGA storage routing

## Storage roles

- `mega1` is reserved for the Bluesky APK archive and account session backups/restores.
- `mega2` and later remotes are media storage for images and videos. The runner detects configured remotes named `mega2`, `mega3`, ... and distributes PostPlan files across that pool.
- A successful post moves its media file to `MEGA_DONE_DIR` on the **same remote** it was downloaded from.
- Add more remotes (for example `mega11` through `mega30`) by adding their sections to the private rclone config secret; no source-code changes are required.

## GitHub Actions secret

Keep the complete rclone config in the repository's `RCLONE_CONF` Actions secret. Do not commit account emails/passwords or a plaintext config to the repository. Use the normal rclone MEGA config format, with sections named `[mega1]`, `[mega2]`, etc.

Example with placeholders only:

```ini
[mega1]
type = mega
user = MEGA_BACKUP_EMAIL
pass = MEGA_BACKUP_PASSWORD

[mega2]
type = mega
user = MEGA_MEDIA_EMAIL_2
pass = MEGA_MEDIA_PASSWORD_2

[mega3]
type = mega
user = MEGA_MEDIA_EMAIL_3
pass = MEGA_MEDIA_PASSWORD_3
```

## Optional Actions variables

- `MEGA_BACKUP_REMOTE`: backup/APK remote; defaults to `mega1`.
- `MEGA_MEDIA_REMOTES`: comma-separated media remote allowlist, such as `mega2,mega3,mega4`. If omitted, all configured `megaN` remotes where N >= 2 are included.
- `MEGA_AVATAR_REMOTE`: remote for profile avatar files; defaults to the first media remote.
- In the Google Sheet `Settings` tab, set `upload_folder` to the exact folder the workflow should list and download media from (default `postmedia`). It does not recursively search that folder or search the rest of Mega.
- In `Settings`, set `move_folder` to the folder where successfully posted media should be moved (default `postmedia_posted`).

## PostPlan

Existing columns remain supported. Optionally add a `mega_account` column and enter a media remote name (such as `mega3`) per row to pin that file to a specific media account. Leave it blank to check the exact filename directly inside the configured `Settings.upload_folder` across the configured media pool. Already-`POSTED` filenames are excluded from future selection. Values `mega1` or any remote outside the media pool are rejected to protect backups.

## Safety note

The MEGA password was pasted into a chat message. Rotate it, then update the private `RCLONE_CONF` GitHub Actions secret. Never put the new password in a commit, workflow YAML, or Google Sheet.
