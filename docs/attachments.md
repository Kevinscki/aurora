# Attachments

- **Add**: attach menu (Image, Audio, Text, Document, Any file) or drag and drop; up to 100 MiB each.
- **Store**: streamed to `~/.cache/aurora/attachments/<id>/` (0600); the model gets the absolute path.
- **Text**: included in full up to about half the context budget, then cut with a pointer to the file.
- **Documents**: PDF via `pdftotext`, others via `pandoc`; the converted text sits next to the original.
- **Audio**: transcribed (first 30 min) with the speech recognizer.
- **Upload fails**: local backend → the original path is attached instead; otherwise "compress it into a .zip or .tar".
- **Remove**: deletes the cached copy; a by-path attachment is never deleted.
