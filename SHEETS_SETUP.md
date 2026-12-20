# Google Sheets posting workflow

## Credentials
Required: `username`, `password`, `status`, `device`.
Optional account fields include `display_name`, `bio`, `avatar`, `bio_link`, and `link` (or `website`, `profile_link`, `url`). Enter a link as `example.com`; the runner adds `https://` before inserting it into selected post captions. Keep passwords and Mega login details in protected secrets, not source files.

## PostPlan
Keep this simple:
- `file_name` — media filename or relative path; group album media in a folder and use `AlbumName/file.jpg` so the album is inferred from its parent folder
- `caption`
- `hashtags`
- `mega_account` — rclone remote holding this media (e.g. mega2, mega3, mega10)
- `status` — blank/PENDING, `posted|username`, or `failed`

No `album`, `assigned_album`, or per-row link column is needed. The runner infers album grouping from the file path and stores album ownership in Status. One account claims an album and continues its available media; another account skips albums claimed or posted by the first. Successful files are marked posted with the account owner so they won't be reposted.

## Settings
The runner reads `images_percent`, `videos_percent`, `posts_per_account`, `link_percentage`, and profile setup controls. The account link comes only from Credentials and is added to the caption according to link percentage. The Android composer currently posts one media item per post; `images_per_post` does not enable a carousel yet.

## Mega remotes
Configure named rclone remotes in the GitHub `RCLONE_CONF` secret. Mega1 is reserved for APK/session archive backup and restore; media rows point to media remotes (Mega2, Mega3, etc.) using `mega_account`. Keep account passwords out of the sheet if possible; use secure references and rotate any credentials exposed in chat or logs.
