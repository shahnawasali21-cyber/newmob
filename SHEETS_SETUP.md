# Google Sheets media workflow

This project uses Google Sheets as its control panel (not a web dashboard).

## Tabs

### Credentials
Existing required columns: `username`, `password`, `status`, `device`.
Profile fields are read when present: `display_name`, `bio`, `avatar` / `avatar_url` / `avatar_file`, `bio_link`, and `pronouns`.
Keep passwords out of source code and use GitHub Secrets for service credentials.

### PostPlan
Required columns: `file_name`, `status`.
Optional columns read by the workflow: `caption`, `hashtags`, `album`, `mega_account`.
`mega_account` names the rclone remote in the `RCLONE_CONF` secret that stores that media file. Configure multiple rclone remotes in that secret and use the matching remote name per media row.

### Settings
The workflow creates/reads these keys in the Settings tab:
- `images_percent`, `videos_percent`, `posts_per_account`
- `profile_setup_enabled` (TRUE/FALSE; FALSE skips profile edits)
- `images_per_post` (1-4 setting; current emulator posting implementation is single-media per post)
- `link_enabled_image`, `link_enabled_video`, `link_percentage` (configuration fields for link policy; link insertion is not currently implemented)

### Images
The post workflow creates an Images catalog with columns:
`file_name`, `caption`, `album`, `hashtags`, `mega_account`, `status`, `source_postplan_row`.
It seeds image entries from PostPlan without overwriting existing catalog entries. Use native Google Sheets filters and row selection for catalog browsing and bulk sheet edits.

## Important limits
This code does not implement multi-image carousel publishing, bulk import of remote Mega folder listings, or album-exclusive automated assignment across many profiles. The current Android composer posts one media item per post. Avoid running repetitive bulk posting across accounts; follow Bluesky's current automation, rate-limit, and anti-spam rules.

## GitHub Actions secrets
- `GSHEET_SA_JSON`: Google service-account JSON with access to the Sheet
- `SHEET_ID`: spreadsheet ID
- `RCLONE_CONF`: rclone configuration with one or more named remotes, including `[mega]` (APK/media) and `[mega1]` (session backups only)
- `MEGA_BACKUP_REMOTE` defaults to `mega1`; both login and restore workflows use it for session archives. `RCLONE_REMOTE` remains the media/APK remote.

Rotate any Mega credentials that were pasted into chat or otherwise exposed, and update the secure rclone config secret.